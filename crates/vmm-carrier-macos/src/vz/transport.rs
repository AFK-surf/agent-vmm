//! Plain L2 TCP + yamux client over `vz::netlink::CarrierTcpStack` connecting
//! `agent-vmm-carrier` to `l4h-dom0d` (`169.254.77.2:8180`) for control RPC,
//! guest relay, graceful shutdown, and reverse 9p2000.L host-share streams.

use super::netlink::{CarrierTcpStack, GUEST_IP, GUEST_TCP_PORT};
use crate::protocol::{CONTROL_PORT, GUEST_PORT, Shares};
use std::{
    collections::BTreeMap,
    fs::File,
    future::poll_fn,
    io,
    path::PathBuf,
    sync::{Arc, RwLock},
    task::Poll,
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt, copy_bidirectional},
    net::UnixStream,
    sync::{Mutex, mpsc, oneshot, watch},
    task::JoinSet,
    time::{Instant, timeout, timeout_at},
};
use tokio_util::compat::{FuturesAsyncReadCompatExt, TokioAsyncReadCompatExt};

const OP_CONTROL: u8 = 0x01;
const OP_GUEST_RELAY: u8 = 0x02;
const OP_HOST_SHARE: u8 = 0x03;
const OP_SHUTDOWN: u8 = 0x04;
const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(20);

#[derive(Default)]
pub(super) struct ShareGrants(RwLock<BTreeMap<String, (PathBuf, watch::Sender<bool>)>>);

impl ShareGrants {
    pub(super) fn replace(&self, shares: Shares) -> io::Result<()> {
        let mut grants = self
            .0
            .write()
            .map_err(|_| io::Error::other("host shares lock"))?;
        grants.retain(|id, (path, _)| shares.get(id) == Some(path));
        for (id, path) in shares {
            grants
                .entry(id)
                .or_insert_with(|| (path, watch::channel(false).0));
        }
        Ok(())
    }

    fn get(&self, id: &str) -> Option<(PathBuf, watch::Receiver<bool>)> {
        let grants = self.0.read().ok()?;
        let (path, grant) = grants.get(id)?;
        Some((path.clone(), grant.subscribe()))
    }
}

type OpenReply = oneshot::Sender<io::Result<yamux::Stream>>;

#[derive(Clone)]
struct MuxClient {
    open_tx: mpsc::Sender<OpenReply>,
    closed: watch::Receiver<bool>,
    driver: tokio::task::AbortHandle,
}

impl MuxClient {
    fn is_closed(&self) -> bool {
        *self.closed.borrow() || self.open_tx.is_closed()
    }

    async fn open_stream(&self) -> io::Result<(yamux::Stream, watch::Receiver<bool>)> {
        if self.is_closed() {
            return Err(io::Error::new(
                io::ErrorKind::NotConnected,
                "carrier mux closed",
            ));
        }
        let (reply, rx) = oneshot::channel();
        self.open_tx
            .send(reply)
            .await
            .map_err(|_| io::Error::new(io::ErrorKind::NotConnected, "carrier mux closed"))?;
        let stream = rx
            .await
            .map_err(|_| io::Error::new(io::ErrorKind::NotConnected, "carrier mux closed"))??;
        Ok((stream, self.closed.clone()))
    }

    fn close(&self) {
        self.driver.abort();
    }
}

#[derive(Clone)]
pub(super) struct CarrierTransportClient {
    stack: CarrierTcpStack,
    session: Arc<Mutex<Option<MuxClient>>>,
    shares: Arc<ShareGrants>,
    stop_tx: Arc<watch::Sender<bool>>,
}

impl CarrierTransportClient {
    pub(super) fn new(
        host_socket: std::os::unix::net::UnixDatagram,
        shares: Arc<ShareGrants>,
    ) -> io::Result<Self> {
        let stack = CarrierTcpStack::new(host_socket)?;
        let (stop_tx, _) = watch::channel(false);
        Ok(Self {
            stack,
            session: Arc::new(Mutex::new(None)),
            shares,
            stop_tx: Arc::new(stop_tx),
        })
    }

    async fn session(&self) -> io::Result<MuxClient> {
        let mut guard = self.session.lock().await;
        if let Some(sess) = guard.as_ref()
            && !sess.is_closed()
        {
            return Ok(sess.clone());
        }
        let io = self.stack.connect(GUEST_IP, GUEST_TCP_PORT).await?;
        let mut cfg = yamux::Config::default();
        cfg.set_split_send_size(16 * 1024).set_max_num_streams(2560);
        let mut conn = yamux::Connection::new(io.compat(), cfg, yamux::Mode::Client);
        let (open_tx, mut open_rx) = mpsc::channel::<OpenReply>(128);
        let (session_closed_tx, session_closed_rx) = watch::channel(false);
        let shares = self.shares.clone();
        let stop = self.stop_tx.subscribe();
        let driver = tokio::spawn(async move {
            let mut pending: Option<OpenReply> = None;
            let mut inbound = JoinSet::new();
            let mut requests_closed = false;
            loop {
                let next = poll_fn(|cx| {
                    loop {
                        if pending.is_none() && !requests_closed {
                            match open_rx.poll_recv(cx) {
                                Poll::Ready(Some(reply)) => pending = Some(reply),
                                Poll::Ready(None) => requests_closed = true,
                                Poll::Pending => break,
                            }
                        }
                        if pending.is_some() {
                            match conn.poll_new_outbound(cx) {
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
                    conn.poll_next_inbound(cx)
                });
                tokio::select! {
                    stream = next => match stream {
                        Some(Ok(stream)) => {
                            let shares = shares.clone();
                            let stop = stop.clone();
                            let session_closed = session_closed_tx.subscribe();
                            inbound.spawn(async move {
                                serve_reverse_share_stream(stream, shares, stop, session_closed).await;
                            });
                        }
                        _ => break,
                    },
                    _ = inbound.join_next(), if !inbound.is_empty() => {}
                }
            }
            drop(conn);
            drop(open_rx);
            session_closed_tx.send_replace(true);
            while inbound.join_next().await.is_some() {}
        });
        let client = MuxClient {
            open_tx,
            closed: session_closed_rx,
            driver: driver.abort_handle(),
        };
        if let Some(old) = guard.replace(client.clone()) {
            old.close();
        }
        Ok(client)
    }

    /// Waits until `l4h-dom0d` finishes booting and accepts a TCP connection on
    /// the carrier link, retrying short connect attempts until `budget` elapses.
    pub(super) async fn wait_ready(&self, budget: Duration) -> io::Result<()> {
        let deadline = tokio::time::Instant::now() + budget;
        let mut last_err = None;
        loop {
            let now = tokio::time::Instant::now();
            if now >= deadline {
                return Err(last_err.unwrap_or_else(|| {
                    io::Error::new(io::ErrorKind::TimedOut, "timed out waiting for dom0 TCP")
                }));
            }
            let attempt = (deadline - now).min(Duration::from_secs(2));
            match timeout(attempt, self.session()).await {
                Ok(Ok(_)) => return Ok(()),
                Ok(Err(e)) => last_err = Some(e),
                Err(_) => {
                    last_err = Some(io::Error::new(
                        io::ErrorKind::TimedOut,
                        "dom0 TCP connect attempt timed out",
                    ));
                }
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
    }

    pub(super) async fn open_stream(&self, port: u32) -> io::Result<crate::server::GuestStream> {
        let op = match port {
            CONTROL_PORT => OP_CONTROL,
            GUEST_PORT => OP_GUEST_RELAY,
            _ => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    format!("unsupported carrier port {port}"),
                ));
            }
        };
        let sess = self.session().await?;
        let (raw_stream, mut session_closed) = match sess.open_stream().await {
            Ok(pair) => pair,
            Err(_) => {
                // Retry once if the cached mux session closed concurrently.
                self.session().await?.open_stream().await?
            }
        };
        let outer_closed = session_closed.clone();
        let mut mux_stream = raw_stream.compat();
        mux_stream.write_u8(op).await?;
        mux_stream.flush().await?;
        let (client_end, mut bridge_end) = UnixStream::pair()?;
        tokio::spawn(async move {
            tokio::select! {
                _ = copy_bidirectional(&mut bridge_end, &mut mux_stream) => {}
                _ = session_closed.wait_for(|&closed| closed) => {}
            }
        });
        Ok(crate::server::GuestStream::new(
            client_end,
            Some(outer_closed),
        ))
    }

    pub(super) async fn request_shutdown(&self) -> io::Result<()> {
        self.request_shutdown_with_timeout(SHUTDOWN_TIMEOUT).await
    }

    async fn request_shutdown_with_timeout(&self, budget: Duration) -> io::Result<()> {
        let deadline = Instant::now() + budget;
        timeout_at(deadline, async {
            let sess = self.session().await?;
            let (raw_stream, _closed) = sess.open_stream().await?;
            let mut mux_stream = raw_stream.compat();
            mux_stream.write_u8(OP_SHUTDOWN).await?;
            mux_stream.shutdown().await?;
            let ack = mux_stream.read_u8().await?;
            if ack != 0 {
                return Err(io::Error::other("dom0 graceful shutdown failed"));
            }
            Ok(())
        })
        .await
        .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "dom0 graceful shutdown timed out"))?
    }

    pub(super) fn close(&self) {
        self.stop_tx.send_replace(true);
        if let Ok(mut guard) = self.session.try_lock()
            && let Some(sess) = guard.take()
        {
            sess.close();
        }
        self.stack.close();
    }
}

async fn serve_reverse_share_stream(
    stream: yamux::Stream,
    shares: Arc<ShareGrants>,
    mut stop: watch::Receiver<bool>,
    mut session_closed: watch::Receiver<bool>,
) {
    let mut stream = stream.compat();
    let Ok(Ok(op)) = timeout(Duration::from_secs(5), stream.read_u8()).await else {
        return;
    };
    if op != OP_HOST_SHARE {
        let _ = stream.write_u8(1).await;
        let _ = stream.shutdown().await;
        return;
    }
    let Ok(ro) = stream.read_u8().await else {
        return;
    };
    let Ok(len) = stream.read_u16().await else {
        return;
    };
    let mut name_buf = vec![0u8; len as usize];
    if stream.read_exact(&mut name_buf).await.is_err() {
        return;
    }
    let Ok(name) = String::from_utf8(name_buf) else {
        let _ = stream.write_u8(1).await;
        let _ = stream.shutdown().await;
        return;
    };
    let Some((path, grant)) = shares.get(&name) else {
        let _ = stream.write_u8(1).await;
        let _ = stream.shutdown().await;
        return;
    };
    let Ok(file) = File::open(&path) else {
        let _ = stream.write_u8(1).await;
        let _ = stream.shutdown().await;
        return;
    };
    if !file.metadata().is_ok_and(|m| m.is_dir()) {
        let _ = stream.write_u8(1).await;
        let _ = stream.shutdown().await;
        return;
    }
    if stream.write_u8(0).await.is_err() || stream.flush().await.is_err() {
        return;
    }
    let mut revoked = grant.clone();
    tokio::select! {
        biased;
        _ = stop.changed() => {}
        _ = revoked.changed() => {}
        _ = session_closed.wait_for(|&closed| closed) => {}
        _ = vmm_dom0::host_share::serve_stream(stream, Arc::new(file), name, ro != 0, grant) => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::vz::netlink::{TestPeerTcpListener, socket_pair};

    struct TestServerSession {
        open_tx: mpsc::Sender<OpenReply>,
        driver: tokio::task::JoinHandle<()>,
    }

    fn start_test_server_mux(io: tokio::io::DuplexStream) -> TestServerSession {
        let mut cfg = yamux::Config::default();
        cfg.set_max_num_streams(2048);
        let mut conn = yamux::Connection::new(io.compat(), cfg, yamux::Mode::Server);
        let (open_tx, mut open_rx) = mpsc::channel::<OpenReply>(32);
        let driver = tokio::spawn(async move {
            let mut pending: Option<OpenReply> = None;
            let mut inbound = JoinSet::new();
            let mut requests_closed = false;
            loop {
                let next = poll_fn(|cx| {
                    loop {
                        if pending.is_none() && !requests_closed {
                            match open_rx.poll_recv(cx) {
                                Poll::Ready(Some(reply)) => pending = Some(reply),
                                Poll::Ready(None) => requests_closed = true,
                                Poll::Pending => break,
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
                tokio::select! {
                    stream = next => match stream {
                        Some(Ok(stream)) => {
                            inbound.spawn(async move {
                                let mut s = stream.compat();
                                let Ok(op) = s.read_u8().await else {
                                    return;
                                };
                                match op {
                                    OP_CONTROL => {
                                        let mut body = Vec::new();
                                        if s.read_to_end(&mut body).await.is_ok() {
                                            let _ = s.write_all(b"ctl:").await;
                                            let _ = s.write_all(&body).await;
                                            let _ = s.shutdown().await;
                                        }
                                    }
                                    OP_GUEST_RELAY => {
                                        let mut body = Vec::new();
                                        if s.read_to_end(&mut body).await.is_ok() {
                                            let _ = s.write_all(b"relay:").await;
                                            let _ = s.write_all(&body).await;
                                            let _ = s.shutdown().await;
                                        }
                                    }
                                    OP_SHUTDOWN => {
                                        let _ = s.write_u8(0).await;
                                        let _ = s.shutdown().await;
                                    }
                                    _ => {}
                                }
                            });
                        }
                        _ => break,
                    },
                    _ = inbound.join_next(), if !inbound.is_empty() => {}
                }
            }
            inbound.shutdown().await;
        });
        TestServerSession { open_tx, driver }
    }

    async fn open_reverse_stream(
        sess: &TestServerSession,
    ) -> tokio_util::compat::Compat<yamux::Stream> {
        let (tx, rx) = oneshot::channel();
        sess.open_tx.send(tx).await.unwrap();
        rx.await.unwrap().unwrap().compat()
    }

    /// Encode a minimal 9p2000.L Tversion frame (type 100, tag 0xFFFF, msize 8192, "9P2000.L").
    fn encode_9p_tversion() -> Vec<u8> {
        let version = b"9P2000.L";
        let size = (4 + 1 + 2 + 4 + 2 + version.len()) as u32;
        let mut buf = Vec::with_capacity(size as usize);
        buf.extend_from_slice(&size.to_le_bytes());
        buf.push(100); // Tversion
        buf.extend_from_slice(&0xffffu16.to_le_bytes());
        buf.extend_from_slice(&8192u32.to_le_bytes());
        buf.extend_from_slice(&(version.len() as u16).to_le_bytes());
        buf.extend_from_slice(version);
        buf
    }

    #[tokio::test]
    async fn bidirectional_mux_reverse_9p_share_and_reconnect() {
        let share_dir = tempfile::tempdir().unwrap();
        let shares = Arc::new(ShareGrants::default());
        shares
            .replace(Shares::from([(
                "work".to_owned(),
                share_dir.path().to_path_buf(),
            )]))
            .unwrap();

        let (host, guest_fd) = socket_pair().unwrap();
        let guest: std::os::unix::net::UnixDatagram = guest_fd.into();
        let mut peer = TestPeerTcpListener::start(guest, GUEST_TCP_PORT).unwrap();
        let client = CarrierTransportClient::new(host, shares).unwrap();

        // Round 1: initial connect via wait_ready, concurrent forward streams,
        // reverse 9p2000.L share (accepted & rejected), and graceful shutdown.
        let (ready_res, server_io1) =
            tokio::join!(client.wait_ready(Duration::from_secs(5)), peer.accept(),);
        ready_res.unwrap();
        let server1 = start_test_server_mux(server_io1.unwrap());

        // Concurrent forward OP_CONTROL + OP_GUEST_RELAY streams.
        let mut ctl = client.open_stream(CONTROL_PORT).await.unwrap().stream;
        let mut relay = client.open_stream(GUEST_PORT).await.unwrap().stream;
        ctl.write_all(b"ping").await.unwrap();
        ctl.shutdown().await.unwrap();
        relay.write_all(b"guest").await.unwrap();
        relay.shutdown().await.unwrap();
        let mut ctl_resp = Vec::new();
        let mut relay_resp = Vec::new();
        ctl.read_to_end(&mut ctl_resp).await.unwrap();
        relay.read_to_end(&mut relay_resp).await.unwrap();
        assert_eq!(ctl_resp, b"ctl:ping");
        assert_eq!(relay_resp, b"relay:guest");

        // Reverse OP_HOST_SHARE stream with real 9p2000.L Tversion -> Rversion handshake.
        let mut rev = open_reverse_stream(&server1).await;
        rev.write_u8(OP_HOST_SHARE).await.unwrap();
        rev.write_u8(1).await.unwrap(); // read_only = true
        rev.write_u16(4).await.unwrap();
        rev.write_all(b"work").await.unwrap();
        rev.flush().await.unwrap();
        assert_eq!(rev.read_u8().await.unwrap(), 0);
        rev.write_all(&encode_9p_tversion()).await.unwrap();
        rev.flush().await.unwrap();
        let mut hdr = [0u8; 4];
        rev.read_exact(&mut hdr).await.unwrap();
        let rlen = u32::from_le_bytes(hdr) as usize;
        assert!(rlen > 7);
        let mut body = vec![0u8; rlen - 4];
        rev.read_exact(&mut body).await.unwrap();
        assert_eq!(body[0], 101); // Rversion
        assert!(body.windows(8).any(|w| w == b"9P2000.L"));
        drop(rev);

        // Unknown share is rejected with status 1.
        let mut bad_rev = open_reverse_stream(&server1).await;
        bad_rev.write_u8(OP_HOST_SHARE).await.unwrap();
        bad_rev.write_u8(0).await.unwrap();
        bad_rev.write_u16(7).await.unwrap();
        bad_rev.write_all(b"unknown").await.unwrap();
        bad_rev.flush().await.unwrap();
        assert_eq!(bad_rev.read_u8().await.unwrap(), 1);
        drop(bad_rev);

        // Graceful shutdown ACK.
        client.request_shutdown().await.unwrap();

        // Simulate disconnect (drop server1 mux & underlying TCP stream).
        server1.driver.abort();
        let _ = server1.driver.await;
        // Give the carrier client driver a moment to observe EOF on TCP.
        tokio::time::sleep(Duration::from_millis(50)).await;

        // Round 2: reconnect automatically over the same UnixDatagram pair.
        let (ctl2_res, server_io2) = tokio::join!(client.open_stream(CONTROL_PORT), peer.accept());
        let server2 = start_test_server_mux(server_io2.unwrap());
        let mut ctl2 = ctl2_res.unwrap().stream;
        ctl2.write_all(b"after-reconnect").await.unwrap();
        ctl2.shutdown().await.unwrap();
        let mut ctl2_resp = Vec::new();
        ctl2.read_to_end(&mut ctl2_resp).await.unwrap();
        assert_eq!(ctl2_resp, b"ctl:after-reconnect");

        // Reverse 9p share still works after reconnect.
        let mut rev2 = open_reverse_stream(&server2).await;
        rev2.write_u8(OP_HOST_SHARE).await.unwrap();
        rev2.write_u8(0).await.unwrap();
        rev2.write_u16(4).await.unwrap();
        rev2.write_all(b"work").await.unwrap();
        rev2.flush().await.unwrap();
        assert_eq!(rev2.read_u8().await.unwrap(), 0);
        drop(rev2);

        server2.driver.abort();
        client.close();
        peer.stop();
    }

    #[tokio::test]
    async fn wait_ready_retries_until_listener_starts_and_streams_large_payload() {
        let (host, guest_fd) = socket_pair().unwrap();
        let guest: std::os::unix::net::UnixDatagram = guest_fd.into();
        let client = CarrierTransportClient::new(host, Arc::new(ShareGrants::default())).unwrap();

        let peer_task = tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(300)).await;
            let mut peer = TestPeerTcpListener::start(guest, GUEST_TCP_PORT).unwrap();
            let io = peer.accept().await.unwrap();
            let server = start_test_server_mux(io);
            (peer, server)
        });

        client.wait_ready(Duration::from_secs(5)).await.unwrap();
        let (peer, server) = peer_task.await.unwrap();

        // Stream 512 KiB (> TCP_BUF_SIZE and SO_SNDBUF) to exercise TCP windowing and mux flow control.
        let payload: Vec<u8> = (0..(512 * 1024)).map(|i| (i % 251) as u8).collect();
        let mut ctl = client.open_stream(CONTROL_PORT).await.unwrap().stream;
        let send_payload = payload.clone();
        let writer = tokio::spawn(async move {
            ctl.write_all(&send_payload).await.unwrap();
            ctl.shutdown().await.unwrap();
            let mut resp = Vec::new();
            ctl.read_to_end(&mut resp).await.unwrap();
            resp
        });
        let resp = timeout(Duration::from_secs(10), writer)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(&resp[..4], b"ctl:");
        assert_eq!(&resp[4..], payload.as_slice());

        server.driver.abort();
        client.close();
        peer.stop();
    }

    #[tokio::test]
    async fn session_disconnect_cancels_half_open_forward_bridge() {
        let (host, guest_fd) = socket_pair().unwrap();
        let guest: std::os::unix::net::UnixDatagram = guest_fd.into();
        let mut peer = TestPeerTcpListener::start(guest, GUEST_TCP_PORT).unwrap();
        let client = CarrierTransportClient::new(host, Arc::new(ShareGrants::default())).unwrap();

        let (ready_res, server_io) =
            tokio::join!(client.wait_ready(Duration::from_secs(5)), peer.accept());
        ready_res.unwrap();
        let server = start_test_server_mux(server_io.unwrap());

        // Open a forward control stream and keep the local write half open.
        let mut ctl = client.open_stream(CONTROL_PORT).await.unwrap().stream;
        ctl.write_all(b"half-open").await.unwrap();

        // Disconnect the server session while the local UnixStream never sends EOF.
        server.driver.abort();
        let _ = server.driver.await;

        let mut buf = Vec::new();
        let n = timeout(Duration::from_secs(2), ctl.read_to_end(&mut buf))
            .await
            .expect("forward bridge leaked after session disconnect")
            .unwrap();
        assert_eq!(n, 0);

        client.close();
        peer.stop();
    }

    #[tokio::test]
    async fn request_shutdown_respects_total_deadline_when_streams_saturated() {
        let (host, guest_fd) = socket_pair().unwrap();
        let guest: std::os::unix::net::UnixDatagram = guest_fd.into();
        let mut peer = TestPeerTcpListener::start(guest, GUEST_TCP_PORT).unwrap();
        let client = CarrierTransportClient::new(host, Arc::new(ShareGrants::default())).unwrap();

        // Accept TCP on the peer side, but NEVER poll yamux (simulating a
        // wedged dom0 that never acknowledges outbound streams).
        let (ready_res, server_io) =
            tokio::join!(client.wait_ready(Duration::from_secs(5)), peer.accept());
        ready_res.unwrap();
        let _wedged_server_io = server_io.unwrap();

        // Saturate yamux's max_unacked_streams (256) so further open_stream calls queue.
        let mut held = Vec::new();
        for _ in 0..256 {
            held.push(client.open_stream(CONTROL_PORT).await.unwrap());
        }

        let started = Instant::now();
        let err = client
            .request_shutdown_with_timeout(Duration::from_millis(200))
            .await
            .unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::TimedOut);
        assert!(
            started.elapsed() < Duration::from_secs(2),
            "shutdown exceeded total deadline: {:?}",
            started.elapsed()
        );

        drop(held);
        client.close();
        peer.stop();
    }
}
