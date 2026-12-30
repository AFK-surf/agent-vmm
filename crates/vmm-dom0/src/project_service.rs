use crate::{backend::LocalDom0Backend, proxy::Target};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    net::{Ipv4Addr, SocketAddrV4},
};
use vmm_core::{Error, Result};

const KEY: &str = "project-services";
const REVISION: i64 = i64::MIN;

#[derive(Clone, Deserialize, Serialize)]
pub(crate) struct Service {
    pub project_scope: String,
    pub scope_generation: u64,
    pub service_name: String,
    pub sandbox_id: String,
    pub guest_port: u16,
}

#[derive(Clone, Deserialize, Serialize)]
pub(crate) struct Route {
    pub service: Service,
    pub vip: Ipv4Addr,
}

pub(crate) type RouteKey = (SocketAddrV4, Ipv4Addr);

impl LocalDom0Backend {
    pub(crate) fn project_services(&self) -> Result<Vec<Route>> {
        Ok(self.catalog().get(KEY)?.unwrap_or_default())
    }

    pub(crate) async fn set_project_service(&self, mut service: Service) -> Result<Ipv4Addr> {
        let _effects = self.effects.lock().await;
        service.service_name.make_ascii_lowercase();
        let name = service.service_name.as_bytes();
        if name.is_empty()
            || name.len() > 63
            || !name[0].is_ascii_alphanumeric()
            || !name[name.len() - 1].is_ascii_alphanumeric()
            || !name.iter().all(|c| c.is_ascii_alphanumeric() || *c == b'-')
            || service.project_scope.is_empty()
            || service.sandbox_id.is_empty()
            || service.guest_port == 0
            || service.guest_port == self.cfg.rpc_port
        {
            return Err(Error::Invalid("project service"));
        }
        let mut configured = self.project_services()?;
        let vip = if let Some(old) = configured.iter_mut().find(|r| {
            r.service.project_scope == service.project_scope
                && r.service.service_name == service.service_name
        }) {
            if old.service.scope_generation > service.scope_generation {
                return Err(Error::Fenced);
            }
            old.service = service;
            old.vip
        } else {
            let table = self.routes.lock().await;
            let vip = (1..=254)
                .map(|n| Ipv4Addr::new(100, 127, 254, n))
                .find(|vip| {
                    !configured.iter().any(|r| r.vip == *vip)
                        && !table.local.values().any(|r| r.binding.vip == *vip)
                        && !table.external.values().any(|r| r.vip == *vip)
                })
                .ok_or(Error::Conflict("project VIP range exhausted"))?;
            configured.push(Route { service, vip });
            vip
        };
        self.catalog().put(KEY, &configured)?;
        self.refresh_project_services().await?;
        Ok(vip)
    }

    pub(crate) async fn remove_project_service(
        &self,
        scope: &str,
        generation: u64,
        name: &str,
    ) -> Result<()> {
        let _effects = self.effects.lock().await;
        let mut configured = self.project_services()?;
        if configured.iter().any(|r| {
            r.service.project_scope == scope
                && r.service.service_name.eq_ignore_ascii_case(name)
                && r.service.scope_generation != generation
        }) {
            return Err(Error::Fenced);
        }
        configured.retain(|r| {
            r.service.project_scope != scope || !r.service.service_name.eq_ignore_ascii_case(name)
        });
        self.catalog().put(KEY, &configured)?;
        self.refresh_project_services().await
    }

    pub(crate) async fn refresh_project_services(&self) -> Result<()> {
        let configured = self.project_services()?;
        let mut table = self.routes.lock().await;
        if configured.is_empty() && table.project.is_empty() {
            return Ok(());
        }
        let inventory = self.inventory()?;
        let mut live = Vec::new();
        for b in self
            .catalog()
            .boots()?
            .into_iter()
            .filter(|b| !b.helper && !b.retired && !b.retiring && b.vm.is_some())
        {
            if self
                .present(&b, &inventory)?
                .is_some_and(|vm| vm.state == vmm_l4hctl::VmState::Running)
            {
                live.push((self.slot(&b)?, b));
            }
        }
        let mut wanted = BTreeMap::new();
        for Route { service, vip } in configured {
            let matches_scope = |b: &crate::catalog::SavedBoot| {
                b.scope.id == service.project_scope
                    && b.scope.generation == service.scope_generation
            };
            let Some((dst, _)) = live.iter().find(|(_, b)| {
                matches_scope(b) && b.identity.sandbox.sandbox_id == service.sandbox_id
            }) else {
                continue;
            };
            for (src, _) in live.iter().filter(|(_, b)| matches_scope(b)) {
                wanted.insert((SocketAddrV4::new(vip, service.guest_port), *src), *dst);
            }
        }
        for (key @ (vip, src), dst) in table.project.clone() {
            if wanted.get(&key) != Some(&dst) {
                self.proxies.revoke(vip, src, REVISION).await?;
                table.project.remove(&key);
            }
        }
        for (key @ (vip, src), dst) in wanted {
            if let std::collections::btree_map::Entry::Vacant(entry) = table.project.entry(key) {
                self.proxies
                    .bind(
                        vip,
                        src,
                        Target::Tcp(SocketAddrV4::new(dst, vip.port())),
                        REVISION,
                    )
                    .await?;
                entry.insert(dst);
            }
        }
        self.replace_firewall(&mut table)
    }
}
