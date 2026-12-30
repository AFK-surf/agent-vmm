//! Disposable rootless build VM, with separate encrypted work and root disks.
use crate::{backend::LocalDom0Backend, helper_vm::HelperSpec, keys::random, runtime::Dom0Runtime};
use std::sync::Arc;
use vmm_core::*;

pub(crate) const CACHE_DISK: &str = "system/buildkit-cache";
const CACHE_OWNER: &str = "buildkit-cache-owner";

#[derive(Default)]
pub(crate) struct Recovery {
    pub helpers: Vec<BootIdentity>,
    pub objects: Vec<String>,
    pub stages: Vec<String>,
}

struct Pending {
    backend: Arc<LocalDom0Backend>,
    object: String,
    _cache: Option<tokio::sync::OwnedMutexGuard<()>>,
}
impl Pending {
    async fn cleanup(&self) -> Result<()> {
        let b = &self.backend;
        let _lock = b.effects.lock().await;
        self.cleanup_locked().await
    }
    async fn cleanup_locked(&self) -> Result<()> {
        let b = &self.backend;
        for boot in b
            .catalog()
            .boots()?
            .into_iter()
            .filter(|r| !r.retired && r.helper && r.disks.contains(&self.object))
        {
            if !boot.disks.iter().any(|d| d == CACHE_DISK)
                || b.stop(&boot.identity, false).await.is_err()
            {
                b.stop(&boot.identity, true).await?;
            }
        }
        b.pool.discard(&format!("{}/root", self.object))?;
        b.pool.discard(&self.object)?;
        Ok(())
    }
}
pub struct BuildVm {
    pub guest: Dom0Runtime,
    pub boot: BootIdentity,
    cleanup: Option<Pending>,
}
impl BuildVm {
    pub async fn close(mut self) -> Result<()> {
        self.cleanup.as_ref().expect("live build").cleanup().await?;
        self.cleanup.take();
        Ok(())
    }
}
struct Cancel(Option<Pending>);
impl Drop for Cancel {
    fn drop(&mut self) {
        if let Some(p) = self.0.take() {
            spawn_cleanup(p)
        }
    }
}
fn spawn_cleanup(p: Pending) {
    if let Ok(rt) = tokio::runtime::Handle::try_current() {
        rt.spawn(async move {
            let _ = p.cleanup().await;
        });
    }
}
impl Drop for BuildVm {
    fn drop(&mut self) {
        if let Some(p) = self.cleanup.take() {
            spawn_cleanup(p)
        }
    }
}
impl LocalDom0Backend {
    /// Launch the builder selected by dom0 under the requesting scope's limits.
    pub async fn begin_build(
        self: &Arc<Self>,
        scope: &Scope,
        network: EgressMode,
        quota_bytes: u64,
    ) -> Result<BuildVm> {
        let id = hex::encode(random::<16>()?.as_ref());
        self.begin_owned_build(scope, network, quota_bytes, &id)
            .await
    }

    pub async fn settle_build(self: &Arc<Self>, id: &str) -> Result<()> {
        let object = build_object(id)?;
        let _lock = self.effects.lock().await;
        self.catalog().put(&format!("build-lease/{id}"), &true)?;
        Pending {
            backend: self.clone(),
            object,
            _cache: None,
        }
        .cleanup_locked()
        .await
    }

    pub async fn begin_owned_build(
        self: &Arc<Self>,
        scope: &Scope,
        network: EgressMode,
        quota_bytes: u64,
        id: &str,
    ) -> Result<BuildVm> {
        let builder = self
            .cfg
            .builder_image
            .ok_or(Error::Missing("trusted builder image"))?;
        if scope.state != ScopeState::Active {
            return Err(Error::Draining);
        }
        if quota_bytes == 0 || quota_bytes > scope.limits.disk_quota_bytes {
            return Err(Error::Invalid("build quota"));
        }
        let object = build_object(id)?;
        let cache = self.acquire_build_cache(scope).await?;
        let (cache_bytes, cache_lock) = match cache {
            Some((bytes, lock)) => (Some(bytes), Some(lock)),
            None => (None, None),
        };
        let _lock = self.effects.lock().await;
        let key = format!("build-lease/{id}");
        if self.catalog().get::<bool>(&key)?.is_some() {
            return Err(Error::Fenced);
        }
        self.catalog().put(&key, &false)?;
        let mut cancel = Cancel(Some(Pending {
            backend: self.clone(),
            object: object.clone(),
            _cache: cache_lock,
        }));
        let mut isolated = scope.clone();
        isolated.host_socket_rules.clear();
        if network == EgressMode::DenyAll {
            isolated.egress_mode = network;
        }
        const MAX_BUILD_DISK_BYTES: u64 = 4 << 30;
        let disk_bytes = quota_bytes.min(MAX_BUILD_DISK_BYTES);
        let volume = Volume {
            scope_id: scope.id.clone(),
            volume_id: "workspace".into(),
            quota_bytes: disk_bytes,
            used_bytes: 0,
            owner_uid: 1000,
            owner_gid: 1000,
            mode: 0o700,
            key_id: None,
        };
        self.ensure_disk(&object, disk_bytes)?;
        self.ensure_disk(&format!("{object}/root"), disk_bytes)?;
        let cache = cache_bytes.map(|bytes| Volume {
            volume_id: "buildkit-cache".into(),
            quota_bytes: bytes,
            ..volume.clone()
        });
        let use_cache = cache.is_some();
        let (boot, guest) = self
            .launch_helper(
                HelperSpec {
                    scope: &isolated,
                    digest: builder,
                    access: AccessMode::ReadWrite,
                    build: true,
                    cache,
                },
                &volume,
                &object,
            )
            .await?;
        if use_cache {
            let output = guest
                .call(|client| {
                    use vmm_guest_proto::rpc::{CommandSpec, ExecRequest};
                    client.exec(
                        ExecRequest {
                            command: CommandSpec {
                                argv: vec![
                                    "/bin/ln".into(),
                                    "-s".into(),
                                    "/var/lib/buildkit".into(),
                                    "/workspace/state".into(),
                                ],
                                env: vec![],
                                workdir: Some("/workspace".into()),
                                user: Some("1000:1000".into()),
                            },
                            stdin: false,
                            tty: None,
                            timeout_ms: 5_000,
                            max_output_bytes: 4096,
                        },
                        &[],
                    )
                })
                .await?;
            if output.result.exit.code != 0 {
                return Err(Error::Conflict("buildkit cache path setup failed"));
            }
        }
        Ok(BuildVm {
            guest,
            boot,
            cleanup: cancel.0.take(),
        })
    }
    pub(crate) async fn acquire_build_cache(
        &self,
        scope: &Scope,
    ) -> Result<Option<(u64, tokio::sync::OwnedMutexGuard<()>)>> {
        let Some(bytes) = self.cfg.buildkit_cache_bytes.filter(|bytes| *bytes > 0) else {
            return Ok(None);
        };
        let read_owner = || self.catalog().get::<(String, u64)>(CACHE_OWNER);
        let eligible = |owner: &Option<(String, u64)>| {
            owner
                .as_ref()
                .is_none_or(|(id, generation)| id == &scope.id && *generation <= scope.generation)
        };
        if !eligible(&read_owner()?) {
            return Ok(None);
        }
        let lock = self.mounts.acquire(CACHE_DISK.into()).await?;
        let _effects = self.effects.lock().await;
        let owner = read_owner()?;
        if !eligible(&owner) {
            return Ok(None);
        }
        let current = (scope.id.clone(), scope.generation);
        if owner.as_ref() != Some(&current) {
            self.discard_build_cache_disk()?;
            self.catalog().put(CACHE_OWNER, &current)?;
        }
        self.ensure_disk(CACHE_DISK, bytes)?;
        Ok(Some((bytes, lock)))
    }

    pub(crate) async fn clear_buildkit_cache(&self) -> Result<()> {
        let _cache = self.mounts.acquire(CACHE_DISK.into()).await?;
        let _effects = self.effects.lock().await;
        self.discard_build_cache_disk()?;
        self.catalog().delete(CACHE_OWNER)
    }

    fn discard_build_cache_disk(&self) -> Result<()> {
        if !self.pool.has_object(CACHE_DISK)? {
            return Ok(());
        }
        if self
            .catalog()
            .boots()?
            .iter()
            .any(|boot| !boot.retired && boot.disks.iter().any(|disk| disk == CACHE_DISK))
        {
            return Err(Error::Conflict("buildkit cache still attached"));
        }
        self.pool.discard(CACHE_DISK)?;
        Ok(())
    }

    /// Reclaim transient ownership left by the previous daemon, before
    /// admitting work. A failed cleanup retains its snapshot for a retry.
    pub async fn recover_transients(&self) -> Result<()> {
        let _lock = self.effects.lock().await;
        let mut pending = self.recovery.lock().await;
        for boot in &pending.helpers {
            self.stop(boot, true).await?;
        }
        for object in &pending.objects {
            self.pool.discard(object)?;
        }
        for token in &pending.stages {
            self.discard_staged_image(token)?;
        }
        *pending = Default::default();
        Ok(())
    }
}

fn build_object(id: &str) -> Result<String> {
    if id.len() != 32
        || !id
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(Error::Invalid("build lease ID"));
    }
    Ok(format!("build/{id}"))
}
