//! Host worker for Guest calls that carry byte streams. The Pion daemon
//! selects the authorized boot and starts one worker per connection.
mod build;

use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    io::{self, Read, Write},
    net::{Ipv4Addr, SocketAddr, SocketAddrV4},
    path::PathBuf,
    sync::Arc,
    time::Duration,
};
use tokio::{
    io::copy_bidirectional,
    net::{TcpListener, TcpStream, UnixStream},
    runtime::Handle,
    sync::{Semaphore, oneshot},
    task::JoinSet,
};
use vmm_carrier_macos::client::CarrierClient;
use vmm_core::{AccessMode, BootIdentity, backend::Dom0Backend};
use vmm_dom0::remote::{Connect, RemoteDom0Client, RemoteImageStage, RemoteWorkspace};
use vmm_guest_proto::{
    client::{Client, ClientError, ExecEvent, GuestStream},
    rpc::{
        CommandSpec, ExecRequest, ProcessStopRequest, ReadLogsRequest, Signal, TtySize,
        WorkspaceImportRequest, WorkspaceReadRequest, WorkspaceTarget, WorkspaceWriteRequest,
    },
};

type Error = Box<dyn std::error::Error + Send + Sync>;

#[derive(Clone, Deserialize)]
#[serde(tag = "kind", rename_all = "lowercase")]
enum Endpoint {
    Linux { socket: PathBuf },
    Carrier { socket: PathBuf },
}

#[async_trait::async_trait]
impl Connect for Endpoint {
    async fn connect(&self) -> io::Result<UnixStream> {
        match self {
            Self::Linux { socket } => UnixStream::connect(socket).await,
            Self::Carrier { socket } => CarrierClient::new(socket).open_vsock(8180).await,
        }
    }
}

impl Endpoint {
    fn dom0(&self) -> RemoteDom0Client {
        RemoteDom0Client::transport(std::sync::Arc::new(self.clone()))
    }

    fn guest(&self, boot: BootIdentity) -> Client {
        let endpoint = self.clone();
        let handle = Handle::current();
        Client::bound(boot.instance_id.clone(), move |timeout| {
            let endpoint = &endpoint;
            let result = handle.block_on(tokio::time::timeout(timeout, async {
                let guest = endpoint
                    .dom0()
                    .open_guest_runtime(&boot)
                    .await
                    .map_err(io::Error::other)?;
                let stream = match endpoint {
                    Self::Linux { .. } => {
                        let address = SocketAddr::V4(guest.address);
                        let tcp = tokio::net::TcpStream::connect(address).await?.into_std()?;
                        tcp.set_nonblocking(false)?;
                        GuestStream::Tcp(tcp)
                    }
                    Self::Carrier { socket } => {
                        let socket = CarrierClient::new(socket)
                            .connect_guest_rpc(*guest.address.ip(), guest.address.port())
                            .await?
                            .into_std()?;
                        socket.set_nonblocking(false)?;
                        GuestStream::Unix(socket)
                    }
                };
                Ok::<_, io::Error>((stream, guest.token))
            }));
            result
                .map_err(|error| ClientError::Io(io::Error::other(error)))?
                .map_err(ClientError::Io)
        })
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Plan {
    endpoint: Endpoint,
    action: Action,
}

#[derive(Deserialize)]
#[serde(tag = "method", rename_all = "snake_case", deny_unknown_fields)]
enum Action {
    Exec {
        boot: BootIdentity,
        argv: Vec<String>,
        tty: Option<TtySize>,
        interactive: bool,
    },
    FileRead {
        boot: BootIdentity,
        path: String,
        max_bytes: u64,
    },
    FileWrite {
        boot: BootIdentity,
        path: String,
        request: String,
    },
    ProcessList {
        boot: BootIdentity,
    },
    LogsRead {
        boot: BootIdentity,
    },
    ProcessKill {
        boot: BootIdentity,
        process: String,
    },
    VolumeExport {
        scope: String,
        volume: String,
    },
    VolumeImport {
        scope: String,
        volume: String,
        path: String,
        request: String,
    },
    InstallImage {
        archive: PathBuf,
        manifest: [u8; 32],
    },
    Build {
        context: PathBuf,
        dockerfile: String,
        request: String,
        internet: bool,
    },
    Forward {
        boot: BootIdentity,
        address: Ipv4Addr,
        host_port: u16,
        guest_port: u16,
    },
}

fn frame(out: &mut impl Write, tag: Option<u8>, bytes: &[u8]) -> io::Result<()> {
    let length =
        u32::try_from(bytes.len() + usize::from(tag.is_some())).map_err(io::Error::other)?;
    out.write_all(&length.to_be_bytes())?;
    if let Some(tag) = tag {
        out.write_all(&[tag])?;
    }
    out.write_all(bytes)?;
    out.flush()
}

struct Output(u8);

impl Write for Output {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        for chunk in bytes.chunks(32 * 1024) {
            frame(&mut io::stdout().lock(), Some(self.0), chunk)?;
        }
        Ok(bytes.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn execute(
    client: Client,
    argv: Vec<String>,
    tty: Option<TtySize>,
    interactive: bool,
) -> Result<Value, Error> {
    let mut session = client.exec_stream(ExecRequest {
        command: CommandSpec {
            argv,
            env: Vec::new(),
            workdir: None,
            user: None,
        },
        stdin: interactive,
        tty,
        timeout_ms: 0,
        max_output_bytes: 0,
    })?;
    if interactive {
        let mut input = session.input()?;
        std::thread::spawn(move || {
            let mut source = io::stdin().lock();
            let mut buffer = [0; 8192];
            loop {
                match source.read(&mut buffer) {
                    Ok(0) | Err(_) => break,
                    Ok(count) if input.write(&buffer[..count]).is_ok() => {}
                    Ok(_) => break,
                }
            }
            let _ = input.close();
        });
    }
    loop {
        match session.next_event()? {
            ExecEvent::Stdout(bytes) => Output(0).write_all(&bytes)?,
            ExecEvent::Stderr(bytes) => Output(1).write_all(&bytes)?,
            ExecEvent::Exit(result) => return Ok(serde_json::to_value(result)?),
        }
    }
}

fn workspace(path: String, volume: Option<String>) -> WorkspaceTarget {
    WorkspaceTarget { volume, path }
}

async fn run(plan: Plan) -> Result<Value, Error> {
    let endpoint = plan.endpoint;
    match plan.action {
        Action::Forward {
            boot,
            address,
            host_port,
            guest_port,
        } => forward(endpoint, boot, address, host_port, guest_port).await,
        Action::Build {
            context,
            dockerfile,
            request,
            internet,
        } => build::build(endpoint, context, dockerfile, request, internet).await,
        Action::InstallImage { archive, manifest } => {
            let stage = RemoteImageStage::upload(&endpoint, &archive, manifest).await?;
            Ok(serde_json::to_value(
                endpoint
                    .dom0()
                    .install_image_artifact(&stage.source)
                    .await?,
            )?)
        }
        action => {
            let lease = match &action {
                Action::VolumeExport { scope, volume } => Some(
                    RemoteWorkspace::acquire(&endpoint, scope, Some(volume), AccessMode::ReadOnly)
                        .await?,
                ),
                Action::VolumeImport { scope, volume, .. } => Some(
                    RemoteWorkspace::acquire(&endpoint, scope, Some(volume), AccessMode::ReadWrite)
                        .await?,
                ),
                _ => None,
            };
            tokio::task::spawn_blocking(move || run_guest(endpoint, action, lease)).await?
        }
    }
}

fn run_guest(
    endpoint: Endpoint,
    action: Action,
    lease: Option<RemoteWorkspace>,
) -> Result<Value, Error> {
    let result = match action {
        Action::Exec {
            boot,
            argv,
            tty,
            interactive,
        } => execute(endpoint.guest(boot), argv, tty, interactive)?,
        Action::LogsRead { boot } => {
            let mut result = Ok(());
            let end = endpoint.guest(boot).read_logs(
                ReadLogsRequest {
                    after_cursor: None,
                    since_unix_nanos: None,
                    tail_records: 32,
                    follow: false,
                },
                |record| {
                    if result.is_ok() {
                        result = Output(0).write_all(&record.data);
                    }
                },
            )?;
            result?;
            serde_json::to_value(end)?
        }
        Action::ProcessList { boot } => serde_json::to_value(endpoint.guest(boot).process_list()?)?,
        Action::ProcessKill { boot, process } => {
            serde_json::to_value(endpoint.guest(boot).process_stop(ProcessStopRequest {
                process_id: process,
                signal: Signal::Term,
                grace_ms: 3000,
            })?)?
        }
        Action::FileRead {
            boot,
            path,
            max_bytes,
        } => serde_json::to_value(endpoint.guest(boot).workspace_read(
            WorkspaceReadRequest {
                target: workspace(path, None),
                offset: 0,
                max_bytes,
            },
            &mut Output(0),
        )?)?,
        Action::FileWrite {
            boot,
            path,
            request,
        } => serde_json::to_value(endpoint.guest(boot).workspace_write(
            WorkspaceWriteRequest {
                request_id: request,
                target: workspace(path, None),
                offset: 0,
                expected_prefix_sha256: None,
                mode: 0,
            },
            &mut io::stdin().lock(),
        )?)?,
        Action::VolumeExport { .. } => {
            let lease = lease.as_ref().ok_or("missing export lease")?;
            serde_json::to_value(
                endpoint
                    .guest(lease.boot.clone())
                    .workspace_export_archive(
                        workspace(String::new(), Some(lease.alias.clone())),
                        &mut Output(0),
                    )?,
            )?
        }
        Action::VolumeImport { path, request, .. } => {
            let lease = lease.as_ref().ok_or("missing import lease")?;
            serde_json::to_value(
                endpoint
                    .guest(lease.boot.clone())
                    .workspace_import_archive(
                        WorkspaceImportRequest {
                            request_id: request,
                            target: workspace(path, Some(lease.alias.clone())),
                        },
                        &mut io::stdin().lock(),
                    )?,
            )?
        }
        Action::InstallImage { .. } | Action::Build { .. } | Action::Forward { .. } => {
            return Err("host operation reached guest worker".into());
        }
    };
    Ok(result)
}

async fn forward(
    endpoint: Endpoint,
    boot: BootIdentity,
    address: Ipv4Addr,
    host_port: u16,
    guest_port: u16,
) -> Result<Value, Error> {
    if !matches!(address, Ipv4Addr::LOCALHOST | Ipv4Addr::UNSPECIFIED)
        || host_port == 0
        || guest_port == 0
    {
        return Err("invalid port mapping".into());
    }
    let listener = TcpListener::bind(SocketAddrV4::new(address, host_port)).await?;
    let permits = Arc::new(Semaphore::new(128));
    let (done, mut stopped) = oneshot::channel();
    std::thread::spawn(move || {
        let _ = io::stdin().lock().read(&mut [0]);
        let _ = done.send(());
    });
    let mut connections = JoinSet::new();
    loop {
        tokio::select! {
            _ = &mut stopped => return Ok(Value::Null),
            _ = connections.join_next(), if !connections.is_empty() => {},
            accepted = listener.accept() => {
                let (mut local, _) = accepted?;
                let Ok(permit) = permits.clone().try_acquire_owned() else { continue };
                let endpoint = endpoint.clone();
                let boot = boot.clone();
                connections.spawn(async move {
                    let _permit = permit;
                    let dom0 = endpoint.dom0();
                    let connect = async {
                        let address = dom0.guest_address(&boot).await?;
                        if guest_port == address.port() {
                            return Err(vmm_core::Error::Invalid("reserved guest port"));
                        }
                        let stream: Box<dyn ForwardStream> = match &endpoint {
                            Endpoint::Linux { .. } => Box::new(TcpStream::connect((*address.ip(), guest_port)).await?),
                            Endpoint::Carrier { socket } => Box::new(CarrierClient::new(socket).connect_guest_rpc(*address.ip(), guest_port).await?),
                        };
                        if dom0.guest_address(&boot).await? != address {
                            return Err(vmm_core::Error::Fenced);
                        }
                        Ok(stream)
                    };
                    if let Ok(Ok(mut remote)) = tokio::time::timeout(Duration::from_secs(5), connect).await {
                        let _ = copy_bidirectional(&mut local, &mut remote).await;
                    }
                });
            }
        }
    }
}

trait ForwardStream: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin + Send {}
impl<T: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin + Send> ForwardStream for T {}

fn read_plan(input: &mut impl Read) -> Result<Plan, Error> {
    let mut header = [0; 4];
    input.read_exact(&mut header)?;
    let size = u32::from_be_bytes(header) as usize;
    if !(1..=128 * 1024).contains(&size) {
        return Err("invalid worker plan size".into());
    }
    let mut plan = vec![0; size];
    input.read_exact(&mut plan)?;
    Ok(serde_json::from_slice(&plan)?)
}

fn main() -> Result<(), Error> {
    let plan = read_plan(&mut io::stdin().lock())?;
    let port = match &plan.action {
        Action::Forward { host_port, .. } => Some(*host_port),
        _ => None,
    };
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?;
    let result = match runtime.block_on(run(plan)) {
        Ok(value) => json!({"ok": value}),
        Err(error) => {
            if let Some(port) = port {
                eprintln!("Port {port}: {error}");
            }
            json!({"error": error.to_string()})
        }
    };
    frame(
        &mut io::stdout().lock(),
        None,
        &serde_json::to_vec(&result)?,
    )?;
    Ok(())
}
