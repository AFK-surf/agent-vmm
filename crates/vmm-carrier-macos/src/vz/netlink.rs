//! Point-to-point L2 Ethernet + ARP + IPv4 + TCP stack (`smoltcp`) over a
//! `UnixDatagram` socketpair connected to `VZFileHandleNetworkDeviceAttachment`,
//! allowing `agent-vmm-carrier` to connect directly to `l4h-dom0d` on
//! `169.254.77.2:8180` without QUIC/TLS.

use smoltcp::{
    iface::{Config, Interface, PollResult, SocketHandle, SocketSet},
    phy::{Device, DeviceCapabilities, Medium, RxToken, TxToken},
    socket::tcp::{self, SocketBuffer, State},
    time::{Duration as SmolDuration, Instant as SmolInstant},
    wire::{EthernetAddress, HardwareAddress, IpAddress, IpCidr},
};
use std::{
    collections::VecDeque,
    future::{Future, poll_fn},
    io,
    net::Ipv4Addr,
    os::fd::{AsRawFd, OwnedFd},
    pin::Pin,
    task::Poll,
    time::Duration,
};
use tokio::{
    io::{AsyncRead, AsyncWrite, DuplexStream, ReadBuf},
    net::UnixDatagram,
    sync::{mpsc, oneshot, watch},
    task::JoinHandle,
    time::{Instant, Sleep},
};

pub const HOST_MAC: [u8; 6] = [0x02, 0x56, 0x4d, 0x4d, 0x00, 0x01];
#[cfg(test)]
pub const GUEST_MAC: [u8; 6] = [0x02, 0x56, 0x4d, 0x4d, 0x00, 0x02];
pub const GUEST_MAC_STR: &str = "02:56:4d:4d:00:02";

pub const HOST_IP: Ipv4Addr = Ipv4Addr::new(169, 254, 77, 1);
pub const GUEST_IP: Ipv4Addr = Ipv4Addr::new(169, 254, 77, 2);
pub const GUEST_TCP_PORT: u16 = 8180;

const ETH_MTU: usize = 1514;
const TCP_BUF_SIZE: usize = 256 * 1024;
const RX_QUEUE_CAP: usize = 128;
const TX_QUEUE_CAP: usize = 64;
const MAX_POLL_STEPS: usize = 64;
const ENOBUFS_BACKOFF: Duration = Duration::from_millis(1);
const EPHEMERAL_START: u16 = 41800;
const EPHEMERAL_END: u16 = 60000;

/// Create a `UnixDatagram` pair sized for `VZFileHandleNetworkDeviceAttachment`
/// (`SO_RCVBUF` = 4x `SO_SNDBUF`). Returns `(host_socket, guest_fd_for_vz)`.
pub(super) fn socket_pair() -> io::Result<(std::os::unix::net::UnixDatagram, OwnedFd)> {
    let (host, guest) = std::os::unix::net::UnixDatagram::pair()?;
    let snd_size: libc::c_int = 128 << 10;
    let rcv_size: libc::c_int = 512 << 10;
    for fd in [host.as_raw_fd(), guest.as_raw_fd()] {
        for (opt, val) in [(libc::SO_SNDBUF, snd_size), (libc::SO_RCVBUF, rcv_size)] {
            // Best-effort buffer sizing; macOS caps at kern.ipc.maxsockbuf.
            // SAFETY: fd is a valid socket and val is a live c_int.
            unsafe {
                libc::setsockopt(
                    fd,
                    libc::SOL_SOCKET,
                    opt,
                    (&raw const val).cast(),
                    std::mem::size_of::<libc::c_int>() as libc::socklen_t,
                );
            }
        }
    }
    host.set_nonblocking(true)?;
    Ok((host, guest.into()))
}

struct DgramDevice {
    rx_queue: VecDeque<Vec<u8>>,
    tx_queue: VecDeque<Vec<u8>>,
}

impl DgramDevice {
    fn new() -> Self {
        Self {
            rx_queue: VecDeque::with_capacity(RX_QUEUE_CAP),
            tx_queue: VecDeque::with_capacity(TX_QUEUE_CAP),
        }
    }
}

struct DgramRxToken(Vec<u8>);

impl RxToken for DgramRxToken {
    fn consume<R, F>(self, f: F) -> R
    where
        F: FnOnce(&[u8]) -> R,
    {
        f(&self.0)
    }
}

struct DgramTxToken<'a>(&'a mut VecDeque<Vec<u8>>);

impl TxToken for DgramTxToken<'_> {
    fn consume<R, F>(self, len: usize, f: F) -> R
    where
        F: FnOnce(&mut [u8]) -> R,
    {
        let mut buf = vec![0u8; len];
        let res = f(&mut buf);
        self.0.push_back(buf);
        res
    }
}

impl Device for DgramDevice {
    type RxToken<'a> = DgramRxToken;
    type TxToken<'a> = DgramTxToken<'a>;

    fn receive(
        &mut self,
        _timestamp: SmolInstant,
    ) -> Option<(Self::RxToken<'_>, Self::TxToken<'_>)> {
        if self.tx_queue.len() >= TX_QUEUE_CAP {
            return None;
        }
        let frame = self.rx_queue.pop_front()?;
        Some((DgramRxToken(frame), DgramTxToken(&mut self.tx_queue)))
    }

    fn transmit(&mut self, _timestamp: SmolInstant) -> Option<Self::TxToken<'_>> {
        if self.tx_queue.len() >= TX_QUEUE_CAP {
            return None;
        }
        Some(DgramTxToken(&mut self.tx_queue))
    }

    fn capabilities(&self) -> DeviceCapabilities {
        let mut caps = DeviceCapabilities::default();
        caps.medium = Medium::Ethernet;
        caps.max_transmission_unit = ETH_MTU;
        caps
    }
}

struct ConnectReq {
    dst_ip: Ipv4Addr,
    dst_port: u16,
    reply: oneshot::Sender<io::Result<DuplexStream>>,
}

struct ActiveConn {
    handle: SocketHandle,
    io: DuplexStream,
    app_write_closed: bool,
    peer_eof_sent: bool,
}

#[derive(Clone)]
pub(super) struct CarrierTcpStack {
    connect_tx: mpsc::Sender<ConnectReq>,
    stop_tx: watch::Sender<bool>,
    _driver: std::sync::Arc<DriverGuard>,
}

struct DriverGuard(JoinHandle<()>);

impl Drop for DriverGuard {
    fn drop(&mut self) {
        self.0.abort();
    }
}

impl CarrierTcpStack {
    pub(super) fn new(host_socket: std::os::unix::net::UnixDatagram) -> io::Result<Self> {
        Self::with_identity(host_socket, HOST_MAC, HOST_IP)
    }

    fn with_identity(
        host_socket: std::os::unix::net::UnixDatagram,
        mac: [u8; 6],
        ip: Ipv4Addr,
    ) -> io::Result<Self> {
        let dgram = UnixDatagram::from_std(host_socket)?;
        let (connect_tx, connect_rx) = mpsc::channel(4);
        let (stop_tx, stop_rx) = watch::channel(false);
        let handle = tokio::spawn(run_stack(dgram, mac, ip, connect_rx, stop_rx));
        Ok(Self {
            connect_tx,
            stop_tx,
            _driver: std::sync::Arc::new(DriverGuard(handle)),
        })
    }

    pub(super) async fn connect(
        &self,
        dst_ip: Ipv4Addr,
        dst_port: u16,
    ) -> io::Result<DuplexStream> {
        let (reply, rx) = oneshot::channel();
        self.connect_tx
            .send(ConnectReq {
                dst_ip,
                dst_port,
                reply,
            })
            .await
            .map_err(|_| io::Error::new(io::ErrorKind::BrokenPipe, "carrier TCP stack stopped"))?;
        rx.await
            .map_err(|_| io::Error::new(io::ErrorKind::BrokenPipe, "carrier TCP stack stopped"))?
    }

    pub(super) fn close(&self) {
        self.stop_tx.send_replace(true);
    }
}

fn new_tcp_socket<'a>() -> tcp::Socket<'a> {
    let mut sock = tcp::Socket::new(
        SocketBuffer::new(vec![0u8; TCP_BUF_SIZE]),
        SocketBuffer::new(vec![0u8; TCP_BUF_SIZE]),
    );
    sock.set_nagle_enabled(false);
    sock.set_keep_alive(Some(SmolDuration::from_secs(15)));
    sock.set_timeout(Some(SmolDuration::from_secs(60)));
    sock
}

async fn run_stack(
    dgram: UnixDatagram,
    mac: [u8; 6],
    ip: Ipv4Addr,
    mut connect_rx: mpsc::Receiver<ConnectReq>,
    mut stop_rx: watch::Receiver<bool>,
) {
    let mut device = DgramDevice::new();
    let cfg = Config::new(HardwareAddress::Ethernet(EthernetAddress(mac)));
    let mut iface = Interface::new(cfg, &mut device, SmolInstant::now());
    iface.update_ip_addrs(|addrs| {
        let _ = addrs.push(IpCidr::new(IpAddress::Ipv4(ip), 30));
    });
    let mut sockets = SocketSet::new(vec![]);
    let mut next_port = EPHEMERAL_START;
    let mut pending_connect: Option<(SocketHandle, oneshot::Sender<io::Result<DuplexStream>>)> =
        None;
    let mut active: Option<ActiveConn> = None;
    let mut enobufs_backoff: Option<Pin<Box<Sleep>>> = None;
    let mut smoltcp_timer = Box::pin(tokio::time::sleep(Duration::ZERO));
    let mut raw_rx = [0u8; 4096];
    let mut app_read_buf = [0u8; 16 * 1024];

    let driver = poll_fn(|cx| {
        let mut steps = 0usize;
        loop {
            let mut progress = false;
            let mut tx_blocked = false;

            // 1. Accept new outbound connect requests.
            if let Poll::Ready(req_opt) = connect_rx.poll_recv(cx) {
                match req_opt {
                    None => return Poll::Ready(()),
                    Some(req) => {
                        if let Some((old_h, old_reply)) = pending_connect.take() {
                            sockets.get_mut::<tcp::Socket>(old_h).abort();
                            sockets.remove(old_h);
                            let _ = old_reply.send(Err(io::Error::new(
                                io::ErrorKind::ConnectionAborted,
                                "superseded by new carrier TCP connect",
                            )));
                        }
                        if let Some(old_conn) = active.take() {
                            sockets.get_mut::<tcp::Socket>(old_conn.handle).abort();
                            sockets.remove(old_conn.handle);
                        }
                        let local_port = next_port;
                        next_port = if next_port >= EPHEMERAL_END {
                            EPHEMERAL_START
                        } else {
                            next_port + 1
                        };
                        let mut sock = new_tcp_socket();
                        match sock.connect(iface.context(), (req.dst_ip, req.dst_port), local_port)
                        {
                            Ok(()) => {
                                let handle = sockets.add(sock);
                                pending_connect = Some((handle, req.reply));
                                progress = true;
                            }
                            Err(e) => {
                                let _ = req.reply.send(Err(io::Error::other(format!(
                                    "carrier TCP connect: {e:?}"
                                ))));
                            }
                        }
                    }
                }
            }

            // 2. Drain incoming Ethernet frames from UnixDatagram.
            while device.rx_queue.len() < RX_QUEUE_CAP {
                match dgram.try_recv(&mut raw_rx) {
                    Ok(n) if n > 0 => {
                        device.rx_queue.push_back(raw_rx[..n].to_vec());
                        progress = true;
                    }
                    Ok(_) => {}
                    Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                        match dgram.poll_recv_ready(cx) {
                            Poll::Ready(Ok(())) => continue,
                            Poll::Pending => break,
                            Poll::Ready(Err(_)) => return Poll::Ready(()),
                        }
                    }
                    Err(_) => return Poll::Ready(()),
                }
            }

            // 3. Advance smoltcp state machine.
            let now = SmolInstant::now();
            if iface.poll(now, &mut device, &mut sockets) == PollResult::SocketStateChanged {
                progress = true;
            }

            // 4. Flush outgoing Ethernet frames with ENOBUFS backoff.
            if let Some(sleep) = enobufs_backoff.as_mut() {
                if sleep.as_mut().poll(cx).is_ready() {
                    enobufs_backoff = None;
                    progress = true;
                } else {
                    tx_blocked = true;
                }
            }
            if enobufs_backoff.is_none() {
                while let Some(frame) = device.tx_queue.front() {
                    match dgram.try_send(frame) {
                        Ok(_) => {
                            device.tx_queue.pop_front();
                            progress = true;
                        }
                        // On macOS XNU, AF_UNIX SOCK_DGRAM returns ENOBUFS when the
                        // peer socket buffer is transiently full; back off briefly
                        // instead of dropping frames or busy-looping.
                        Err(e) if e.raw_os_error() == Some(libc::ENOBUFS) => {
                            let mut sleep = Box::pin(tokio::time::sleep(ENOBUFS_BACKOFF));
                            let _ = sleep.as_mut().poll(cx);
                            enobufs_backoff = Some(sleep);
                            tx_blocked = true;
                            break;
                        }
                        Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                            match dgram.poll_send_ready(cx) {
                                Poll::Ready(Ok(())) => continue,
                                Poll::Pending => {
                                    tx_blocked = true;
                                    break;
                                }
                                Poll::Ready(Err(_)) => return Poll::Ready(()),
                            }
                        }
                        Err(_) => return Poll::Ready(()),
                    }
                }
            }

            // 5. Check pending TCP handshake.
            if let Some((handle, reply)) = pending_connect.take() {
                if reply.is_closed() {
                    sockets.get_mut::<tcp::Socket>(handle).abort();
                    sockets.remove(handle);
                    progress = true;
                } else {
                    match sockets.get::<tcp::Socket>(handle).state() {
                        State::Established => {
                            let (app_io, driver_io) = tokio::io::duplex(TCP_BUF_SIZE);
                            if reply.send(Ok(app_io)).is_ok() {
                                active = Some(ActiveConn {
                                    handle,
                                    io: driver_io,
                                    app_write_closed: false,
                                    peer_eof_sent: false,
                                });
                            } else {
                                sockets.get_mut::<tcp::Socket>(handle).abort();
                                sockets.remove(handle);
                            }
                            progress = true;
                        }
                        State::Closed => {
                            let _ = reply.send(Err(io::Error::new(
                                io::ErrorKind::ConnectionRefused,
                                "dom0 TCP connection refused",
                            )));
                            sockets.remove(handle);
                            progress = true;
                        }
                        _ => {
                            pending_connect = Some((handle, reply));
                        }
                    }
                }
            }

            // 6. Pump bytes between active smoltcp TCP socket and DuplexStream.
            if let Some(mut conn) = active.take() {
                let mut remove_conn = false;
                {
                    let sock = sockets.get_mut::<tcp::Socket>(conn.handle);

                    // App -> TCP
                    if !conn.app_write_closed && sock.can_send() {
                        let space = sock.send_capacity().saturating_sub(sock.send_queue());
                        let max_read = space.min(app_read_buf.len());
                        if max_read > 0 {
                            let mut rb = ReadBuf::new(&mut app_read_buf[..max_read]);
                            match Pin::new(&mut conn.io).poll_read(cx, &mut rb) {
                                Poll::Ready(Ok(())) => {
                                    let filled = rb.filled();
                                    if filled.is_empty() {
                                        conn.app_write_closed = true;
                                        sock.close();
                                        progress = true;
                                    } else if sock.send_slice(filled).is_ok() {
                                        progress = true;
                                    }
                                }
                                Poll::Ready(Err(_)) => {
                                    conn.app_write_closed = true;
                                    sock.abort();
                                    progress = true;
                                }
                                Poll::Pending => {}
                            }
                        }
                    }

                    // TCP -> App (zero-copy backpressure via poll_write)
                    if sock.can_recv() {
                        let mut app_broken = false;
                        let wrote = sock
                            .recv(|data| match Pin::new(&mut conn.io).poll_write(cx, data) {
                                Poll::Ready(Ok(n)) => (n, n),
                                Poll::Ready(Err(_)) => {
                                    app_broken = true;
                                    (0, 0)
                                }
                                Poll::Pending => (0, 0),
                            })
                            .unwrap_or(0);
                        if wrote > 0 {
                            progress = true;
                        }
                        if app_broken {
                            sock.abort();
                            remove_conn = true;
                            progress = true;
                        }
                    }

                    // Remote FIN -> App shutdown
                    if !remove_conn
                        && !sock.may_recv()
                        && !sock.can_recv()
                        && !conn.peer_eof_sent
                        && Pin::new(&mut conn.io).poll_shutdown(cx).is_ready()
                    {
                        conn.peer_eof_sent = true;
                        progress = true;
                    }

                    if matches!(sock.state(), State::Closed | State::TimeWait) {
                        remove_conn = true;
                    }
                }

                if remove_conn {
                    sockets.get_mut::<tcp::Socket>(conn.handle).abort();
                    sockets.remove(conn.handle);
                    progress = true;
                } else {
                    active = Some(conn);
                }
            }

            if progress {
                steps += 1;
                if steps >= MAX_POLL_STEPS {
                    cx.waker().wake_by_ref();
                    return Poll::Pending;
                }
                continue;
            }

            // 7. Schedule smoltcp retransmit/keepalive timer.
            // When TX is blocked (ENOBUFS backoff or send readiness pending) or
            // the TX queue is full, do not spin on poll_delay == 0: the backoff
            // timer or send-ready waker will wake us once frames can drain.
            let now = SmolInstant::now();
            match iface.poll_delay(now, &sockets) {
                Some(delay) if delay == SmolDuration::ZERO => {
                    if !tx_blocked && device.tx_queue.len() < TX_QUEUE_CAP {
                        steps += 1;
                        if steps >= MAX_POLL_STEPS {
                            cx.waker().wake_by_ref();
                            return Poll::Pending;
                        }
                        continue;
                    }
                }
                Some(delay) => {
                    let deadline = Instant::now() + Duration::from_micros(delay.total_micros());
                    smoltcp_timer.as_mut().reset(deadline);
                    if smoltcp_timer.as_mut().poll(cx).is_ready() {
                        steps += 1;
                        if steps >= MAX_POLL_STEPS {
                            cx.waker().wake_by_ref();
                            return Poll::Pending;
                        }
                        continue;
                    }
                }
                None => {}
            }

            return Poll::Pending;
        }
    });

    tokio::select! {
        _ = driver => {}
        _ = async {
            while !*stop_rx.borrow_and_update() {
                if stop_rx.changed().await.is_err() {
                    break;
                }
            }
        } => {}
    }
}

/// Test helper: a minimal smoltcp TCP listener over the peer end of a
/// `UnixDatagram` pair, simulating `l4h-dom0d`'s kernel TCP stack on
/// `169.254.77.2:8180` in unit tests without Virtualization.framework.
#[cfg(test)]
pub(super) struct TestPeerTcpListener {
    accept_rx: mpsc::Receiver<DuplexStream>,
    stop_tx: watch::Sender<bool>,
    _driver: DriverGuard,
}

#[cfg(test)]
impl TestPeerTcpListener {
    pub(super) fn start(
        guest_socket: std::os::unix::net::UnixDatagram,
        listen_port: u16,
    ) -> io::Result<Self> {
        guest_socket.set_nonblocking(true)?;
        let dgram = UnixDatagram::from_std(guest_socket)?;
        let (accept_tx, accept_rx) = mpsc::channel(8);
        let (stop_tx, stop_rx) = watch::channel(false);
        let handle = tokio::spawn(run_peer_listener(dgram, listen_port, accept_tx, stop_rx));
        Ok(Self {
            accept_rx,
            stop_tx,
            _driver: DriverGuard(handle),
        })
    }

    pub(super) async fn accept(&mut self) -> Option<DuplexStream> {
        self.accept_rx.recv().await
    }

    pub(super) fn stop(&self) {
        self.stop_tx.send_replace(true);
    }
}

#[cfg(test)]
async fn run_peer_listener(
    dgram: UnixDatagram,
    listen_port: u16,
    accept_tx: mpsc::Sender<DuplexStream>,
    mut stop_rx: watch::Receiver<bool>,
) {
    let mut device = DgramDevice::new();
    let cfg = Config::new(HardwareAddress::Ethernet(EthernetAddress(GUEST_MAC)));
    let mut iface = Interface::new(cfg, &mut device, SmolInstant::now());
    iface.update_ip_addrs(|addrs| {
        let _ = addrs.push(IpCidr::new(IpAddress::Ipv4(GUEST_IP), 30));
    });
    let mut sockets = SocketSet::new(vec![]);
    let mut listener_handle: Option<SocketHandle> = None;
    let mut conns: Vec<ActiveConn> = Vec::new();
    let mut raw_rx = [0u8; 4096];
    let mut app_read_buf = [0u8; 16 * 1024];
    let mut enobufs_backoff: Option<Pin<Box<Sleep>>> = None;
    let mut smoltcp_timer = Box::pin(tokio::time::sleep(Duration::ZERO));

    let driver = poll_fn(|cx| {
        let mut steps = 0usize;
        loop {
            let mut progress = false;
            let mut tx_blocked = false;

            if listener_handle.is_none() {
                let mut s = new_tcp_socket();
                s.listen(listen_port).expect("listen port");
                listener_handle = Some(sockets.add(s));
                progress = true;
            }

            while device.rx_queue.len() < RX_QUEUE_CAP {
                match dgram.try_recv(&mut raw_rx) {
                    Ok(n) if n > 0 => {
                        device.rx_queue.push_back(raw_rx[..n].to_vec());
                        progress = true;
                    }
                    Ok(_) => {}
                    Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                        match dgram.poll_recv_ready(cx) {
                            Poll::Ready(Ok(())) => continue,
                            Poll::Pending => break,
                            Poll::Ready(Err(_)) => return Poll::Ready(()),
                        }
                    }
                    Err(_) => return Poll::Ready(()),
                }
            }

            let now = SmolInstant::now();
            if iface.poll(now, &mut device, &mut sockets) == PollResult::SocketStateChanged {
                progress = true;
            }

            if let Some(sleep) = enobufs_backoff.as_mut() {
                if sleep.as_mut().poll(cx).is_ready() {
                    enobufs_backoff = None;
                    progress = true;
                } else {
                    tx_blocked = true;
                }
            }
            if enobufs_backoff.is_none() {
                while let Some(frame) = device.tx_queue.front() {
                    match dgram.try_send(frame) {
                        Ok(_) => {
                            device.tx_queue.pop_front();
                            progress = true;
                        }
                        Err(e) if e.raw_os_error() == Some(libc::ENOBUFS) => {
                            let mut sleep = Box::pin(tokio::time::sleep(ENOBUFS_BACKOFF));
                            let _ = sleep.as_mut().poll(cx);
                            enobufs_backoff = Some(sleep);
                            tx_blocked = true;
                            break;
                        }
                        Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                            match dgram.poll_send_ready(cx) {
                                Poll::Ready(Ok(())) => continue,
                                Poll::Pending => {
                                    tx_blocked = true;
                                    break;
                                }
                                Poll::Ready(Err(_)) => return Poll::Ready(()),
                            }
                        }
                        Err(_) => return Poll::Ready(()),
                    }
                }
            }

            if let Some(lh) = listener_handle
                && sockets.get::<tcp::Socket>(lh).state() == State::Established
            {
                let (app_io, driver_io) = tokio::io::duplex(TCP_BUF_SIZE);
                if accept_tx.try_send(app_io).is_ok() {
                    conns.push(ActiveConn {
                        handle: lh,
                        io: driver_io,
                        app_write_closed: false,
                        peer_eof_sent: false,
                    });
                    listener_handle = None;
                    progress = true;
                }
            }

            let mut i = 0;
            while i < conns.len() {
                let mut remove = false;
                {
                    let conn = &mut conns[i];
                    let sock = sockets.get_mut::<tcp::Socket>(conn.handle);
                    if !conn.app_write_closed && sock.can_send() {
                        let space = sock.send_capacity().saturating_sub(sock.send_queue());
                        let max_read = space.min(app_read_buf.len());
                        if max_read > 0 {
                            let mut rb = ReadBuf::new(&mut app_read_buf[..max_read]);
                            match Pin::new(&mut conn.io).poll_read(cx, &mut rb) {
                                Poll::Ready(Ok(())) => {
                                    let filled = rb.filled();
                                    if filled.is_empty() {
                                        conn.app_write_closed = true;
                                        sock.close();
                                        progress = true;
                                    } else if sock.send_slice(filled).is_ok() {
                                        progress = true;
                                    }
                                }
                                Poll::Ready(Err(_)) => {
                                    conn.app_write_closed = true;
                                    sock.abort();
                                    progress = true;
                                }
                                Poll::Pending => {}
                            }
                        }
                    }
                    if sock.can_recv() {
                        let mut broken = false;
                        let wrote = sock
                            .recv(|data| match Pin::new(&mut conn.io).poll_write(cx, data) {
                                Poll::Ready(Ok(n)) => (n, n),
                                Poll::Ready(Err(_)) => {
                                    broken = true;
                                    (0, 0)
                                }
                                Poll::Pending => (0, 0),
                            })
                            .unwrap_or(0);
                        if wrote > 0 {
                            progress = true;
                        }
                        if broken {
                            sock.abort();
                            remove = true;
                            progress = true;
                        }
                    }
                    if !remove
                        && !sock.may_recv()
                        && !sock.can_recv()
                        && !conn.peer_eof_sent
                        && Pin::new(&mut conn.io).poll_shutdown(cx).is_ready()
                    {
                        conn.peer_eof_sent = true;
                        progress = true;
                    }
                    if matches!(sock.state(), State::Closed | State::TimeWait) {
                        remove = true;
                    }
                }
                if remove {
                    let conn = conns.swap_remove(i);
                    sockets.get_mut::<tcp::Socket>(conn.handle).abort();
                    sockets.remove(conn.handle);
                    progress = true;
                } else {
                    i += 1;
                }
            }

            if progress {
                steps += 1;
                if steps >= MAX_POLL_STEPS {
                    cx.waker().wake_by_ref();
                    return Poll::Pending;
                }
                continue;
            }

            let now = SmolInstant::now();
            match iface.poll_delay(now, &sockets) {
                Some(delay) if delay == SmolDuration::ZERO => {
                    if !tx_blocked && device.tx_queue.len() < TX_QUEUE_CAP {
                        steps += 1;
                        if steps >= MAX_POLL_STEPS {
                            cx.waker().wake_by_ref();
                            return Poll::Pending;
                        }
                        continue;
                    }
                }
                Some(delay) => {
                    let deadline = Instant::now() + Duration::from_micros(delay.total_micros());
                    smoltcp_timer.as_mut().reset(deadline);
                    if smoltcp_timer.as_mut().poll(cx).is_ready() {
                        steps += 1;
                        if steps >= MAX_POLL_STEPS {
                            cx.waker().wake_by_ref();
                            return Poll::Pending;
                        }
                        continue;
                    }
                }
                None => {}
            }

            return Poll::Pending;
        }
    });

    tokio::select! {
        _ = driver => {}
        _ = async {
            while !*stop_rx.borrow_and_update() {
                if stop_rx.changed().await.is_err() {
                    break;
                }
            }
        } => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    #[tokio::test]
    async fn l2_tcp_roundtrip_and_reconnect_over_unix_datagram() {
        let (host, guest_fd) = socket_pair().unwrap();
        let guest: std::os::unix::net::UnixDatagram = guest_fd.into();
        let mut peer = TestPeerTcpListener::start(guest, GUEST_TCP_PORT).unwrap();
        let stack = CarrierTcpStack::new(host).unwrap();

        for round in 0..2 {
            let (client_res, server_opt) =
                tokio::join!(stack.connect(GUEST_IP, GUEST_TCP_PORT), peer.accept());
            let mut client = client_res.unwrap();
            let mut server = server_opt.unwrap();

            let msg = format!("l2-tcp-round-{round}");
            client.write_all(msg.as_bytes()).await.unwrap();
            let mut buf = vec![0u8; msg.len()];
            server.read_exact(&mut buf).await.unwrap();
            assert_eq!(buf, msg.as_bytes());

            let reply = format!("ack-{round}");
            server.write_all(reply.as_bytes()).await.unwrap();
            server.shutdown().await.unwrap();
            let mut out = Vec::new();
            client.read_to_end(&mut out).await.unwrap();
            assert_eq!(out, reply.as_bytes());

            client.shutdown().await.unwrap();
            drop(client);
            drop(server);
        }

        stack.close();
        peer.stop();
    }

    #[tokio::test]
    async fn tx_queue_saturation_and_enobufs_do_not_spin_and_recover() {
        // Use a small peer receive buffer so a large burst triggers ENOBUFS and
        // saturates DgramDevice's 64-frame TX queue on a single-threaded Tokio runtime.
        let (host, guest) = std::os::unix::net::UnixDatagram::pair().unwrap();
        let small: libc::c_int = 8192;
        for fd in [host.as_raw_fd(), guest.as_raw_fd()] {
            for opt in [libc::SO_SNDBUF, libc::SO_RCVBUF] {
                unsafe {
                    libc::setsockopt(
                        fd,
                        libc::SOL_SOCKET,
                        opt,
                        (&raw const small).cast(),
                        std::mem::size_of::<libc::c_int>() as libc::socklen_t,
                    );
                }
            }
        }
        host.set_nonblocking(true).unwrap();

        let mut peer = TestPeerTcpListener::start(guest, GUEST_TCP_PORT).unwrap();
        let stack = CarrierTcpStack::new(host).unwrap();
        let (client_res, server_opt) =
            tokio::join!(stack.connect(GUEST_IP, GUEST_TCP_PORT), peer.accept());
        let mut client = client_res.unwrap();
        let mut server = server_opt.unwrap();

        // Blast 256 KiB from client while delaying server reads; if run_stack
        // spun on TX-full + ENOBUFS, this current_thread runtime would deadlock
        // and never advance the timer or server reader.
        let payload: Vec<u8> = (0..(256 * 1024)).map(|i| (i % 251) as u8).collect();
        let to_send = payload.clone();
        let writer = tokio::spawn(async move {
            client.write_all(&to_send).await.unwrap();
            client.shutdown().await.unwrap();
        });

        tokio::time::sleep(Duration::from_millis(80)).await;
        let mut received = Vec::with_capacity(payload.len());
        tokio::time::timeout(Duration::from_secs(10), server.read_to_end(&mut received))
            .await
            .expect("stack spun or stalled under TX saturation")
            .unwrap();
        writer.await.unwrap();
        assert_eq!(received, payload);

        stack.close();
        peer.stop();
    }
}
