#![forbid(unsafe_code)]
use crate::{client::CarrierClient, protocol::*};
use std::{io, pin::Pin, sync::Arc, time::Duration};
use tokio::{
    net::{UnixListener, UnixStream},
    sync::{Mutex, OwnedSemaphorePermit, Semaphore, watch},
    task::JoinSet,
    time::timeout,
};
use vmm_dom0::port_forward::PortForwards;

pub struct GuestStream {
    pub stream: UnixStream,
    pub session_closed: Option<watch::Receiver<bool>>,
}

impl GuestStream {
    pub fn new(stream: UnixStream, session_closed: Option<watch::Receiver<bool>>) -> Self {
        Self {
            stream,
            session_closed,
        }
    }
}

impl From<UnixStream> for GuestStream {
    fn from(stream: UnixStream) -> Self {
        Self {
            stream,
            session_closed: None,
        }
    }
}

pub type PendingVsock = Pin<Box<dyn Future<Output = io::Result<GuestStream>> + Send>>;

#[async_trait::async_trait]
pub trait CarrierHypervisor: Send {
    async fn status(&mut self) -> io::Result<CarrierStatus>;
    async fn ensure_started(&mut self, operation_id: String) -> io::Result<()>;
    fn request_stop(&mut self) -> io::Result<()>;
    async fn graceful_stop(&mut self) -> io::Result<()> {
        self.request_stop()
    }
    async fn force_stop(&mut self) -> io::Result<()>;
    async fn set_host_shares(&mut self, shares: Shares) -> io::Result<()>;
    async fn punch(&mut self, offset: u64, len: u64) -> io::Result<()>;
    fn begin_open_vsock(&mut self, port: u32) -> io::Result<PendingVsock>;
}

struct CarrierControl<H>(Arc<Mutex<H>>);

#[async_trait::async_trait]
impl<H: CarrierHypervisor> vmm_dom0::remote::Connect for CarrierControl<H> {
    async fn connect(&self) -> io::Result<UnixStream> {
        let pending = self.0.lock().await.begin_open_vsock(CONTROL_PORT)?;
        Ok(timeout(Duration::from_secs(10), pending).await??.stream)
    }
}

async fn connection<H: CarrierHypervisor + 'static>(
    mut socket: UnixStream,
    machine: Arc<Mutex<H>>,
    control_permit: OwnedSemaphorePermit,
    streams: Arc<Semaphore>,
    control_streams: Arc<Semaphore>,
    forwards: Arc<Mutex<PortForwards>>,
    carrier: CarrierClient,
) -> io::Result<()> {
    let (version, req): (u8, Request) =
        timeout(Duration::from_secs(10), read(&mut socket)).await??;
    // After a data upgrade, a long-lived copy occupies only a data-stream slot.
    let _permit = if let Request::OpenVsock { port } = req {
        drop(control_permit);
        let pool = if port == CONTROL_PORT {
            control_streams
        } else {
            streams
        };
        let Ok(permit) = pool.try_acquire_owned() else {
            return write(
                &mut socket,
                &Reply::Error("carrier data streams busy".into()),
            )
            .await;
        };
        permit
    } else {
        control_permit
    };
    let result: io::Result<_> = async {
        if version != 1 {
            return Err(io::Error::other("unsupported carrier protocol"));
        }
        if let Request::SetPortForwards {
            boot,
            forwards: requested,
        } = req
        {
            if requested.is_empty() {
                forwards.lock().await.remove(&boot).await;
                return Ok((Reply::PortForwards(Vec::new()), None));
            }
            let dom0 = vmm_dom0::remote::RemoteDom0Client::transport(Arc::new(CarrierControl(
                machine.clone(),
            )));
            let mut forwards = forwards.lock().await;
            let endpoint = timeout(Duration::from_secs(5), dom0.guest_address(&boot))
                .await?
                .map_err(io::Error::other)?;
            if requested.iter().any(|f| {
                (*f.listen.ip() != std::net::Ipv4Addr::LOCALHOST && !f.listen.ip().is_unspecified())
                    || f.guest_port == endpoint.port()
            }) {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "invalid carrier port forward",
                ));
            }
            for old in forwards.conflicts(&boot, &requested) {
                match timeout(Duration::from_secs(5), dom0.guest_address(&old)).await? {
                    Err(vmm_core::Error::Fenced | vmm_core::Error::Missing(_)) => {
                        forwards.remove(&old).await
                    }
                    Ok(_) => {
                        return Err(io::Error::new(
                            io::ErrorKind::AddrInUse,
                            "port belongs to a live boot",
                        ));
                    }
                    Err(e) => return Err(io::Error::other(e)),
                }
            }
            let owner = boot.clone();
            let bound = forwards
                .replace(&boot, requested, move |mut tcp, port| {
                    let carrier = carrier.clone();
                    let dom0 = dom0.clone();
                    let boot = owner.clone();
                    async move {
                        let before = dom0.guest_address(&boot).await.map_err(io::Error::other)?;
                        let mut guest = carrier.connect_guest_rpc(*before.ip(), port).await?;
                        let after = dom0.guest_address(&boot).await.map_err(io::Error::other)?;
                        if before != after {
                            return Err(io::Error::other("guest boot changed"));
                        }
                        tokio::io::copy_bidirectional(&mut tcp, &mut guest).await?;
                        Ok(())
                    }
                })
                .await?;
            return Ok((Reply::PortForwards(bound), None));
        }
        if matches!(req, Request::Stop { .. }) {
            forwards.lock().await.clear().await;
        }
        let mut vm = machine.lock().await;
        match req {
            Request::Status => {}
            Request::EnsureStarted { operation_id } => vm.ensure_started(operation_id).await?,
            Request::Stop { force: true } => vm.force_stop().await?,
            Request::Stop { force: false } => {
                vm.graceful_stop().await?;
                let mut status = vm.status().await?;
                let stopping_boot = status.boot_id.clone();
                drop(vm);
                timeout(Duration::from_secs(60), async {
                    while status.state == State::Running && status.boot_id == stopping_boot {
                        tokio::time::sleep(Duration::from_millis(100)).await;
                        status = machine.lock().await.status().await?;
                    }
                    io::Result::Ok(())
                })
                .await??;
                return Ok((Reply::Status(status), None));
            }
            Request::SetPortForwards { .. } => unreachable!(),
            Request::SetHostShares { shares } => vm.set_host_shares(shares).await?,
            Request::PunchPoolRange { offset, len } => vm.punch(offset, len).await?,
            Request::OpenVsock { port } => {
                let connection = vm.begin_open_vsock(port)?;
                drop(vm);
                let guest = timeout(Duration::from_secs(10), connection).await??;
                return Ok((Reply::Stream, Some(guest)));
            }
        }
        Ok((Reply::Status(vm.status().await?), None))
    }
    .await;
    let (reply, stream) = result.unwrap_or_else(|e| (Reply::Error(e.to_string()), None));
    write(&mut socket, &reply).await?;
    if let Some(mut guest) = stream {
        match guest.session_closed.as_mut() {
            Some(closed) => {
                tokio::select! {
                    res = tokio::io::copy_bidirectional(&mut socket, &mut guest.stream) => {
                        res?;
                    }
                    _ = closed.wait_for(|&closed| closed) => {}
                }
            }
            None => {
                tokio::io::copy_bidirectional(&mut socket, &mut guest.stream).await?;
            }
        }
    }
    Ok(())
}

pub async fn serve<H: CarrierHypervisor + 'static>(
    socket: UnixListener,
    machine: Arc<Mutex<H>>,
    stop: impl Future<Output = ()>,
) -> io::Result<()> {
    tokio::pin!(stop);
    let socket_path = socket
        .local_addr()?
        .as_pathname()
        .ok_or_else(|| io::Error::other("carrier socket must have a path"))?
        .to_owned();
    let carrier = CarrierClient::new(socket_path);
    let forwards = Arc::new(Mutex::new(PortForwards::default()));
    let permits = Arc::new(Semaphore::new(256));
    let streams = Arc::new(Semaphore::new(1024));
    // Dom0 can hold 1024 upgraded control streams. Leave space for its short requests.
    let control_streams = Arc::new(Semaphore::new(1280));
    let check_forwards = {
        let forwards = forwards.clone();
        let machine = machine.clone();
        let dom0 = vmm_dom0::remote::RemoteDom0Client::transport(Arc::new(CarrierControl(
            machine.clone(),
        )));
        async move {
            loop {
                tokio::time::sleep(Duration::from_secs(1)).await;
                let owners = {
                    let mut forwards = forwards.lock().await;
                    let owners = forwards.owners();
                    if owners.is_empty() {
                        continue;
                    }
                    let status = machine.lock().await.status().await;
                    if status.is_ok_and(|status| status.state != State::Running) {
                        forwards.clear().await;
                        continue;
                    }
                    owners
                };
                for boot in owners {
                    if let Ok(Err(vmm_core::Error::Fenced | vmm_core::Error::Missing(_))) =
                        timeout(Duration::from_secs(5), dom0.guest_address(&boot)).await
                    {
                        forwards.lock().await.remove(&boot).await;
                    }
                }
            }
        }
    };
    tokio::pin!(check_forwards);
    let mut connections = JoinSet::new();
    loop {
        tokio::select! {
            _ = &mut stop => break,
            _ = &mut check_forwards => break,
            Some(_) = connections.join_next(), if !connections.is_empty() => {}
            accepted = socket.accept() => {
                let (client,_) = accepted?;
                let Ok(permit) = permits.clone().try_acquire_owned() else { continue };
                let machine = machine.clone();
                connections.spawn(connection(client, machine, permit, streams.clone(), control_streams.clone(), forwards.clone(), carrier.clone()));
            }
        }
    }
    machine.lock().await.force_stop().await?;
    connections.shutdown().await;
    forwards.lock().await.clear().await;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    struct SessionHypervisor {
        guest_end: Option<UnixStream>,
        closed_rx: watch::Receiver<bool>,
    }

    #[async_trait::async_trait]
    impl CarrierHypervisor for SessionHypervisor {
        async fn status(&mut self) -> io::Result<CarrierStatus> {
            Err(io::ErrorKind::Unsupported.into())
        }
        async fn ensure_started(&mut self, _: String) -> io::Result<()> {
            Ok(())
        }
        fn request_stop(&mut self) -> io::Result<()> {
            Ok(())
        }
        async fn force_stop(&mut self) -> io::Result<()> {
            Ok(())
        }
        async fn set_host_shares(&mut self, _: Shares) -> io::Result<()> {
            Ok(())
        }
        async fn punch(&mut self, _: u64, _: u64) -> io::Result<()> {
            Ok(())
        }
        fn begin_open_vsock(&mut self, _: u32) -> io::Result<PendingVsock> {
            let stream = self
                .guest_end
                .take()
                .ok_or_else(|| io::Error::other("already taken"))?;
            let closed = self.closed_rx.clone();
            Ok(Box::pin(async move {
                Ok(GuestStream::new(stream, Some(closed)))
            }))
        }
    }

    async fn verify_outer_connection_releases_permit_on_session_close(port: u32) {
        let (closed_tx, closed_rx) = watch::channel(false);
        let (guest_server_end, mut guest_peer_end) = UnixStream::pair().unwrap();
        let (mut host_client_end, host_server_end) = UnixStream::pair().unwrap();

        let control_sem = Arc::new(Semaphore::new(256));
        let control_streams_sem = Arc::new(Semaphore::new(1024));
        let data_sem = Arc::new(Semaphore::new(1024));
        let control_permit = control_sem.clone().try_acquire_owned().unwrap();
        let machine = Arc::new(Mutex::new(SessionHypervisor {
            guest_end: Some(guest_server_end),
            closed_rx,
        }));

        let conn_task = tokio::spawn(connection(
            host_server_end,
            machine,
            control_permit,
            data_sem.clone(),
            control_streams_sem.clone(),
            Arc::new(Mutex::new(PortForwards::default())),
            CarrierClient::new("/nonexistent"),
        ));

        // Issue OpenVsock request from Host and read Reply::Stream.
        write(&mut host_client_end, &(1u8, Request::OpenVsock { port }))
            .await
            .unwrap();
        let reply: Reply = read(&mut host_client_end).await.unwrap();
        assert!(matches!(reply, Reply::Stream));

        // Exchange 1 byte to prove outer copy_bidirectional is active.
        host_client_end.write_all(b"p").await.unwrap();
        let mut probe = [0u8; 1];
        guest_peer_end.read_exact(&mut probe).await.unwrap();
        assert_eq!(&probe, b"p");

        // Verify the expected semaphore permit is currently held.
        if port == CONTROL_PORT {
            assert_eq!(control_sem.available_permits(), 256);
            assert_eq!(control_streams_sem.available_permits(), 1023);
            assert_eq!(data_sem.available_permits(), 1024);
        } else {
            assert_eq!(control_sem.available_permits(), 256);
            assert_eq!(control_streams_sem.available_permits(), 1024);
            assert_eq!(data_sem.available_permits(), 1023);
        }

        // Simulate whole-session disconnect while Host keeps its write half open.
        drop(guest_peer_end);
        closed_tx.send_replace(true);

        timeout(Duration::from_secs(2), conn_task)
            .await
            .expect("outer connection task leaked after session disconnect")
            .unwrap()
            .unwrap();

        // Control, control-stream, and data semaphore permits are fully restored.
        assert_eq!(control_sem.available_permits(), 256);
        assert_eq!(control_streams_sem.available_permits(), 1024);
        assert_eq!(data_sem.available_permits(), 1024);

        // Keep host_client_end alive until after assertions to prove it did not
        // close its write half to unblock connection().
        drop(host_client_end);
    }

    #[tokio::test]
    async fn outer_connection_releases_control_and_data_permits_on_session_disconnect() {
        verify_outer_connection_releases_permit_on_session_close(CONTROL_PORT).await;
        verify_outer_connection_releases_permit_on_session_close(GUEST_PORT).await;
    }

    #[tokio::test]
    async fn outer_connection_preserves_half_close_on_single_stream_fin() {
        let (_closed_tx, closed_rx) = watch::channel(false);
        let (guest_server_end, mut guest_peer_end) = UnixStream::pair().unwrap();
        let (mut host_client_end, host_server_end) = UnixStream::pair().unwrap();

        let control_sem = Arc::new(Semaphore::new(256));
        let control_streams_sem = Arc::new(Semaphore::new(1024));
        let data_sem = Arc::new(Semaphore::new(1024));
        let control_permit = control_sem.clone().try_acquire_owned().unwrap();
        let machine = Arc::new(Mutex::new(SessionHypervisor {
            guest_end: Some(guest_server_end),
            closed_rx,
        }));

        let conn_task = tokio::spawn(connection(
            host_server_end,
            machine,
            control_permit,
            data_sem.clone(),
            control_streams_sem.clone(),
            Arc::new(Mutex::new(PortForwards::default())),
            CarrierClient::new("/nonexistent"),
        ));

        write(
            &mut host_client_end,
            &(1u8, Request::OpenVsock { port: GUEST_PORT }),
        )
        .await
        .unwrap();
        let reply: Reply = read(&mut host_client_end).await.unwrap();
        assert!(matches!(reply, Reply::Stream));

        // Host half-closes write side; guest must still be able to reply.
        host_client_end.write_all(b"req").await.unwrap();
        host_client_end.shutdown().await.unwrap();
        let mut req = Vec::new();
        guest_peer_end.read_to_end(&mut req).await.unwrap();
        assert_eq!(req, b"req");

        guest_peer_end.write_all(b"resp").await.unwrap();
        guest_peer_end.shutdown().await.unwrap();
        let mut resp = Vec::new();
        host_client_end.read_to_end(&mut resp).await.unwrap();
        assert_eq!(resp, b"resp");

        timeout(Duration::from_secs(2), conn_task)
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        assert_eq!(control_sem.available_permits(), 256);
        assert_eq!(data_sem.available_permits(), 1024);
    }
}
