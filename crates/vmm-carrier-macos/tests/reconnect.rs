use std::{collections::BTreeMap, io, sync::Arc};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpStream, UnixListener},
    sync::Mutex,
};
use vmm_carrier_macos::{
    client::CarrierClient, mock::MockCarrierHypervisor, protocol::*, server::serve,
};
use vmm_core::{
    backend::{Dom0Backend, InspectionState},
    fake::FakeDom0Backend,
    *,
};
use vmm_dom0::remote::serve_connection;

#[tokio::test]
async fn replacement_host_adopts_running_workload_and_reconnects_guest() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let path = |s| tmp.path().join(s);
    let control = UnixListener::bind(path("control"))?;
    let guest = UnixListener::bind(path("guest"))?;
    let listener = UnixListener::bind(path("carrier"))?;
    let machine = MockCarrierHypervisor::new(BTreeMap::from([
        (CONTROL_PORT, path("control")),
        (GUEST_PORT, path("guest")),
    ]));
    let machine = Arc::new(Mutex::new(machine));
    let (stop, done) = tokio::sync::oneshot::channel();
    let carrier = tokio::spawn(serve(listener, machine.clone(), async {
        let _ = done.await;
    }));
    let dom0 = tokio::spawn(async move {
        let backend = FakeDom0Backend::default();
        loop {
            let (s, _) = control.accept().await.unwrap();
            serve_connection(s, &backend).await.unwrap();
        }
    });
    let open = || {
        let client = CarrierClient::new(path("carrier"));
        let core = Core::new(
            Arc::new(Store::open(path("host.db")).unwrap()),
            Arc::new(client.dom0()),
        );
        (client, core)
    };
    let ensure = || Request::EnsureStarted {
        operation_id: "resume".into(),
    };
    let (boot, workload) = {
        let (client, core) = open();
        let boot = client.control(ensure()).await?.boot_id.unwrap();
        core.store.create_scope(
            &Scope {
                id: "local".into(),
                origin: Origin::Local,
                generation: 1,
                revision: 1,
                limits: Limits {
                    pids_max: 64,
                    disk_quota_bytes: 1 << 30,
                    vcpus: 1,
                    boot_ram_mb: 128,
                    max_ram_mb: 128,
                },
                egress_mode: EgressMode::DenyAll,
                host_socket_rules: vec![],
                state: ScopeState::Active,
            },
            None,
        )?;
        let def = SandboxDefinition {
            key: SandboxKey {
                scope_id: "local".into(),
                sandbox_id: "worker".into(),
                generation_id: "1".into(),
            },
            image_reference: "base".into(),
            manifest_digest: [1; 32],
            read_only_root: true,
            root_overlay: None,
            mounts: vec![],
            host_shares: vec![],
            entrypoint: None,
            command: Some(vec!["worker".into()]),
            workdir: None,
            user: None,
            pids_max: None,
            log_limit_bytes: 4096,
            env: Default::default(),
        };
        let image = ImageSource {
            manifest_digest: def.manifest_digest,
            staged_extent: "stage".into(),
            physical_bytes: 4096,
        };
        let reserve = vmm_carrier_macos::sparse::EMERGENCY_BYTES;
        let volume = Volume {
            scope_id: "local".into(),
            volume_id: "data".into(),
            quota_bytes: 4 << 20,
            used_bytes: 0,
            owner_uid: 1000,
            owner_gid: 1000,
            mode: 0o700,
            key_id: Some("key".into()),
        };
        machine.lock().await.set_host_free_bytes(reserve - 1);
        assert!(matches!(
            core.create_volume(&volume).await,
            Err(Error::Capacity(CapacityDimension::StorageHeadroom))
        ));
        assert!(matches!(
            core.import_image("local", "base", &image).await,
            Err(Error::Capacity(CapacityDimension::StorageHeadroom))
        ));
        machine
            .lock()
            .await
            .set_host_free_bytes(reserve + image.physical_bytes - 1);
        assert!(matches!(
            core.import_image("local", "base", &image).await,
            Err(Error::Capacity(CapacityDimension::StorageHeadroom))
        ));
        machine
            .lock()
            .await
            .set_host_free_bytes(reserve + image.physical_bytes);
        core.create_volume(&volume).await?;
        core.import_image("local", "base", &image).await?;
        core.define_sandbox(&def).await?;
        (boot, core.start(&def.key).await?)
    };
    let (client, core) = open();
    assert_eq!(
        client.control(ensure()).await?.boot_id.as_deref(),
        Some(boot.as_str())
    );
    assert_eq!(
        core.reconcile_after_restart().await?.adopted,
        vec![workload.clone()]
    );
    let observations = client.dom0().inspect_live_vms().await?;
    assert_eq!(observations.len(), 1);
    assert_eq!(observations[0].boot.as_ref(), Some(&workload.boot));
    assert_eq!(observations[0].state, InspectionState::Verified);
    let ip = workload.slot_ip;
    let guest_service = tokio::spawn(async move {
        let (mut s, _) = guest.accept().await?;
        let mut bytes = [0; 4];
        s.read_exact(&mut bytes).await?;
        assert_eq!(bytes, ip.octets());
        assert_eq!(s.read_u16().await?, 8181);
        s.write_u8(0).await?;
        let mut payload = Vec::new();
        s.read_to_end(&mut payload).await?;
        assert_eq!(payload, b"request");
        s.write_all(b"response").await?;
        io::Result::Ok(())
    });
    let bridge = client.bridge_guest_tcp(ip, 8181).await?;
    let mut stream = TcpStream::connect(bridge.local_addr).await?;
    stream.write_all(b"request").await?;
    stream.shutdown().await?;
    let mut data = Vec::new();
    tokio::time::timeout(
        std::time::Duration::from_secs(5),
        stream.read_to_end(&mut data),
    )
    .await
    .map_err(io::Error::from)??;
    assert_eq!(data, b"response");
    guest_service.await.unwrap()?;
    drop(bridge);
    stop.send(()).unwrap();
    carrier.await.unwrap()?;
    dom0.abort();
    Ok(())
}

#[tokio::test]
async fn forwards_rebind_immediately_and_take_over_fenced_owner() -> Result<()> {
    use std::sync::atomic::{AtomicBool, Ordering};
    use vmm_dom0::port_forward::PortForward;
    let tmp = tempfile::tempdir_in("/tmp")?;
    let path = |s| tmp.path().join(s);
    let control = UnixListener::bind(path("control"))?;
    let listener = UnixListener::bind(path("carrier"))?;
    let client = CarrierClient::new(path("carrier"));
    let machine = Arc::new(Mutex::new(MockCarrierHypervisor::new(BTreeMap::from([(
        CONTROL_PORT,
        path("control"),
    )]))));
    let (stop, done) = tokio::sync::oneshot::channel();
    let carrier = tokio::spawn(serve(listener, machine.clone(), async {
        let _ = done.await;
    }));
    let old_live = Arc::new(AtomicBool::new(true));
    let dom0 = tokio::spawn({
        let old_live = old_live.clone();
        async move {
            loop {
                let (mut stream, _) = control.accept().await.unwrap();
                let n = stream.read_u32().await.unwrap();
                let mut bytes = vec![0; n as usize];
                stream.read_exact(&mut bytes).await.unwrap();
                let request = serde_json::from_slice::<serde_json::Value>(&bytes).unwrap();
                let id = request[1]["GuestAddress"]["instance_id"].as_str().unwrap();
                let response = if id == "old" && !old_live.load(Ordering::Acquire) {
                    br#"{"Err":"Fenced"}"#.as_slice()
                } else {
                    br#"{"Ok":"10.77.0.2:8181"}"#.as_slice()
                };
                stream.write_u32(response.len() as u32).await.unwrap();
                stream.write_all(response).await.unwrap();
            }
        }
    });
    let boot = |id: &str| BootIdentity {
        sandbox: SandboxKey {
            scope_id: "project".into(),
            sandbox_id: "web".into(),
            generation_id: id.into(),
        },
        instance_id: id.into(),
        boot_token_hash: [0; 32],
    };
    let old = boot("old");
    let new = boot("new");
    client
        .control(Request::EnsureStarted {
            operation_id: "boot".into(),
        })
        .await?;
    let allocated = client
        .set_port_forwards(
            old.clone(),
            vec![PortForward {
                listen: "127.0.0.1:0".parse().unwrap(),
                guest_port: 8080,
            }],
        )
        .await?;
    assert!(
        client
            .set_port_forwards(new.clone(), allocated.clone())
            .await
            .is_err()
    );
    assert!(
        client
            .set_port_forwards(old.clone(), vec![])
            .await?
            .is_empty()
    );
    client
        .set_port_forwards(old.clone(), allocated.clone())
        .await?;
    old_live.store(false, Ordering::Release);
    let takeover = client
        .set_port_forwards(new.clone(), allocated.clone())
        .await?;
    assert_eq!(takeover[0].listen, allocated[0].listen);
    assert!(client.set_port_forwards(old, vec![]).await?.is_empty());
    assert!(client.set_port_forwards(new, vec![]).await?.is_empty());
    let reused = tokio::net::TcpListener::bind(allocated[0].listen).await?;
    drop(reused);
    let _ = stop.send(());
    carrier.await.unwrap()?;
    dom0.abort();
    Ok(())
}
