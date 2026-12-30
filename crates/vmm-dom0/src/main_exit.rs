use crate::{backend::LocalDom0Backend, remote::guest_stream};
use std::{collections::HashSet, io, sync::Arc, time::Duration};
use tokio::task::JoinSet;
use vmm_core::{BootIdentity, Error, Result};
use vmm_guest_proto::{
    frame::ServerFrame,
    rpc::{Call, MAX_WAIT_MS, MainState, Reply, WaitMainExitRequest},
};

pub(crate) async fn watch(backend: Arc<LocalDom0Backend>) -> io::Result<()> {
    let mut interval = tokio::time::interval(Duration::from_secs(1));
    let mut active = HashSet::new();
    let mut workers = JoinSet::new();
    loop {
        tokio::select! {
            _ = interval.tick() => {
                let boots = backend.catalog().boots().map_err(io::Error::other)?;
                for boot in boots.into_iter().filter(|b| b.auto_stop && !b.retired && b.vm.is_some()) {
                    if active.insert(boot.identity.instance_id.clone()) {
                        let backend = backend.clone();
                        workers.spawn(async move {
                            let result = backend.observe_main_exit(&boot.identity).await;
                            (boot.identity.instance_id, result)
                        });
                    }
                }
            }
            Some(finished) = workers.join_next() => {
                let (instance, result) = finished?;
                active.remove(&instance);
                if let Err(error) = result {
                    eprintln!("main exit observer for {instance}: {error}");
                }
            }
        }
    }
}

impl LocalDom0Backend {
    async fn observe_main_exit(&self, boot: &BootIdentity) -> Result<()> {
        let code = if let Some(code) = self.exit_code(boot)? {
            code
        } else {
            // A timeout or disconnect returns to the scan, which resolves the
            // saved boot again before making a new authenticated call.
            let wait = async {
                let mut guest = guest_stream::open(
                    self,
                    boot,
                    Call::WaitMainExit(WaitMainExitRequest {
                        timeout_ms: MAX_WAIT_MS,
                    }),
                )
                .await?;
                loop {
                    match guest_stream::receive(&mut guest).await? {
                        ServerFrame::Keepalive => {}
                        ServerFrame::Done(Ok(Reply::Main(MainState::Exited { exit, .. }))) => {
                            return Ok(Some(exit.code));
                        }
                        ServerFrame::Done(Ok(Reply::Main(MainState::FailedToStart { .. }))) => {
                            return Ok(Some(125));
                        }
                        ServerFrame::Done(Ok(Reply::Main(_))) => return Ok(None),
                        ServerFrame::Done(Err(e))
                            if e.code == vmm_guest_proto::rpc::ErrorCode::DeadlineExceeded =>
                        {
                            return Ok(None);
                        }
                        _ => return Err(Error::Interrupted),
                    }
                }
            };
            match tokio::time::timeout(Duration::from_secs(310), wait).await {
                Ok(Ok(Some(code))) => code,
                Ok(Ok(None)) | Err(_) => return Ok(()),
                Ok(Err(e)) => {
                    let _lock = self.effects.lock().await;
                    let saved = self.catalog().boot(boot)?;
                    if !saved.retired
                        && self
                            .present(&saved, &self.inventory()?)?
                            .is_none_or(|vm| vm.state != vmm_l4hctl::VmState::Running)
                    {
                        return self.stop(boot, true).await;
                    }
                    return Err(e);
                }
            }
        };
        let _lock = self.effects.lock().await;
        let mut saved = self.catalog().boot(boot)?;
        if !saved.retired {
            saved.exit_code = Some(code);
            self.catalog().save(&saved)?;
            if self.stop(boot, false).await.is_err() {
                self.stop(boot, true).await?;
            }
        }
        Ok(())
    }
}
