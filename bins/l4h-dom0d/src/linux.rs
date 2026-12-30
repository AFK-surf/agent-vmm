use std::{
    os::unix::fs::{FileTypeExt, PermissionsExt},
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};
use tokio::{
    net::{TcpListener, UnixListener, UnixStream},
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
    remote::{serve_connection, serve_host_connection},
};

const USAGE: &str = "usage: l4h-dom0d CONFIG.json [--init-pool] [--trusted-unix SOCKET]";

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
    let path = args.next().ok_or(USAGE)?;
    let mut init = false;
    let mut trusted_path = None;
    while let Some(flag) = args.next() {
        if flag == "--init-pool" && !init {
            init = true;
        } else if flag == "--trusted-unix" && trusted_path.is_none() {
            trusted_path = Some(PathBuf::from(args.next().ok_or(USAGE)?));
        } else {
            return Err(USAGE.into());
        }
    }
    let mut config = Dom0Config::read(Path::new(&path))?;
    let socket = config.socket.take();
    if socket.is_none() && trusted_path.is_none() && config.carrier_quic_listen.is_none() {
        return Err("configure a Unix or carrier QUIC control listener".into());
    }
    let quic = config
        .carrier_quic_listen
        .map(crate::quic::Server::bind)
        .transpose()?;
    let tls_config = config.tls.take();
    let mut handle = config.open(init).await?;
    let backend = handle.backend.clone();
    if let Some(q) = &quic {
        backend.set_remote_share_dialer(q.dialer());
    }
    let tls = match tls_config {
        Some(t) => Some((TcpListener::bind(t.listen).await?, acceptor(&t)?)),
        None => None,
    };
    let unix = match socket {
        Some(path) => Some(bind_unix(&path).await?),
        None => None,
    };
    let trusted = match trusted_path {
        Some(path) => Some(bind_unix(&path).await?),
        None => None,
    };
    let control_server = async {
        let permits = Arc::new(Semaphore::new(128));
        loop {
            let permit = permits.clone().acquire_owned().await?;
            let b = backend.clone();
            tokio::select! {
                s=optional(unix.as_ref().map(UnixListener::accept))=>{let (s,_)=s?;tokio::spawn(async move{let _permit=permit;let _=serve_connection(s,b.as_ref()).await;});},
                s=async{match &tls{Some((tcp,a))=>tcp.accept().await.map(|(s,_)|(s,a.clone())),None=>std::future::pending().await}}=>{
                    let (s,a)=s?;
                    tokio::spawn(async move{
                        let _permit=permit;
                        if let Ok(Ok(s))=tokio::time::timeout(Duration::from_secs(10),a.accept(s)).await{let _=serve_connection(s,b.as_ref()).await;}
                    });
                }
            }
        }
    };
    let quic_server = async {
        match quic {
            Some(server) => server.serve(backend.clone()).await,
            None => std::future::pending().await,
        }
    };
    let trusted_server = async {
        let Some(listener) = trusted else {
            return std::future::pending().await;
        };
        // SO_PEERCRED identifies the connector at connect time.
        let uid = unsafe { libc::geteuid() };
        let permits = Arc::new(Semaphore::new(128));
        loop {
            let (stream, _) = listener.accept().await?;
            if !same_uid(&stream, uid) {
                continue;
            }
            let Ok(permit) = permits.clone().try_acquire_owned() else {
                continue;
            };
            let backend = backend.clone();
            tokio::spawn(async move {
                let _permit = permit;
                let _ = serve_host_connection(stream, &backend).await;
            });
        }
    };
    tokio::select! {
        result = handle.wait() => result,
        result = control_server => result,
        result = quic_server => result,
        result = trusted_server => result,
    }
}

fn same_uid(stream: &UnixStream, uid: libc::uid_t) -> bool {
    stream
        .peer_cred()
        .is_ok_and(|credential| credential.uid() == uid)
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

    #[tokio::test]
    async fn trusted_unix_requires_the_current_uid() {
        let (stream, _peer) = UnixStream::pair().unwrap();
        let uid = unsafe { libc::geteuid() };
        assert!(same_uid(&stream, uid));
        assert!(!same_uid(&stream, uid ^ 1));
    }
}
