use super::{Fault, write};
use crate::backend::LocalDom0Backend;
use std::{sync::Arc, time::Duration};
use tokio::{
    io::{AsyncRead, AsyncWrite, AsyncWriteExt},
    net::TcpStream,
};
use vmm_core::{BootIdentity, Error, Result};
use vmm_guest_proto::{
    PROTOCOL_VERSION,
    frame::{ClientFrame, write_frame},
    rpc::{Call, Hello},
};
use zeroize::Zeroizing;

pub(crate) async fn open(
    backend: &LocalDom0Backend,
    boot: &BootIdentity,
    call: Call,
) -> Result<TcpStream> {
    let endpoint = backend.open_guest_runtime(boot)?;
    let hello = ClientFrame::Hello(Box::new(Hello {
        version: PROTOCOL_VERSION,
        token: endpoint.token,
        call,
    }));
    let mut bytes = Zeroizing::new(Vec::new());
    write_frame(&mut *bytes, &hello)?;
    let mut socket =
        tokio::time::timeout(Duration::from_secs(5), TcpStream::connect(endpoint.address))
            .await
            .map_err(|_| Error::Interrupted)??;
    backend.open_guest_runtime(boot)?;
    tokio::time::timeout(Duration::from_secs(5), socket.write_all(&bytes))
        .await
        .map_err(|_| Error::Interrupted)??;
    Ok(socket)
}

#[cfg(any(target_os = "linux", test))]
pub(crate) async fn receive(socket: &mut TcpStream) -> Result<vmm_guest_proto::frame::ServerFrame> {
    use tokio::io::AsyncReadExt;
    use vmm_guest_proto::frame::{MAX_FRAME_BYTES, read_frame};
    let n = socket.read_u32().await? as usize;
    if n == 0 || n > MAX_FRAME_BYTES {
        return Err(Error::Invalid("guest frame size"));
    }
    let mut frame = Zeroizing::new(vec![0; 4 + n]);
    frame[..4].copy_from_slice(&(n as u32).to_be_bytes());
    socket.read_exact(&mut frame[4..]).await?;
    read_frame(&mut frame.as_slice())?.ok_or(Error::Interrupted)
}

pub(super) async fn serve<S: AsyncRead + AsyncWrite + Unpin>(
    mut stream: S,
    host: Option<&Arc<LocalDom0Backend>>,
    boot: &BootIdentity,
    call: Call,
) -> Result<()> {
    let result = match host {
        Some(host) => open(host, boot, call).await.map_err(Fault::from),
        None => Err(Fault::Fenced),
    };
    match result {
        Ok(mut guest) => {
            write(&mut stream, &Ok::<_, Fault>(())).await?;
            tokio::io::copy_bidirectional(&mut stream, &mut guest).await?;
            Ok(())
        }
        Err(fault) => write(&mut stream, &Err::<(), _>(fault)).await,
    }
}
