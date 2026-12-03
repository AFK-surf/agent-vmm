//! The host-maintain request and its input checks.

use super::paths::{shared_host_app, validate_maintenance_path};
use crate::error::{Result, err};
use crate::{HOST_APP_NAME, Paths, valid_id};
use serde::{Deserialize, Serialize};
use std::path::Path;

const REQUEST_KEYS: [&str; 12] = [
    "version",
    "continue",
    "force",
    "requestId",
    "action",
    "dataPolicy",
    "targetApp",
    "sourceApp",
    "targetReleaseId",
    "supersedesRequestId",
    "confirmSharedHost",
    "confirmDataDeletion",
];

fn is_false(value: &bool) -> bool {
    !*value
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct MaintenanceRequest {
    pub version: u32,
    #[serde(rename = "continue", skip_serializing_if = "is_false")]
    pub resume: bool,
    #[serde(skip_serializing_if = "is_false")]
    pub force: bool,
    pub request_id: String,
    pub action: String,
    pub data_policy: String,
    pub target_app: String,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub source_app: String,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub target_release_id: String,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub supersedes_request_id: String,
    pub confirm_shared_host: bool,
    #[serde(skip_serializing_if = "is_false")]
    pub confirm_data_deletion: bool,
}

impl MaintenanceRequest {
    /// Decodes the request of `host-maintain`. A key outside the contract is refused.
    pub fn decode(input: &[u8]) -> Result<Self> {
        let invalid = || err("invalid maintenance request");
        let raw: serde_json::Map<String, serde_json::Value> =
            serde_json::from_slice(input).map_err(|_| invalid())?;
        if raw.keys().any(|key| !REQUEST_KEYS.contains(&key.as_str())) {
            return Err(invalid());
        }
        let request: Self = serde_json::from_value(raw.into()).map_err(|_| invalid())?;
        request.validate_force()?;
        Ok(request)
    }

    fn validate_force(&self) -> Result<()> {
        if self.force && !(self.action == "reinstall" && self.reset() && self.confirm_data_deletion)
        {
            return Err(err(
                "force requires a reinstall with confirmed data deletion",
            ));
        }
        Ok(())
    }

    pub fn uninstall(&self) -> bool {
        self.action == "uninstall"
    }

    pub fn reset(&self) -> bool {
        self.data_policy == "reset"
    }
}

pub(super) fn validate(paths: &Paths, request: &MaintenanceRequest) -> Result<()> {
    request.validate_force()?;
    if request.version != 1 || !valid_id(&request.request_id) || !request.confirm_shared_host {
        return Err(err(
            "maintenance requires version 1, a stable requestId and explicit shared Host confirmation",
        ));
    }
    if !matches!(
        request.action.as_str(),
        "update" | "reinstall" | "uninstall"
    ) {
        return Err(err("unsupported maintenance action"));
    }
    if !matches!(request.data_policy.as_str(), "preserve" | "reset") {
        return Err(err("maintenance dataPolicy must be preserve or reset"));
    }
    if request.action == "update" && request.reset() {
        return Err(err("update must preserve data"));
    }
    if request.reset() != request.confirm_data_deletion {
        return Err(err(if request.reset() {
            "reset requires explicit deletion of all shared Host data"
        } else {
            "data deletion confirmation conflicts with preserve"
        }));
    }
    let supersedes = &request.supersedes_request_id;
    if !supersedes.is_empty() && (!valid_id(supersedes) || *supersedes == request.request_id) {
        return Err(err(
            "maintenance replacement requires an exact prior request",
        ));
    }
    let standard = shared_host_app(&paths.home);
    if Path::new(&request.target_app) != standard || paths.app != standard {
        return Err(err(
            "maintenance target must be this service user's standard shared Host app",
        ));
    }
    for target in [
        &paths.app,
        &paths.application_data,
        &paths.logs,
        &paths.agent_plist,
    ] {
        validate_maintenance_path(&paths.home, target)?;
    }
    if request.uninstall() {
        if !request.source_app.is_empty() || !request.target_release_id.is_empty() {
            return Err(err("uninstall does not accept an installation artifact"));
        }
        return Ok(());
    }
    if request.target_release_id.is_empty() {
        return Err(err("maintenance requires the selected release"));
    }
    let source = Path::new(&request.source_app);
    if !source.is_absolute()
        || source.file_name().is_none_or(|name| name != HOST_APP_NAME)
        || request.source_app == request.target_app
    {
        return Err(err(
            "maintenance requires a separate verified source Host app",
        ));
    }
    if [&paths.app, &paths.application_data, &paths.logs]
        .iter()
        .any(|removed| source.starts_with(removed))
    {
        return Err(err(
            "maintenance source must be outside the target and reset data",
        ));
    }
    Ok(())
}
