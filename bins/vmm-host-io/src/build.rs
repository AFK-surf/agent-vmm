use super::{Endpoint, Error, Output, workspace};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    fs::File,
    io::{Read, Seek, Write},
    path::{Component, Path, PathBuf},
};
use vmm_core::{EgressMode, Limits, Origin, Scope, ScopeState, backend::Dom0Backend};
use vmm_dom0::remote::{RemoteBuild, RemoteImageStage};
use vmm_guest_proto::{
    client::{Client, ExecEvent},
    rpc::{CommandSpec, ExecRequest, WorkspaceImportRequest, WorkspaceReadRequest},
};

const BUILD_BYTES: u64 = 4 << 30;

pub(super) async fn build(
    endpoint: Endpoint,
    context: PathBuf,
    dockerfile: String,
    request: String,
    internet: bool,
) -> Result<Value, Error> {
    if dockerfile.is_empty()
        || dockerfile.contains(['\0', '\\'])
        || !Path::new(&dockerfile)
            .components()
            .all(|c| matches!(c, Component::Normal(_)))
    {
        return Err("expected a Dockerfile path relative to the build context".into());
    }
    let context = File::open(context)?;
    if !context.metadata()?.is_file() {
        return Err("expected a regular build context archive".into());
    }
    let egress = if internet {
        EgressMode::PublicInternet
    } else {
        EgressMode::DenyAll
    };
    let scope = Scope {
        id: format!("build:{request}"),
        origin: Origin::Local,
        generation: 1,
        revision: 1,
        limits: Limits {
            pids_max: 1024,
            disk_quota_bytes: BUILD_BYTES,
            vcpus: 2,
            boot_ram_mb: 768,
            max_ram_mb: 4096,
        },
        egress_mode: egress.clone(),
        host_socket_rules: Vec::new(),
        state: ScopeState::Active,
    };
    let lease = RemoteBuild::acquire(&endpoint, &scope, egress, BUILD_BYTES).await?;
    let client = endpoint.guest(lease.boot.clone());
    let archive =
        tokio::task::spawn_blocking(move || build_archive(client, context, &dockerfile, &request))
            .await?;
    let settled = lease.close().await;
    let (archive, manifest) = archive?;
    settled?;
    let stage =
        RemoteImageStage::upload_file(&endpoint, tokio::fs::File::from_std(archive), manifest)
            .await?;
    let image = endpoint
        .dom0()
        .install_image_artifact(&stage.source)
        .await?;
    Ok(json!({"manifest": hex::encode(manifest), "image": image}))
}

fn build_archive(
    client: Client,
    mut context: File,
    dockerfile: &str,
    request: &str,
) -> Result<(File, [u8; 32]), Error> {
    client.workspace_import_archive(
        WorkspaceImportRequest {
            request_id: request.into(),
            target: workspace("context".into(), Some("workspace".into())),
        },
        &mut context,
    )?;
    let preparation = build_command(
        [
            "/bin/sh",
            "-c",
            "umask 077; mkdir -p home runtime tmp state",
        ]
        .map(String::from)
        .to_vec(),
    );
    let status = client.exec(preparation, &[])?.result.exit;
    if status.code != 0 {
        return Err("could not prepare the isolated build workspace".into());
    }
    let mut args = [
        "/usr/bin/buildctl-daemonless.sh",
        "build",
        "--progress=plain",
        "--frontend",
        "dockerfile.v0",
        "--local",
        "context=/workspace/context",
        "--local",
        "dockerfile=/workspace/context",
        "--opt",
        "platform=linux/arm64",
        "--opt",
    ]
    .map(String::from)
    .to_vec();
    args.push(format!("filename={dockerfile}"));
    args.extend([
        "--output".into(),
        "type=oci,dest=/workspace/image.tar,name=local/vmm:latest".into(),
    ]);
    let mut session = client.exec_stream(build_command(args))?;
    loop {
        match session.next_event()? {
            ExecEvent::Stdout(data) | ExecEvent::Stderr(data) => Output(1).write_all(&data)?,
            ExecEvent::Exit(result) if result.exit.code == 0 => break,
            ExecEvent::Exit(result) => {
                return Err(format!("BuildKit exited with code {}", result.exit.code).into());
            }
        }
    }
    let mut archive = tempfile::tempfile()?;
    let read = client.workspace_read(
        WorkspaceReadRequest {
            target: workspace("image.tar".into(), Some("workspace".into())),
            offset: 0,
            max_bytes: BUILD_BYTES,
        },
        &mut archive,
    )?;
    if read.end_offset != read.file_size || read.file_size == 0 {
        return Err("incomplete OCI build archive".into());
    }
    archive.rewind()?;
    let manifest = manifest_digest(&mut archive)?;
    archive.rewind()?;
    Ok((archive, manifest))
}

fn build_command(argv: Vec<String>) -> ExecRequest {
    ExecRequest {
        command: CommandSpec {
            argv,
            env: [
                "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "HOME=/workspace/home",
                "USER=user",
                "XDG_RUNTIME_DIR=/workspace/runtime",
                "TMPDIR=/workspace/tmp",
                "BUILDKIT_HOST=unix:///workspace/runtime/buildkit/buildkitd.sock",
                "BUILDCTL_CONNECT_RETRIES_MAX=50",
                "ROOTLESSKIT=/usr/bin/rootlesskit --net=host",
                "BUILDKITD_FLAGS=--root=/workspace/state --oci-worker-snapshotter=overlayfs --oci-worker-binary=/usr/bin/buildkit-runc --oci-worker-no-process-sandbox",
            ].map(String::from).to_vec(),
            workdir: Some("/workspace".into()),
            user: Some("1000:1000".into()),
        },
        stdin: false,
        tty: None,
        timeout_ms: 0,
        max_output_bytes: 0,
    }
}

#[derive(Deserialize)]
struct Index {
    manifests: Vec<Descriptor>,
}

#[derive(Deserialize)]
struct Descriptor {
    #[serde(rename = "mediaType")]
    media_type: String,
    digest: String,
}

fn manifest_digest(archive: &mut File) -> Result<[u8; 32], Error> {
    let mut manifest = None;
    for entry in tar::Archive::new(archive).entries()? {
        let entry = entry?;
        if entry.path()?.as_ref() != Path::new("index.json") {
            continue;
        }
        if manifest.is_some()
            || !entry.header().entry_type().is_file()
            || entry.size() > 1024 * 1024
        {
            return Err("invalid OCI build index".into());
        }
        let index: Index = serde_json::from_reader(entry.take(1024 * 1024))?;
        let mut selected = index
            .manifests
            .into_iter()
            .filter(|item| item.media_type == "application/vnd.oci.image.manifest.v1+json");
        let descriptor = selected.next().ok_or("missing OCI build manifest")?;
        if selected.next().is_some() {
            return Err("ambiguous OCI build manifest".into());
        }
        let digest = descriptor
            .digest
            .strip_prefix("sha256:")
            .ok_or("invalid OCI build digest")?;
        let mut bytes = [0; 32];
        hex::decode_to_slice(digest, &mut bytes)?;
        manifest = Some(bytes);
    }
    manifest.ok_or("missing OCI build index".into())
}
