use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    io,
    net::SocketAddrV4,
};
use tokio::{
    net::{TcpListener, TcpStream},
    sync::watch,
    task::{JoinHandle, JoinSet},
};
use vmm_core::BootIdentity;

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
pub struct PortForward {
    pub listen: SocketAddrV4,
    pub guest_port: u16,
}

struct Listener {
    port: watch::Sender<u16>,
    task: JoinHandle<()>,
}

impl Drop for Listener {
    fn drop(&mut self) {
        self.task.abort();
    }
}

#[derive(Default)]
pub struct PortForwards(BTreeMap<SocketAddrV4, (BootIdentity, Listener)>);

impl PortForwards {
    pub fn remove(&mut self, boot: &BootIdentity) {
        self.0.retain(|_, (owner, _)| owner != boot);
    }

    pub fn owners(&self) -> Vec<BootIdentity> {
        self.0
            .values()
            .map(|(boot, _)| boot)
            .fold(Vec::new(), |mut owners, boot| {
                if !owners.contains(boot) {
                    owners.push(boot.clone());
                }
                owners
            })
    }

    pub fn clear(&mut self) {
        self.0.clear();
    }

    pub async fn replace<D, F>(
        &mut self,
        boot: &BootIdentity,
        forwards: Vec<PortForward>,
        dial: D,
    ) -> io::Result<Vec<PortForward>>
    where
        D: Fn(TcpStream, u16) -> F + Clone + Send + 'static,
        F: Future<Output = io::Result<()>> + Send + 'static,
    {
        let mut seen = BTreeSet::new();
        let mut staged = Vec::new();
        let mut result = Vec::with_capacity(forwards.len());
        for PortForward { listen, guest_port } in forwards {
            if guest_port == 0 || (listen.port() != 0 && !seen.insert(listen)) {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "invalid or duplicate port forward",
                ));
            }
            if let Some((owner, _)) = self.0.get(&listen) {
                if owner != boot {
                    return Err(io::Error::new(
                        io::ErrorKind::AddrInUse,
                        "port belongs to another boot",
                    ));
                }
                result.push(PortForward { listen, guest_port });
                continue;
            }
            let listener = TcpListener::bind(listen).await?;
            let std::net::SocketAddr::V4(listen) = listener.local_addr()? else {
                return Err(io::Error::other("expected IPv4 listener"));
            };
            seen.insert(listen);
            staged.push((listen, listener, guest_port));
            result.push(PortForward { listen, guest_port });
        }
        self.0
            .retain(|addr, (owner, _)| owner != boot || seen.contains(addr));
        for entry in &result {
            if let Some((_, listener)) = self.0.get(&entry.listen) {
                listener.port.send_if_modified(|port| {
                    let changed = *port != entry.guest_port;
                    *port = entry.guest_port;
                    changed
                });
            }
        }
        for (address, listener, guest_port) in staged {
            let (port, mut target) = watch::channel(guest_port);
            let dial = dial.clone();
            let task = tokio::spawn(async move {
                let mut connections = JoinSet::new();
                loop {
                    tokio::select! {
                        biased;
                        change = target.changed() => {
                            connections.shutdown().await;
                            if change.is_err() { break; }
                        }
                        Some(_) = connections.join_next(), if !connections.is_empty() => {}
                        accepted = listener.accept(), if connections.len() < 128 => {
                            let Ok((socket, _)) = accepted else { break };
                            connections.spawn(dial(socket, *target.borrow()));
                        }
                    }
                }
            });
            self.0
                .insert(address, (boot.clone(), Listener { port, task }));
        }
        Ok(result)
    }
}

impl crate::backend::LocalDom0Backend {
    pub async fn set_port_forwards(
        self: &std::sync::Arc<Self>,
        boot: &BootIdentity,
        forwards: Vec<PortForward>,
    ) -> vmm_core::Result<Vec<PortForward>> {
        let _effects = self.effects.lock().await;
        self.guest_address(boot)?;
        if forwards.iter().any(|f| f.guest_port == self.cfg.rpc_port) {
            return Err(vmm_core::Error::Invalid("guest RPC port"));
        }
        let backend = std::sync::Arc::downgrade(self);
        let identity = boot.clone();
        Ok(self
            .port_forwards
            .lock()
            .await
            .replace(boot, forwards, move |mut client, port| {
                let backend = backend.clone();
                let boot = identity.clone();
                async move {
                    let backend = backend.upgrade().ok_or(io::ErrorKind::NotConnected)?;
                    let mut guest = backend
                        .forward_tcp(&boot, port)
                        .await
                        .map_err(io::Error::other)?;
                    drop(backend);
                    tokio::io::copy_bidirectional(&mut client, &mut guest).await?;
                    Ok(())
                }
            })
            .await?)
    }
}
