use std::{
    os::unix::fs::{FileTypeExt, PermissionsExt},
    path::Path,
    sync::Arc,
    time::Duration,
};
use tokio::{
    net::{TcpListener, UnixListener},
    sync::Semaphore,
};
use tokio_rustls::{
    TlsAcceptor,
    rustls::{
        RootCertStore, ServerConfig,
        pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject},
        server::WebPkiClientVerifier,
    },
};
use vmm_dom0::{
    local::{Dom0Config, Result, TlsConfig, private_dir},
    remote::{DaemonAccess, serve_daemon_connection},
};

fn acceptor(c: &TlsConfig) -> Result<TlsAcceptor> {
    let mut roots = RootCertStore::empty();
    for cert in CertificateDer::pem_file_iter(&c.client_ca)? {
        roots.add(cert?)?;
    }
    let verifier = WebPkiClientVerifier::builder(Arc::new(roots)).build()?;
    let chain = CertificateDer::pem_file_iter(&c.certificate)?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    let tls = ServerConfig::builder()
        .with_client_cert_verifier(verifier)
        .with_single_cert(chain, PrivateKeyDer::from_pem_file(&c.key)?)?;
    Ok(TlsAcceptor::from(Arc::new(tls)))
}
pub async fn run() -> Result<()> {
    let mut args = std::env::args_os().skip(1);
    let path = args
        .next()
        .ok_or("usage: l4h-dom0d CONFIG.json [--init-pool]")?;
    let init = match args.next() {
        None => false,
        Some(flag) if flag == "--init-pool" && args.next().is_none() => true,
        _ => return Err("usage: l4h-dom0d CONFIG.json [--init-pool]".into()),
    };
    let mut config = Dom0Config::read(Path::new(&path))?;
    let socket = config.socket.take();
    let carrier_listen = config.carrier_listen.take();
    if socket.is_none() && carrier_listen.is_none() {
        return Err("configure a Unix or carrier control listener".into());
    }
    let tls_config = config.tls.take();
    let (mut handle, carrier) = init_and_bind_carrier(carrier_listen, config.open(init)).await?;
    let backend = handle.backend.clone();
    if let Some(c) = &carrier {
        backend.set_remote_share_dialer(c.dialer());
    }
    let tls = match tls_config {
        Some(t) => Some((TcpListener::bind(t.listen).await?, acceptor(&t)?)),
        None => None,
    };
    let unix = match socket {
        Some(path) => Some(bind_unix(&path).await?),
        None => None,
    };
    // SAFETY: geteuid reads a process property and takes no arguments.
    let uid = unsafe { libc::geteuid() };
    let control_server = async {
        let stream_permits = Arc::new(Semaphore::new(1024));
        let permits = Arc::new(Semaphore::new(128));
        loop {
            let permit = permits.clone().acquire_owned().await?;
            let b = backend.clone();
            let streams = stream_permits.clone();
            tokio::select! {
                accepted = optional(unix.as_ref().map(UnixListener::accept)) => {
                    let (socket, _) = accepted?;
                    let access = if socket.peer_cred().is_ok_and(|cred| cred.uid() == uid) {
                        DaemonAccess::TrustedUnix
                    } else {
                        DaemonAccess::Remote
                    };
                    tokio::spawn(async move {
                        let _ = serve_daemon_connection(socket, &b, access, permit, streams).await;
                    });
                }
                accepted = async {
                    match &tls {
                        Some((listener, acceptor)) => listener.accept().await
                            .map(|(socket, _)| (socket, acceptor.clone())),
                        None => std::future::pending().await,
                    }
                } => {
                    let (socket, acceptor) = accepted?;
                    tokio::spawn(async move {
                        if let Ok(Ok(socket)) = tokio::time::timeout(
                            Duration::from_secs(10), acceptor.accept(socket)
                        ).await {
                            let _ = serve_daemon_connection(socket, &b, DaemonAccess::Remote, permit, streams).await;
                        }
                    });
                }
            }
        }
    };
    let carrier_server = async {
        match carrier {
            Some(server) => server.serve(backend.clone()).await,
            None => std::future::pending().await,
        }
    };
    tokio::select! {
        result = handle.wait() => result,
        result = control_server => result,
        result = carrier_server => result,
    }
}

async fn init_and_bind_carrier<T, F>(
    carrier_listen: Option<std::net::SocketAddr>,
    init: F,
) -> Result<(T, Option<crate::carrier::Server>)>
where
    F: Future<Output = Result<T>>,
{
    let state = init.await?;
    let carrier = match carrier_listen {
        Some(addr) => Some(crate::carrier::Server::bind(addr).await?),
        None => None,
    };
    Ok((state, carrier))
}

async fn optional<F: Future>(future: Option<F>) -> F::Output {
    match future {
        Some(f) => f.await,
        None => std::future::pending().await,
    }
}

async fn bind_unix(socket: &Path) -> Result<UnixListener> {
    private_dir(socket.parent().ok_or("socket directory")?)?;
    // The exclusive backend instance lock is already held. An active listener
    // at this path belongs to a different installation.
    if let Ok(m) = std::fs::symlink_metadata(socket) {
        if !m.file_type().is_socket() {
            return Err("control socket path occupied".into());
        }
        match tokio::net::UnixStream::connect(socket).await {
            Err(e) if e.kind() == std::io::ErrorKind::ConnectionRefused => {
                std::fs::remove_file(socket)?
            }
            _ => return Err("control socket in use".into()),
        }
    }
    let unix = UnixListener::bind(socket)?;
    std::fs::set_permissions(socket, std::fs::Permissions::from_mode(0o600))?;
    Ok(unix)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::{Ipv4Addr, SocketAddr};

    fn pick_unused_addr() -> SocketAddr {
        let listener = std::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
        listener.local_addr().unwrap()
    }

    #[tokio::test]
    async fn carrier_listener_stays_unbound_until_backend_init_succeeds() {
        let addr = pick_unused_addr();
        let (release_tx, release_rx) = tokio::sync::oneshot::channel::<()>();
        let init_task = tokio::spawn(init_and_bind_carrier(Some(addr), async move {
            release_rx.await.unwrap();
            Ok::<_, Box<dyn std::error::Error + Send + Sync>>(())
        }));

        tokio::time::sleep(Duration::from_millis(50)).await;
        let err = tokio::net::TcpStream::connect(addr).await.unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::ConnectionRefused);

        release_tx.send(()).unwrap();
        let ((), server) = init_task.await.unwrap().unwrap();
        let _server = server.expect("carrier server bound");
        tokio::net::TcpStream::connect(addr).await.unwrap();
    }

    #[tokio::test]
    async fn carrier_listener_is_not_bound_when_backend_init_fails() {
        let addr = pick_unused_addr();
        let res: Result<((), Option<crate::carrier::Server>)> =
            init_and_bind_carrier(Some(addr), async { Err("init failed".into()) }).await;
        assert!(res.is_err());
        let err = tokio::net::TcpStream::connect(addr).await.unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::ConnectionRefused);
    }
}
