#![forbid(unsafe_code)]
//! Plain TCP + yamux carrier transport for macOS Apple VZ (`l4h` dom0 <->
//! `agent-vmm-carrier`).
//!
//! Listens on the dedicated point-to-point carrier link (`169.254.77.2:8180`)
//! and multiplexes:
//! - `0x01` (`OP_CONTROL`): carrier -> dom0 control RPC (`serve_daemon_connection`)
//! - `0x02` (`OP_GUEST_RELAY`): carrier -> dom0 guest TCP relay (`serve_guest_relay`)
//! - `0x03` (`OP_HOST_SHARE`): dom0 -> carrier reverse 9p2000.L stream for host shares
//! - `0x04` (`OP_SHUTDOWN`): carrier -> dom0 graceful shutdown request

use std::{
    future::{Future, poll_fn},
    io,
    net::SocketAddr,
    sync::{Arc, RwLock},
    task::Poll,
    time::Duration,
};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, copy_bidirectional},
    net::{TcpListener, TcpStream},
    sync::{Semaphore, mpsc, oneshot, watch},
    task::JoinSet,
    time::timeout,
};
use tokio_util::compat::{FuturesAsyncReadCompatExt, TokioAsyncReadCompatExt};
use vmm_dom0::{
    backend::LocalDom0Backend,
    host_share::RemoteShareDialer,
    local::Result,
    remote::{DaemonAccess, serve_daemon_connection},
};

pub const OP_CONTROL: u8 = 0x01;
pub const OP_GUEST_RELAY: u8 = 0x02;
pub const OP_HOST_SHARE: u8 = 0x03;
pub const OP_SHUTDOWN: u8 = 0x04;

type OpenReply = oneshot::Sender<io::Result<yamux::Stream>>;

#[derive(Clone)]
struct MuxOpener {
    tx: mpsc::Sender<OpenReply>,
    closed: watch::Receiver<bool>,
}

impl MuxOpener {
    async fn open(&self) -> io::Result<(yamux::Stream, watch::Receiver<bool>)> {
        if *self.closed.borrow() {
            return Err(io::Error::new(
                io::ErrorKind::NotConnected,
                "carrier link closed",
            ));
        }
        let (reply, rx) = oneshot::channel();
        self.tx
            .send(reply)
            .await
            .map_err(|_| io::Error::new(io::ErrorKind::NotConnected, "carrier link closed"))?;
        let stream = rx
            .await
            .map_err(|_| io::Error::new(io::ErrorKind::NotConnected, "carrier link closed"))??;
        Ok((stream, self.closed.clone()))
    }
}

fn spawn_mux_session<T, F, Fut>(io: T, on_inbound: F) -> MuxOpener
where
    T: AsyncRead + AsyncWrite + Unpin + Send + 'static,
    F: Fn(yamux::Stream, watch::Receiver<bool>) -> Fut + Send + Sync + 'static,
    Fut: Future<Output = ()> + Send + 'static,
{
    let mut config = yamux::Config::default();
    config
        .set_split_send_size(16 * 1024)
        .set_max_num_streams(2048);
    let mut connection = yamux::Connection::new(io.compat(), config, yamux::Mode::Server);
    let (tx, mut requests) = mpsc::channel::<OpenReply>(128);
    let (closed_tx, closed_rx) = watch::channel(false);
    let on_inbound = Arc::new(on_inbound);
    tokio::spawn(async move {
        let mut pending: Option<OpenReply> = None;
        let mut inbound = JoinSet::new();
        let mut requests_closed = false;
        loop {
            let next = poll_fn(|cx| {
                loop {
                    if pending.is_none() && !requests_closed {
                        match requests.poll_recv(cx) {
                            Poll::Ready(Some(reply)) => pending = Some(reply),
                            Poll::Ready(None) => requests_closed = true,
                            Poll::Pending => break,
                        }
                    }
                    if pending.is_some() {
                        match connection.poll_new_outbound(cx) {
                            Poll::Ready(result) => {
                                let _ = pending
                                    .take()
                                    .unwrap()
                                    .send(result.map_err(|e| io::Error::other(e.to_string())));
                            }
                            Poll::Pending => break,
                        }
                    } else {
                        break;
                    }
                }
                connection.poll_next_inbound(cx)
            });
            tokio::select! {
                stream = next => match stream {
                    Some(Ok(stream)) => {
                        let handler = on_inbound.clone();
                        let session_closed = closed_tx.subscribe();
                        inbound.spawn(async move { handler(stream, session_closed).await; });
                    }
                    _ => break,
                },
                _ = inbound.join_next(), if !inbound.is_empty() => {}
            }
        }
        // Drop the yamux connection first so all active streams observe EOF,
        // notify session-scoped bridges, and drain running control RPCs cleanly
        // without aborting in-flight disk writes.
        drop(connection);
        drop(requests);
        closed_tx.send_replace(true);
        while inbound.join_next().await.is_some() {}
    });
    MuxOpener {
        tx,
        closed: closed_rx,
    }
}

#[derive(Clone, Default)]
pub struct CarrierShareDialer {
    opener: Arc<RwLock<Option<MuxOpener>>>,
}

impl CarrierShareDialer {
    fn set_opener(&self, opener: MuxOpener) {
        if let Ok(mut guard) = self.opener.write() {
            *guard = Some(opener);
        }
    }

    fn opener(&self) -> io::Result<MuxOpener> {
        self.opener
            .read()
            .ok()
            .and_then(|g| g.clone())
            .ok_or_else(|| io::Error::new(io::ErrorKind::NotConnected, "carrier link disconnected"))
    }
}

#[async_trait::async_trait]
impl RemoteShareDialer for CarrierShareDialer {
    async fn bridge(&self, share_id: &str, read_only: bool, mut tcp: TcpStream) -> io::Result<()> {
        let opener = self.opener()?;
        let (raw_stream, mut session_closed) = opener.open().await?;
        let mut stream = raw_stream.compat();
        let name_bytes = share_id.as_bytes();
        let name_len = u16::try_from(name_bytes.len())
            .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "share id too long"))?;
        stream.write_u8(OP_HOST_SHARE).await?;
        stream.write_u8(u8::from(read_only)).await?;
        stream.write_u16(name_len).await?;
        stream.write_all(name_bytes).await?;
        stream.flush().await?;
        let status = timeout(Duration::from_secs(5), stream.read_u8())
            .await
            .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "host share ack timed out"))??;
        if status != 0 {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "carrier rejected host share",
            ));
        }
        tokio::select! {
            res = copy_bidirectional(&mut tcp, &mut stream) => {
                res?;
                Ok(())
            }
            _ = session_closed.wait_for(|&closed| closed) => {
                Err(io::Error::new(
                    io::ErrorKind::ConnectionReset,
                    "carrier session closed",
                ))
            }
        }
    }
}

pub struct Server {
    listener: TcpListener,
    dialer: Arc<CarrierShareDialer>,
}

impl Server {
    pub async fn bind(addr: SocketAddr) -> Result<Self> {
        let listener = TcpListener::bind(addr).await?;
        Ok(Self {
            listener,
            dialer: Arc::new(CarrierShareDialer::default()),
        })
    }

    pub fn dialer(&self) -> Arc<CarrierShareDialer> {
        self.dialer.clone()
    }

    pub async fn serve(self, backend: Arc<LocalDom0Backend>) -> Result<()> {
        let control_permits = Arc::new(Semaphore::new(128));
        let stream_permits = Arc::new(Semaphore::new(1024));
        let relay_permits = Arc::new(Semaphore::new(1024));
        loop {
            let (tcp, _) = self.listener.accept().await?;
            let _ = tcp.set_nodelay(true);
            let backend = backend.clone();
            let control_permits = control_permits.clone();
            let stream_permits = stream_permits.clone();
            let relay_permits = relay_permits.clone();
            let opener = spawn_mux_session(tcp, move |stream, mut session_closed| {
                let backend = backend.clone();
                let control_permits = control_permits.clone();
                let stream_permits = stream_permits.clone();
                let relay_permits = relay_permits.clone();
                async move {
                    let mut stream = stream.compat();
                    let Ok(Ok(op)) = timeout(Duration::from_secs(5), stream.read_u8()).await else {
                        return;
                    };
                    match op {
                        OP_CONTROL => {
                            let Ok(permit) = control_permits.acquire_owned().await else {
                                return;
                            };
                            let _ = serve_daemon_connection(
                                stream,
                                &backend,
                                DaemonAccess::Carrier,
                                permit,
                                stream_permits,
                            )
                            .await;
                        }
                        OP_GUEST_RELAY => {
                            let Ok(_permit) = relay_permits.acquire_owned().await else {
                                return;
                            };
                            tokio::select! {
                                _ = crate::relay::serve_guest_relay(
                                    stream,
                                    tokio::net::TcpStream::connect,
                                ) => {}
                                _ = session_closed.wait_for(|&closed| closed) => {}
                            }
                        }
                        OP_SHUTDOWN => {
                            // Stop active sandbox VMs, checkpoint pool.db WAL and flush
                            // backing storage, then ACK the carrier so VZVirtualMachine
                            // can stop cleanly.
                            use vmm_core::backend::Dom0Backend;
                            if let Ok(live) = backend.list_live_vms().await {
                                for vm in live {
                                    let _ = backend.shutdown_vm(&vm.incarnation.boot).await;
                                }
                            }
                            backend.flush_for_shutdown();
                            let _ = tokio::process::Command::new("/bin/sync").status().await;
                            let _ = stream.write_u8(0).await;
                            let _ = stream.shutdown().await;
                        }
                        _ => {}
                    }
                }
            });
            self.dialer.set_opener(opener);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        net::Ipv4Addr,
        sync::atomic::{AtomicBool, Ordering},
    };

    fn spawn_test_client_mux(
        tcp: TcpStream,
        on_inbound: impl Fn(yamux::Stream) + Send + Sync + 'static,
    ) -> (mpsc::Sender<OpenReply>, tokio::task::JoinHandle<()>) {
        let mut client_cfg = yamux::Config::default();
        client_cfg.set_max_num_streams(2048);
        let mut conn = yamux::Connection::new(tcp.compat(), client_cfg, yamux::Mode::Client);
        let (open_tx, mut open_rx) = mpsc::channel::<OpenReply>(16);
        let on_inbound = Arc::new(on_inbound);
        let driver = tokio::spawn(async move {
            let mut pending: Option<OpenReply> = None;
            loop {
                let next = poll_fn(|cx| {
                    loop {
                        if pending.is_none() {
                            match open_rx.poll_recv(cx) {
                                Poll::Ready(Some(r)) => pending = Some(r),
                                _ => break,
                            }
                        }
                        if pending.is_some() {
                            match conn.poll_new_outbound(cx) {
                                Poll::Ready(res) => {
                                    let _ = pending
                                        .take()
                                        .unwrap()
                                        .send(res.map_err(|e| io::Error::other(e.to_string())));
                                }
                                Poll::Pending => break,
                            }
                        } else {
                            break;
                        }
                    }
                    conn.poll_next_inbound(cx)
                });
                match next.await {
                    Some(Ok(stream)) => on_inbound(stream),
                    _ => break,
                }
            }
        });
        (open_tx, driver)
    }

    #[tokio::test]
    async fn yamux_bidirectional_streams_reverse_share_and_reconnect() {
        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
        let addr = listener.local_addr().unwrap();
        let dialer = Arc::new(CarrierShareDialer::default());
        let server_dialer = dialer.clone();
        let server_task = tokio::spawn(async move {
            for _ in 0..2 {
                let (tcp, _) = listener.accept().await.unwrap();
                let _ = tcp.set_nodelay(true);
                let opener = spawn_mux_session(tcp, |stream, _closed| async move {
                    let mut stream = stream.compat();
                    let op = stream.read_u8().await.unwrap();
                    match op {
                        OP_CONTROL => {
                            let mut buf = Vec::new();
                            stream.read_to_end(&mut buf).await.unwrap();
                            stream.write_all(b"ctl:").await.unwrap();
                            stream.write_all(&buf).await.unwrap();
                            stream.shutdown().await.unwrap();
                        }
                        OP_SHUTDOWN => {
                            stream.write_u8(0).await.unwrap();
                            stream.shutdown().await.unwrap();
                        }
                        _ => {}
                    }
                });
                server_dialer.set_opener(opener);
            }
        });

        for round in 0..2 {
            let tcp = TcpStream::connect(addr).await.unwrap();
            let _ = tcp.set_nodelay(true);
            let (open_tx, client_driver) = spawn_test_client_mux(tcp, |stream| {
                tokio::spawn(async move {
                    let mut s = stream.compat();
                    let op = s.read_u8().await.unwrap();
                    assert_eq!(op, OP_HOST_SHARE);
                    let ro = s.read_u8().await.unwrap();
                    let len = s.read_u16().await.unwrap();
                    let mut name = vec![0u8; len as usize];
                    s.read_exact(&mut name).await.unwrap();
                    if name == b"workspace" && ro == 1 {
                        s.write_u8(0).await.unwrap();
                        s.flush().await.unwrap();
                        let mut req = [0u8; 4];
                        s.read_exact(&mut req).await.unwrap();
                        assert_eq!(&req, b"9pgo");
                        s.write_all(b"9pok").await.unwrap();
                        s.shutdown().await.unwrap();
                    } else {
                        s.write_u8(1).await.unwrap();
                        s.shutdown().await.unwrap();
                    }
                });
            });

            // Forward OP_CONTROL stream.
            let (tx, rx) = oneshot::channel();
            open_tx.send(tx).await.unwrap();
            let mut ctl = rx.await.unwrap().unwrap().compat();
            ctl.write_u8(OP_CONTROL).await.unwrap();
            let msg = format!("hello-{round}");
            ctl.write_all(msg.as_bytes()).await.unwrap();
            ctl.shutdown().await.unwrap();
            let mut reply = Vec::new();
            ctl.read_to_end(&mut reply).await.unwrap();
            assert_eq!(reply, format!("ctl:hello-{round}").as_bytes());

            // Reverse OP_HOST_SHARE stream via CarrierShareDialer::bridge.
            let share_listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
            let share_addr = share_listener.local_addr().unwrap();
            let dialer_clone = dialer.clone();
            let bridge_task = tokio::spawn(async move {
                let (guest_tcp, _) = share_listener.accept().await.unwrap();
                dialer_clone.bridge("workspace", true, guest_tcp).await
            });
            let mut guest = TcpStream::connect(share_addr).await.unwrap();
            guest.write_all(b"9pgo").await.unwrap();
            guest.shutdown().await.unwrap();
            let mut resp = Vec::new();
            guest.read_to_end(&mut resp).await.unwrap();
            assert_eq!(resp, b"9pok");
            bridge_task.await.unwrap().unwrap();

            // Rejected reverse share returns PermissionDenied.
            let reject_listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
            let reject_addr = reject_listener.local_addr().unwrap();
            let _guest2 = TcpStream::connect(reject_addr).await.unwrap();
            let (server_tcp2, _) = reject_listener.accept().await.unwrap();
            let err = dialer
                .bridge("missing", false, server_tcp2)
                .await
                .unwrap_err();
            assert_eq!(err.kind(), io::ErrorKind::PermissionDenied);

            // Forward OP_SHUTDOWN stream.
            let (tx, rx) = oneshot::channel();
            open_tx.send(tx).await.unwrap();
            let mut sd = rx.await.unwrap().unwrap().compat();
            sd.write_u8(OP_SHUTDOWN).await.unwrap();
            sd.shutdown().await.unwrap();
            assert_eq!(sd.read_u8().await.unwrap(), 0);

            client_driver.abort();
            let _ = client_driver.await;
        }
        server_task.await.unwrap();
    }

    #[tokio::test]
    async fn disconnect_drains_inflight_control_write_without_aborting() {
        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
        let addr = listener.local_addr().unwrap();
        let write_started = Arc::new(tokio::sync::Notify::new());
        let write_finished = Arc::new(AtomicBool::new(false));
        let write_done_notify = Arc::new(tokio::sync::Notify::new());

        let ws = write_started.clone();
        let wf = write_finished.clone();
        let wd = write_done_notify.clone();
        let accept_task = tokio::spawn(async move {
            let (tcp, _) = listener.accept().await.unwrap();
            spawn_mux_session(tcp, move |stream, _closed| {
                let ws = ws.clone();
                let wf = wf.clone();
                let wd = wd.clone();
                async move {
                    let mut stream = stream.compat();
                    let _ = stream.read_u8().await;
                    ws.notify_one();
                    // Simulate an in-flight blocking disk write whose cleanup
                    // must complete even if the carrier disconnects mid-write.
                    tokio::task::spawn_blocking(move || {
                        std::thread::sleep(Duration::from_millis(120));
                        wf.store(true, Ordering::SeqCst);
                    })
                    .await
                    .unwrap();
                    wd.notify_one();
                }
            })
        });

        let tcp = TcpStream::connect(addr).await.unwrap();
        let (open_tx, client_driver) = spawn_test_client_mux(tcp, |_| {});
        let _opener = accept_task.await.unwrap();

        let (tx, rx) = oneshot::channel();
        open_tx.send(tx).await.unwrap();
        let mut ctl = rx.await.unwrap().unwrap().compat();
        ctl.write_u8(OP_CONTROL).await.unwrap();
        ctl.flush().await.unwrap();

        write_started.notified().await;
        // Disconnect the carrier immediately while the blocking write is in progress.
        client_driver.abort();
        let _ = client_driver.await;
        drop(ctl);

        timeout(Duration::from_secs(2), write_done_notify.notified())
            .await
            .expect("in-flight control write was aborted instead of drained");
        assert!(write_finished.load(Ordering::SeqCst));
    }

    #[tokio::test]
    async fn session_disconnect_cancels_half_open_reverse_share_bridge() {
        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
        let addr = listener.local_addr().unwrap();
        let dialer = Arc::new(CarrierShareDialer::default());

        // Session 1: accept reverse share and keep it open without closing.
        let (client_tcp1, server_res1) = tokio::join!(TcpStream::connect(addr), listener.accept());
        let (server_tcp1, _) = server_res1.unwrap();
        let opener1 = spawn_mux_session(server_tcp1, |_stream, _closed| async {});
        dialer.set_opener(opener1);

        let bridge_ready = Arc::new(tokio::sync::Notify::new());
        let br = bridge_ready.clone();
        let (_open_tx1, client_driver1) =
            spawn_test_client_mux(client_tcp1.unwrap(), move |stream| {
                let br = br.clone();
                tokio::spawn(async move {
                    let mut s = stream.compat();
                    let _ = s.read_u8().await; // OP_HOST_SHARE
                    let _ = s.read_u8().await; // ro
                    let len = s.read_u16().await.unwrap();
                    let mut name = vec![0u8; len as usize];
                    let _ = s.read_exact(&mut name).await;
                    let _ = s.write_u8(0).await;
                    let _ = s.flush().await;
                    // Receive 1 byte from guest to prove copy_bidirectional is active.
                    let mut probe = [0u8; 1];
                    let _ = s.read_exact(&mut probe).await;
                    br.notify_one();
                    // Hold stream open until session drops.
                    let _ = s.read_u8().await;
                });
            });

        // Guest TCP client connects, sends 1 byte, and NEVER closes its write half.
        let share_listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
        let share_addr = share_listener.local_addr().unwrap();
        let mut guest_hold = TcpStream::connect(share_addr).await.unwrap();
        let (accepted_guest, _) = share_listener.accept().await.unwrap();

        let dialer_clone = dialer.clone();
        let bridge_task =
            tokio::spawn(async move { dialer_clone.bridge("work", true, accepted_guest).await });

        guest_hold.write_all(b"x").await.unwrap();
        timeout(Duration::from_secs(2), bridge_ready.notified())
            .await
            .expect("reverse share bridge did not enter copy_bidirectional");
        // Disconnect carrier session 1 while guest_hold keeps its write half open.
        client_driver1.abort();
        let _ = client_driver1.await;

        let err = timeout(Duration::from_secs(2), bridge_task)
            .await
            .expect("reverse share bridge leaked after session disconnect")
            .unwrap()
            .unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::ConnectionReset);
        drop(guest_hold);

        // Session 2: reconnect and verify new reverse share works.
        let (client_tcp2, server_res2) = tokio::join!(TcpStream::connect(addr), listener.accept());
        let (server_tcp2, _) = server_res2.unwrap();
        let opener2 = spawn_mux_session(server_tcp2, |_stream, _closed| async {});
        dialer.set_opener(opener2);

        let (_open_tx2, client_driver2) = spawn_test_client_mux(client_tcp2.unwrap(), |stream| {
            tokio::spawn(async move {
                let mut s = stream.compat();
                let _ = s.read_u8().await;
                let _ = s.read_u8().await;
                let len = s.read_u16().await.unwrap();
                let mut name = vec![0u8; len as usize];
                let _ = s.read_exact(&mut name).await;
                let _ = s.write_u8(0).await;
                let _ = s.flush().await;
                let mut buf = [0u8; 2];
                let _ = s.read_exact(&mut buf).await;
                let _ = s.write_all(b"ok").await;
                let _ = s.shutdown().await;
            });
        });

        let share_listener2 = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
        let share_addr2 = share_listener2.local_addr().unwrap();
        let dialer_clone2 = dialer.clone();
        let bridge_task2 = tokio::spawn(async move {
            let (s, _) = share_listener2.accept().await.unwrap();
            dialer_clone2.bridge("work", true, s).await
        });
        let mut guest2 = TcpStream::connect(share_addr2).await.unwrap();
        guest2.write_all(b"hi").await.unwrap();
        guest2.shutdown().await.unwrap();
        let mut out = Vec::new();
        guest2.read_to_end(&mut out).await.unwrap();
        assert_eq!(out, b"ok");
        bridge_task2.await.unwrap().unwrap();
        client_driver2.abort();
    }
}
