use super::super::actions::Production;
use super::super::maintenance_journal::status;
use super::super::service::remove_software;
use super::*;
use crate::HOST_APP_NAME;
use crate::journal::LifecycleOperation;
use crate::operation;
use crate::testing::{Fake, installed, service_manager};
use std::cell::{Cell, RefCell};
use std::collections::VecDeque;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::{Path, PathBuf};

struct Recorded {
    log: RefCell<Vec<&'static str>>,
    restore: RefCell<VecDeque<Error>>,
    data: DataSchema,
    /// The result of each journal commit, in order. A commit without an entry succeeds.
    commits: RefCell<VecDeque<bool>>,
    /// The effect in which the executor dies.
    kill: Cell<Option<&'static str>>,
    reset_context: Option<Context>,
}

impl Recorded {
    fn new() -> Self {
        Self {
            log: RefCell::default(),
            restore: RefCell::default(),
            data: DataSchema::Fresh,
            commits: RefCell::default(),
            kill: Cell::default(),
            reset_context: None,
        }
    }

    fn effect(&self, name: &'static str) -> Result<()> {
        self.log.borrow_mut().push(name);
        assert!(
            self.kill.get() != Some(name),
            "the executor is killed in {name}"
        );
        Ok(())
    }

    fn take_log(&self) -> Vec<&'static str> {
        self.log.take()
    }
}

impl Actions for Recorded {
    fn validate_source(&self, _: &MaintenanceRequest) -> Result<()> {
        Ok(())
    }
    fn target_schema(&self, _: &MaintenanceRequest) -> Result<(u32, u32)> {
        Ok((1, 1))
    }
    fn data_schema(&self, _: &Paths) -> Result<DataSchema> {
        Ok(self.data)
    }
    fn commit(&self, journal: &Journal, state: &MaintenanceState) -> Result<()> {
        if state.active_request.is_empty() && self.kill.get() == Some("completion commit") {
            panic!("the executor is killed before the completion commit");
        }
        if self.commits.borrow_mut().pop_front() == Some(false) {
            return Err(err("disk full"));
        }
        journal.write_state(state)
    }
    fn stop(&mut self, _: &Paths, _: &MaintenanceRequest) -> Result<()> {
        self.effect("stop")
    }
    fn remove_software(&mut self, _: &Paths) -> Result<()> {
        self.effect("remove")
    }
    fn reset_data(&mut self, paths: &Paths) -> Result<()> {
        if let Some(context) = &self.reset_context {
            Production { context }.reset_data(paths)?;
        }
        self.effect("reset")
    }
    fn replace(&mut self, _: &Paths, _: &MaintenanceRequest) -> Result<()> {
        self.effect("replace")
    }
    fn restore(&mut self, _: &Paths, _: &str) -> Result<()> {
        self.effect("restore")?;
        self.restore.borrow_mut().pop_front().map_or(Ok(()), Err)
    }
    fn verify(&mut self, _: &Paths, _: &MaintenanceRequest) -> Result<()> {
        self.effect("verify")
    }
}

struct Fixture {
    _root: tempfile::TempDir,
    paths: Paths,
    context: Context,
    actions: Recorded,
}

fn fixture() -> Fixture {
    let root = tempfile::tempdir().unwrap();
    let paths = installed(&root.path().canonicalize().unwrap());
    Fixture {
        paths,
        context: Fake::new().context(),
        actions: Recorded::new(),
        _root: root,
    }
}

impl Fixture {
    fn request(&self, id: &str, action: &str, policy: &str) -> MaintenanceRequest {
        let uninstall = action == "uninstall";
        MaintenanceRequest {
            version: 1,
            request_id: id.into(),
            action: action.into(),
            data_policy: policy.into(),
            target_app: self.paths.app.display().to_string(),
            source_app: if uninstall {
                String::new()
            } else {
                self.paths
                    .home
                    .join("staged")
                    .join(HOST_APP_NAME)
                    .display()
                    .to_string()
            },
            target_release_id: if uninstall {
                String::new()
            } else {
                "agent-vmm-2".into()
            },
            confirm_shared_host: true,
            confirm_data_deletion: policy == "reset",
            ..MaintenanceRequest::default()
        }
    }

    fn run(&mut self, request: &MaintenanceRequest) -> (MaintenanceReceipt, Result<()>) {
        let (receipt, result) = run(&self.context, &self.paths, request, &mut self.actions);
        (receipt.expect("the request was admitted"), result)
    }

    /// Runs `request` until its executor dies in `effect`. The receipt stays pending.
    fn kill_in(&mut self, request: &MaintenanceRequest, effect: &'static str) {
        self.actions.kill.set(Some(effect));
        assert!(
            catch_unwind(AssertUnwindSafe(|| run(
                &self.context,
                &self.paths,
                request,
                &mut self.actions
            )))
            .is_err()
        );
        self.actions.kill.set(None);
        self.actions.take_log();
        let killed = self.status(&request.request_id).unwrap();
        let stage = if effect == "completion commit" {
            "settled"
        } else {
            effect
        };
        assert_eq!(
            (killed.stage.as_str(), killed.outcome.as_str()),
            (stage, "pending")
        );
    }

    /// Leaves the staged release of request `id` beside the installed Host.
    fn stage(&self, id: &str) -> PathBuf {
        let stage = self
            .paths
            .app
            .parent()
            .unwrap()
            .join(format!(".Agent VMM Host.maintenance-{id}.app"));
        std::fs::create_dir_all(stage.join("Contents")).unwrap();
        stage
    }

    fn replacement(
        &self,
        previous: &str,
        id: &str,
        action: &str,
        policy: &str,
    ) -> MaintenanceRequest {
        MaintenanceRequest {
            supersedes_request_id: previous.into(),
            ..self.request(id, action, policy)
        }
    }

    fn state(&self) -> MaintenanceState {
        Journal::open(&self.context, &self.paths)
            .unwrap()
            .state()
            .unwrap()
    }

    fn status(&self, id: &str) -> Option<MaintenanceReceipt> {
        status(&self.context, &self.paths, id).unwrap()
    }
}

#[test]
fn an_update_runs_each_step_once_and_replays_its_completion() {
    let mut fixture = fixture();
    assert_eq!(fixture.status(""), None);
    let request = fixture.request("update-1", "update", "preserve");
    let (receipt, result) = fixture.run(&request);
    result.unwrap();
    assert_eq!(
        fixture.actions.take_log(),
        ["stop", "replace", "restore", "verify"]
    );
    assert_eq!(
        (
            receipt.stage.as_str(),
            receipt.outcome.as_str(),
            receipt.retryable,
            receipt.attempt
        ),
        ("settled", "succeeded", false, 1)
    );

    let value = report(Some(&receipt));
    assert_eq!(
        (value["contractVersion"].as_u64(), value["version"].as_u64()),
        (Some(1), Some(1))
    );
    assert_eq!(
        (
            value["operationId"].as_str(),
            value["kind"].as_str(),
            value["requestId"].as_str()
        ),
        (Some("update-1"), Some("update"), Some("update-1"))
    );
    assert_eq!(
        (
            value["serviceMode"].as_str(),
            value["effectsVerified"].as_bool()
        ),
        (Some("agent"), Some(true))
    );
    assert!(
        value
            .as_object()
            .unwrap()
            .values()
            .all(|field| !field.is_null()),
        "an optional field is omitted, never null: {value}"
    );
    assert!(
        value.get("failureCode").is_none()
            && value.get("continue").is_none()
            && value.get("supersedesRequestId").is_none()
    );

    let (replayed, result) = fixture.run(&request);
    result.unwrap();
    assert!(fixture.actions.take_log().is_empty());
    assert_eq!(replayed.outcome, "succeeded");
    assert_eq!(fixture.status("").unwrap().request.request_id, "update-1");
    let state = fixture.state();
    assert!(state.completed("update-1") && state.active_request.is_empty() && !state.uninstalled);

    let other = MaintenanceRequest {
        action: "reinstall".into(),
        ..request
    };
    let (_, result) = fixture.run(&other);
    assert_eq!(
        result.unwrap_err().message,
        "maintenance requestId belongs to a different action, data policy, service or artifact"
    );
}

#[test]
fn a_host_that_does_not_start_pauses_the_restore_window() {
    let mut fixture = fixture();
    let request = fixture.request("reinstall-1", "reinstall", "preserve");
    fixture
        .actions
        .restore
        .borrow_mut()
        .extend((0..3).map(|_| err("Host did not start")));
    for attempt in 1..=3 {
        let (receipt, result) = fixture.run(&request);
        assert!(result.is_err());
        assert_eq!(
            (
                receipt.failure_code.as_str(),
                receipt.retryable,
                receipt.attempt,
                receipt.stage.as_str()
            ),
            ("maintenance_incomplete", true, attempt, "restore")
        );
    }
    assert_eq!(
        fixture.actions.take_log(),
        ["stop", "replace", "restore", "restore", "restore"],
        "a retry resumes after the replacement"
    );
    let (paused, result) = fixture.run(&request);
    assert_eq!(result.unwrap_err().kind, Kind::RestoreWindowExhausted);
    assert_eq!(
        (
            paused.failure_code.as_str(),
            paused.retryable,
            paused.outcome.as_str()
        ),
        (HOST_START_FAILED, true, "failed")
    );
    assert!(fixture.actions.take_log().is_empty());
    assert_eq!(
        fixture.status("reinstall-1").unwrap().failure_code,
        HOST_START_FAILED
    );

    let (resumed, result) = fixture.run(&MaintenanceRequest {
        resume: true,
        ..request
    });
    result.unwrap();
    assert_eq!(
        (
            resumed.outcome.as_str(),
            resumed.restore_window_attempts,
            resumed.attempt
        ),
        ("succeeded", 1, 4)
    );
    assert_eq!(fixture.actions.take_log(), ["restore", "verify"]);
}

#[test]
fn a_schema_refusal_of_the_new_host_is_terminal() {
    let mut fixture = fixture();
    let request = fixture.request("update-1", "update", "preserve");
    fixture.actions.restore.borrow_mut().push_back(Error::new(
        Kind::Maintenance(HOST_START_FAILED.into()),
        "Host refused its database: STATE_SCHEMA_INCOMPATIBLE",
    ));
    let (receipt, result) = fixture.run(&request);
    assert!(result.is_err());
    assert_eq!(
        (receipt.failure_code.as_str(), receipt.retryable),
        (HOST_START_FAILED, false)
    );
    assert!(
        fixture.state().active_request.is_empty(),
        "a terminal failure releases the owner"
    );
    let (again, result) = fixture.run(&request);
    assert_eq!(
        result.unwrap_err().message,
        "Host refused its database: STATE_SCHEMA_INCOMPATIBLE"
    );
    assert_eq!(again.failure_code, HOST_START_FAILED);
    assert_eq!(fixture.actions.take_log(), ["stop", "replace", "restore"]);
}

#[test]
fn a_target_that_cannot_open_the_data_is_refused_before_any_effect() {
    let mut fixture = fixture();
    fixture.actions.data = DataSchema::Version(37);
    let request = fixture.request("update-1", "update", "preserve");
    let (receipt, result) = fixture.run(&request);
    assert!(
        result
            .unwrap_err()
            .message
            .contains("schema 37 cannot migrate to schema 1")
    );
    assert_eq!(
        (
            receipt.failure_code.as_str(),
            receipt.retryable,
            receipt.outcome.as_str(),
            receipt.stage.as_str()
        ),
        (TARGET_OLDER_THAN_DATA, false, "failed", "accepted")
    );
    assert!(fixture.actions.take_log().is_empty());
    assert_eq!(
        fixture.state(),
        MaintenanceState {
            version: 1,
            ..MaintenanceState::default()
        },
        "a refusal does not change the owner state"
    );
    assert_eq!(
        fixture.status("update-1").unwrap().failure_code,
        TARGET_OLDER_THAN_DATA
    );

    // A reset discards the data, so the same target is accepted.
    let reset = fixture.request("reinstall-1", "reinstall", "reset");
    fixture.run(&reset).1.unwrap();
    assert_eq!(
        fixture.actions.take_log(),
        ["stop", "reset", "replace", "restore", "verify"]
    );
}

#[test]
fn only_the_exact_failed_request_can_be_replaced() {
    let mut fixture = fixture();
    let first = fixture.request("update-1", "update", "preserve");
    fixture
        .actions
        .restore
        .borrow_mut()
        .push_back(err("Host did not start"));
    assert!(fixture.run(&first).1.is_err());

    let second = fixture.request("update-2", "update", "preserve");
    let (receipt, result) = run(
        &fixture.context,
        &fixture.paths,
        &second,
        &mut fixture.actions,
    );
    assert!(receipt.is_none());
    assert_eq!(
        result.unwrap_err().message,
        "continue the existing maintenance request before starting another"
    );
    let wrong = MaintenanceRequest {
        supersedes_request_id: "update-0".into(),
        ..second.clone()
    };
    assert_eq!(
        run(
            &fixture.context,
            &fixture.paths,
            &wrong,
            &mut fixture.actions
        )
        .1
        .unwrap_err()
        .message,
        "only the exact active maintenance request can be replaced"
    );
    let other_host = MaintenanceRequest {
        supersedes_request_id: "update-1".into(),
        ..second.clone()
    };
    let mut other_user = fixture.paths.clone();
    other_user.service.user = "other".into();
    assert_eq!(
        run(
            &fixture.context,
            &other_user,
            &other_host,
            &mut fixture.actions
        )
        .1
        .unwrap_err()
        .message,
        "replacement requires an unfinished receipt for the same Host and service"
    );

    let replacement = MaintenanceRequest {
        supersedes_request_id: "update-1".into(),
        ..second
    };
    fixture.actions.take_log();
    let (receipt, result) = fixture.run(&replacement);
    result.unwrap();
    assert_eq!(receipt.outcome, "succeeded");
    assert_eq!(
        fixture.actions.take_log(),
        ["stop", "replace", "restore", "verify"]
    );
    let superseded = fixture.status("update-1").unwrap();
    assert_eq!(
        (
            superseded.outcome.as_str(),
            superseded.superseded_by_request_id.as_str(),
            superseded.retryable
        ),
        ("superseded", "update-2", false)
    );
    let (old, result) = fixture.run(&first);
    assert!(result.is_ok() && old.outcome == "superseded" && fixture.actions.take_log().is_empty());
}

#[test]
fn a_killed_request_is_replaced_and_its_staged_release_is_removed() {
    for (effect, action) in [("stop", "uninstall"), ("replace", "reinstall")] {
        let mut fixture = fixture();
        let first = fixture.request("reinstall-1", "reinstall", "preserve");
        fixture.kill_in(&first, effect);
        let stage = fixture.stage("reinstall-1");

        let (receipt, result) =
            fixture.run(&fixture.replacement("reinstall-1", "next-1", action, "preserve"));
        result.unwrap();
        assert_eq!(
            receipt.outcome, "succeeded",
            "{action} replaces a request that died in {effect}"
        );
        assert!(
            !stage.exists(),
            "the staged release of the replaced request is removed"
        );
        let superseded = fixture.status("reinstall-1").unwrap();
        assert_eq!(
            (
                superseded.outcome.as_str(),
                superseded.superseded_by_request_id.as_str()
            ),
            ("superseded", "next-1")
        );
    }
}

#[test]
fn a_reset_that_started_to_delete_data_is_replaced_only_by_a_reset() {
    let mut fixture = fixture();
    let first = fixture.request("reinstall-1", "reinstall", "reset");
    fixture.kill_in(&first, "reset");
    let preserve = fixture.replacement("reinstall-1", "uninstall-1", "uninstall", "preserve");
    let (receipt, result) = run(
        &fixture.context,
        &fixture.paths,
        &preserve,
        &mut fixture.actions,
    );
    assert!(receipt.is_none());
    assert_eq!(
        result.unwrap_err().message,
        "the replaced request started to delete the Host data; the replacement must also reset the data"
    );
    assert!(
        fixture.actions.take_log().is_empty() && fixture.state().active_request == "reinstall-1"
    );

    let (receipt, result) =
        fixture.run(&fixture.replacement("reinstall-1", "uninstall-2", "uninstall", "reset"));
    result.unwrap();
    assert_eq!(
        fixture.actions.take_log(),
        ["stop", "reset", "remove", "verify"]
    );
    assert!(receipt.progress.data_cleared && fixture.state().uninstalled);

    // The stop stage removes no data, so the owner can still keep it.
    let mut fixture = self::fixture();
    fixture.kill_in(
        &fixture.request("reinstall-1", "reinstall", "reset"),
        "stop",
    );
    fixture
        .run(&fixture.replacement("reinstall-1", "uninstall-1", "uninstall", "preserve"))
        .1
        .unwrap();
    assert_eq!(fixture.actions.take_log(), ["stop", "remove", "verify"]);
}

#[test]
fn each_accepted_reset_advances_the_data_epoch_once() {
    let mut fixture = fixture();
    let update = fixture.request("update-1", "update", "preserve");
    fixture.run(&update).1.unwrap();
    assert_eq!(
        fixture.state().data_epoch,
        0,
        "a request that preserves the data keeps the epoch"
    );

    let reset = fixture.request("reinstall-1", "reinstall", "reset");
    fixture.actions.commits.borrow_mut().push_back(false);
    assert!(
        run(
            &fixture.context,
            &fixture.paths,
            &reset,
            &mut fixture.actions
        )
        .1
        .is_err()
    );
    assert_eq!(
        fixture.state().data_epoch,
        0,
        "a failed admission commit accepts nothing"
    );

    fixture.kill_in(&reset, "reset");
    assert_eq!(
        fixture.state().data_epoch,
        1,
        "the epoch changes before the data is removed"
    );
    fixture
        .actions
        .restore
        .borrow_mut()
        .push_back(err("Host did not start"));
    assert!(fixture.run(&reset).1.is_err());
    fixture.run(&reset).1.unwrap();
    fixture.run(&reset).1.unwrap();
    assert_eq!(
        fixture.state().data_epoch,
        1,
        "a continued and a replayed request keep the epoch"
    );

    let uninstall = fixture.request("uninstall-1", "uninstall", "reset");
    fixture.run(&uninstall).1.unwrap();
    assert_eq!(fixture.state().data_epoch, 2);
}

#[test]
fn an_uninstall_with_reset_replaces_an_unfinished_service_request() {
    let mut fixture = fixture();
    let update = LifecycleOperation {
        operation_id: "op-1".into(),
        outcome: "pending".into(),
        stage: "replace".into(),
        ..LifecycleOperation::unknown("update-1", "update")
    };
    journal::persist(&fixture.context, &fixture.paths, &update).unwrap();
    assert_eq!(fixture.state().active_request, "update-1");
    let stage = fixture.stage("update-1");

    for (id, action, policy) in [
        ("reinstall-1", "reinstall", "reset"),
        ("uninstall-1", "uninstall", "preserve"),
    ] {
        let refused = fixture.replacement("update-1", id, action, policy);
        let (receipt, result) = run(
            &fixture.context,
            &fixture.paths,
            &refused,
            &mut fixture.actions,
        );
        assert!(receipt.is_none());
        assert_eq!(
            result.unwrap_err().message,
            "only an uninstall that resets the data can replace an unfinished service request"
        );
    }
    assert!(fixture.actions.take_log().is_empty() && fixture.state().active_request == "update-1");

    fixture
        .run(&fixture.replacement("update-1", "uninstall-2", "uninstall", "reset"))
        .1
        .unwrap();
    assert_eq!(
        fixture.actions.take_log(),
        ["stop", "reset", "remove", "verify"]
    );
    let state = fixture.state();
    assert!(state.uninstalled && state.active_request.is_empty() && !stage.exists());
    assert_eq!(
        (state.superseded_by("update-1"), state.data_epoch),
        ("uninstall-2", 1)
    );
    let (old, result) = operation::run(
        &fixture.context,
        &fixture.paths,
        operation::Request::new("update", "update-1"),
        &mut || Ok(()),
    );
    assert_eq!(
        (old.outcome.as_str(), result.unwrap_err().message.as_str()),
        ("superseded", "request was superseded by uninstall-2")
    );
}

#[test]
fn an_uninstall_is_verified_only_after_launchd_drops_both_jobs() {
    let fixture = fixture();
    let request = fixture.request("uninstall-1", "uninstall", "preserve");
    remove_software(&fixture.paths).unwrap();
    let verify = |running| {
        Production {
            context: &Fake::with(service_manager(running)).context(),
        }
        .verify(&fixture.paths, &request)
    };
    assert_eq!(
        verify(true).unwrap_err().message,
        "Host service removal is not confirmed"
    );
    verify(false).unwrap();
}

#[test]
fn a_reset_fences_old_install_requests_and_an_uninstall_closes_the_installation() {
    let mut fixture = fixture();
    let legacy = LifecycleOperation {
        operation_id: "op-1".into(),
        outcome: "failed".into(),
        retryable: true,
        ..LifecycleOperation::unknown("install-1", "install-managed")
    };
    journal::persist(&fixture.context, &fixture.paths, &legacy).unwrap();
    let claimed = LifecycleOperation {
        operation_id: "op-2".into(),
        target_registration_id: "reg-1".into(),
        outcome: "succeeded".into(),
        ..LifecycleOperation::unknown("install-2", "registration-claim")
    };
    journal::persist(&fixture.context, &fixture.paths, &claimed).unwrap();
    let journal = Journal::open(&fixture.context, &fixture.paths).unwrap();
    journal.plan_dir("install-2", true).unwrap();
    drop(journal);

    let request = fixture.request("uninstall-1", "uninstall", "reset");
    let (receipt, result) = fixture.run(&request);
    result.unwrap();
    assert_eq!(
        fixture.actions.take_log(),
        ["stop", "reset", "remove", "verify"]
    );
    assert!(receipt.progress.data_cleared && receipt.progress.software_removed);
    let state = fixture.state();
    assert!(
        state.uninstalled
            && state.blocked("install-1")
            && state.blocked("install-2")
            && state.registration_request("reg-1").is_empty()
    );

    // The fence outranks the historical receipt, which still says retryable, while a new rebind request reads null.
    let arguments = ["--request-id".to_string(), "install-1".to_string()];
    assert_eq!(
        crate::report::operation(&fixture.context, &fixture.paths, &arguments)
            .unwrap_err()
            .kind,
        Kind::RequestBlocked("install-1".into())
    );
    let rebind_args = [
        "--request-id".to_string(),
        "rebind-1".to_string(),
        "--registration-id".to_string(),
        "reg-1".to_string(),
    ];
    assert_eq!(
        crate::report::operation(&fixture.context, &fixture.paths, &rebind_args).unwrap(),
        serde_json::Value::Null
    );

    // Even when an older reset left registration_requests pointing at a fenced claim, a new request reads null.
    let journal = Journal::open(&fixture.context, &fixture.paths).unwrap();
    let mut legacy_reset_state = journal.state().unwrap();
    legacy_reset_state
        .registration_requests
        .insert("reg-1".into(), "install-2".into());
    journal.write_state(&legacy_reset_state).unwrap();
    drop(journal);
    assert_eq!(
        crate::report::operation(&fixture.context, &fixture.paths, &rebind_args).unwrap(),
        serde_json::Value::Null
    );
    let old_claim_args = [
        "--request-id".to_string(),
        "install-2".to_string(),
        "--registration-id".to_string(),
        "reg-1".to_string(),
    ];
    assert_eq!(
        crate::report::operation(&fixture.context, &fixture.paths, &old_claim_args)
            .unwrap_err()
            .kind,
        Kind::RequestBlocked("install-2".into())
    );

    let (_, result) = operation::run(
        &fixture.context,
        &fixture.paths,
        operation::Request::new("repair", "repair-1"),
        &mut || Ok(()),
    );
    assert_eq!(
        result.unwrap_err().message,
        "the local owner removed this registration or Host installation"
    );
    assert_eq!(
        journal::lock_mutation(&fixture.context, &fixture.paths)
            .err()
            .unwrap()
            .kind,
        Kind::HostUninstalled
    );
}

#[test]
fn a_failed_journal_commit_leaves_a_request_that_the_same_identity_finishes() {
    let mut fixture = fixture();
    let request = fixture.request("update-1", "update", "preserve");
    // The admission commit fails: the staged receipt authorizes nothing and is not reported.
    fixture.actions.commits.borrow_mut().push_back(false);
    let (receipt, result) = run(
        &fixture.context,
        &fixture.paths,
        &request,
        &mut fixture.actions,
    );
    assert!(receipt.is_none() && result.unwrap_err().message == "disk full");
    assert!(fixture.actions.take_log().is_empty() && fixture.state().latest_request.is_empty());
    assert_eq!(fixture.status("update-1"), None);

    // The completion commit fails: the effects are verified, and the receipt stays unfinished.
    fixture.actions.commits.borrow_mut().extend([true, false]);
    let (receipt, result) = fixture.run(&request);
    assert!(result.is_err());
    assert_eq!(
        (
            receipt.outcome.as_str(),
            receipt.retryable,
            receipt.failure_code.as_str()
        ),
        ("failed", true, "maintenance_incomplete")
    );
    assert!(receipt.progress.effects_verified);
    assert_eq!(
        fixture.actions.take_log(),
        ["stop", "replace", "restore", "verify"]
    );
    assert_eq!(fixture.status("update-1").unwrap().outcome, "failed");

    let (settled, result) = fixture.run(&request);
    result.unwrap();
    assert!(
        fixture.actions.take_log().is_empty(),
        "verified effects are settled without running again"
    );
    assert_eq!(
        (settled.outcome.as_str(), settled.stage.as_str()),
        ("succeeded", "settled")
    );
    assert!(fixture.state().completed("update-1"));
}

#[test]
fn requests_are_validated_against_the_contract() {
    let fixture = fixture();
    let valid = fixture.request("update-1", "update", "preserve");
    let encoded = serde_json::to_vec(&serde_json::json!({
        "version": 1, "requestId": "r", "action": "update", "dataPolicy": "preserve", "targetApp": "/t", "sourceApp": "/s", "targetReleaseId": "x",
        "supersedesRequestId": "p", "confirmSharedHost": true, "continue": true, "confirmDataDeletion": false,
    }))
    .unwrap();
    let decoded = MaintenanceRequest::decode(&encoded).unwrap();
    assert!(
        decoded.resume && decoded.supersedes_request_id == "p",
        "every key of the contract is accepted"
    );
    assert!(
        MaintenanceRequest::decode(br#"{"version":1,"requestID":"r"}"#).is_err(),
        "an unknown key is refused"
    );
    assert!(MaintenanceRequest::decode(br#"{"version":"1"}"#).is_err());

    let refused =
        |request: MaintenanceRequest| validate(&fixture.paths, &request).unwrap_err().message;
    assert!(
        refused(MaintenanceRequest {
            confirm_shared_host: false,
            ..valid.clone()
        })
        .contains("explicit shared Host confirmation")
    );
    assert_eq!(
        refused(MaintenanceRequest {
            data_policy: "reset".into(),
            confirm_data_deletion: true,
            ..valid.clone()
        }),
        "update must preserve data"
    );
    assert_eq!(
        refused(MaintenanceRequest {
            confirm_data_deletion: true,
            ..valid.clone()
        }),
        "data deletion confirmation conflicts with preserve"
    );
    assert_eq!(
        refused(MaintenanceRequest {
            target_app: "/Applications/Agent VMM Host.app".into(),
            ..valid.clone()
        }),
        "maintenance target must be this service user's standard shared Host app"
    );
    assert_eq!(
        refused(MaintenanceRequest {
            source_app: fixture.paths.logs.join(HOST_APP_NAME).display().to_string(),
            ..valid.clone()
        }),
        "maintenance source must be outside the target and reset data"
    );
    assert_eq!(
        refused(MaintenanceRequest {
            action: "uninstall".into(),
            ..valid.clone()
        }),
        "uninstall does not accept an installation artifact"
    );
    assert_eq!(
        refused(MaintenanceRequest {
            supersedes_request_id: "update-1".into(),
            ..valid.clone()
        }),
        "maintenance replacement requires an exact prior request"
    );
    validate(&fixture.paths, &valid).unwrap();
}

fn force_request(fixture: &Fixture) -> MaintenanceRequest {
    let mut request =
        serde_json::to_value(fixture.request("force-1", "reinstall", "reset")).unwrap();
    request["force"] = true.into();
    serde_json::from_value(request).unwrap()
}

#[test]
fn force_requires_a_confirmed_reset_reinstall() {
    let fixture = fixture();
    for (action, policy, confirm) in [
        ("reinstall", "preserve", false),
        ("update", "preserve", false),
        ("uninstall", "reset", true),
        ("reinstall", "reset", false),
    ] {
        let request = MaintenanceRequest {
            force: true,
            confirm_data_deletion: confirm,
            ..fixture.request("force-1", action, policy)
        };
        assert!(MaintenanceRequest::decode(&serde_json::to_vec(&request).unwrap()).is_err());
        assert!(validate(&fixture.paths, &request).is_err());
    }
    let request = serde_json::to_vec(&force_request(&fixture)).unwrap();
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&request).unwrap()["force"],
        true
    );
    assert!(MaintenanceRequest::decode(&request).unwrap().force);
    let mut request =
        serde_json::to_value(fixture.request("normal", "update", "preserve")).unwrap();
    assert!(request.get("force").is_none());
    request["force"] = false.into();
    assert!(
        !MaintenanceRequest::decode(&serde_json::to_vec(&request).unwrap())
            .unwrap()
            .force
    );
    request["force"] = "true".into();
    assert!(MaintenanceRequest::decode(&serde_json::to_vec(&request).unwrap()).is_err());
}

#[test]
fn force_rebuilds_unreadable_state_and_fences_old_requests() {
    for broken_state in [b"broken".as_slice(), br#"{"version":2}"#] {
        let mut fixture = fixture();
        let old = fixture.request("old-reinstall", "reinstall", "reset");
        fixture.kill_in(&old, "stop");
        let journal = Journal::open(&fixture.context, &fixture.paths).unwrap();
        let old_name = receipt_name(&old.request_id);
        let old_receipt: serde_json::Value = journal.read(&old_name).unwrap();
        for (id, kind) in [
            ("legacy-install", "install-managed"),
            ("pending-claim", "registration-claim"),
            ("pending-recover", "registration-recover"),
        ] {
            let receipt = LifecycleOperation::unknown(id, kind);
            journal.write(&receipt_name(id), &receipt).unwrap();
        }
        journal.plan_dir("old-plan", true).unwrap();
        journal
            .dir()
            .child_or_create("install-completions", None)
            .unwrap()
            .write("old-completion.json", b"{}", 0o600, None)
            .unwrap();
        fixture.actions.reset_context = Some(fixture.context.clone());
        let state_path = fixture.paths.application_data.join("state.json");
        std::fs::write(&state_path, broken_state).unwrap();
        use std::os::unix::fs::MetadataExt;
        let data = fixture.paths.application_data.clone();
        let inode = |name: &str| std::fs::metadata(data.join(name)).unwrap().ino();
        let owner_identity = (inode(""), inode("owner.lock"));
        let mut force = force_request(&fixture);
        force.supersedes_request_id = "unaccepted-comma".into();
        fixture.actions.commits.borrow_mut().push_back(false);
        let (_, result) = run(
            &fixture.context,
            &fixture.paths,
            &force,
            &mut fixture.actions,
        );
        assert!(result.is_err());
        assert_eq!(std::fs::read(&state_path).unwrap(), broken_state);
        assert!(fixture.actions.take_log().is_empty());

        fixture.run(&force).1.unwrap();
        assert_eq!(
            fixture.actions.take_log(),
            ["stop", "reset", "replace", "restore", "verify"]
        );
        assert_eq!(owner_identity, (inode(""), inode("owner.lock")));
        assert!(!data.join("install-operations").exists());
        assert!(!data.join("install-completions").exists());
        let state = fixture.state();
        assert_eq!(state.version, 1);
        assert!(state.data_epoch > 0 && state.completed("force-1"));
        for id in [
            "legacy-install",
            "pending-claim",
            "pending-recover",
            "old-plan",
            "old-completion",
        ] {
            assert!(state.blocked(id), "missing fence for {id}");
        }
        assert_eq!(state.superseded_by("unaccepted-comma"), "force-1");
        assert_eq!(
            journal.read::<serde_json::Value>(&old_name).unwrap(),
            old_receipt
        );
        for replay in [
            old,
            fixture.request("unaccepted-comma", "reinstall", "reset"),
        ] {
            let (_, result) = run(
                &fixture.context,
                &fixture.paths,
                &replay,
                &mut fixture.actions,
            );
            let message = result.unwrap_err().message;
            assert!(
                message.contains("no longer current") || message.contains("receipt is unavailable"),
                "{message}"
            );
            assert!(fixture.actions.take_log().is_empty());
        }
    }
}

#[test]
fn force_takes_over_an_exclusive_request_without_a_usable_receipt() {
    for receipt in ["service", "terminal", "unknown", "missing", "corrupt"] {
        let mut fixture = fixture();
        let journal = Journal::open_or_create(&fixture.context, &fixture.paths).unwrap();
        let active = "old-active";
        let name = receipt_name(active);
        match receipt {
            "service" => journal
                .write(
                    &name,
                    &LifecycleOperation {
                        operation_id: active.into(),
                        outcome: "pending".into(),
                        ..LifecycleOperation::unknown(active, "update")
                    },
                )
                .unwrap(),
            "terminal" | "unknown" => journal
                .write(
                    &name,
                    &MaintenanceReceipt::new(
                        &fixture.paths,
                        &fixture.request(active, "update", "preserve"),
                        if receipt == "terminal" {
                            "failed"
                        } else {
                            "unknown"
                        },
                    ),
                )
                .unwrap(),
            "corrupt" => journal.dir().write(&name, b"{", 0o600, None).unwrap(),
            _ => {}
        }
        let mut state = fixture.state();
        state.active_request = active.into();
        state.latest_request = active.into();
        state.data_epoch = 2;
        state.blocked_installs.insert("old-blocked".into(), true);
        state.completed_requests.insert("old-complete".into(), true);
        state
            .removed_registrations
            .insert("old-registration".into(), true);
        state
            .superseded_requests
            .insert("old-superseded".into(), "old-complete".into());
        journal.write_state(&state).unwrap();
        if receipt != "terminal" {
            let ordinary = fixture.request("ordinary-reinstall", "reinstall", "reset");
            let (_, result) = run(
                &fixture.context,
                &fixture.paths,
                &ordinary,
                &mut fixture.actions,
            );
            assert!(result.is_err());
            assert_eq!(fixture.state().active_request, active);
            assert!(fixture.actions.take_log().is_empty());
        }
        let mut request = force_request(&fixture);
        request.supersedes_request_id = "another-old".into();
        fixture.run(&request).1.unwrap();
        assert_eq!(
            fixture.actions.take_log(),
            ["stop", "reset", "replace", "restore", "verify"]
        );
        let state = fixture.state();
        assert_eq!(state.data_epoch, 3);
        assert_eq!(state.superseded_by(active), "force-1");
        assert_eq!(state.superseded_by("another-old"), "force-1");
        assert_eq!(state.superseded_by("old-superseded"), "old-complete");
        assert!(state.blocked("old-blocked"));
        assert!(state.completed("old-complete"));
        assert!(state.removed("old-registration"));
    }
}

#[test]
fn force_resumes_from_committed_cutover_progress() {
    for (point, cleared, expected) in [
        (
            "reset",
            false,
            &["stop", "reset", "replace", "restore", "verify"][..],
        ),
        (
            "replace",
            true,
            &["stop", "replace", "restore", "verify"][..],
        ),
        ("restore", true, &["restore", "verify"][..]),
        ("completion commit", true, &[][..]),
    ] {
        let mut fixture = fixture();
        let request = force_request(&fixture);
        fixture.actions.reset_context = Some(fixture.context.clone());
        Journal::open_or_create(&fixture.context, &fixture.paths).unwrap();
        let data_file = fixture.paths.application_data.join("host.sqlite");
        std::fs::write(&data_file, b"old data").unwrap();
        fixture.kill_in(&request, point);
        assert!(!data_file.exists());
        let saved = fixture.status("force-1").unwrap();
        assert_eq!(saved.progress.data_cleared, cleared);
        assert!(saved.request.force);
        if cleared {
            std::fs::write(&data_file, b"new data").unwrap();
        }
        fixture.run(&request).1.unwrap();
        assert_eq!(fixture.actions.take_log(), expected);
        if cleared {
            assert_eq!(std::fs::read(&data_file).unwrap(), b"new data");
        }
        assert_eq!(fixture.state().data_epoch, 1);
    }
}

#[test]
fn a_terminal_software_receipt_releases_an_active_pointer_after_a_failed_commit() {
    let mut fixture = fixture();
    let old = fixture.request("terminal-update", "update", "preserve");
    fixture.actions.restore.borrow_mut().push_back(Error::new(
        Kind::Maintenance(HOST_START_FAILED.into()),
        "schema refusal",
    ));
    fixture.actions.commits.borrow_mut().extend([true, false]);
    let (terminal, result) = fixture.run(&old);
    assert!(result.unwrap_err().message.contains("disk full"));
    assert_eq!(fixture.state().active_request, old.request_id);
    fixture.actions.take_log();
    let next = fixture.request("next-update", "update", "preserve");
    fixture.run(&next).1.unwrap();
    assert_eq!(
        fixture.actions.take_log(),
        ["stop", "replace", "restore", "verify"]
    );
    assert_eq!(fixture.status(&old.request_id), Some(terminal));
}

#[test]
fn system_jobs_and_definitions_block_vm_stop_for_non_root_maintenance() {
    for (daemon, loaded) in [(false, false), (false, true), (true, true)] {
        for carrier in [false, true] {
            for force in [false, true] {
                let mut fixture = fixture();
                if daemon {
                    daemon_paths(&mut fixture);
                }
                let job = if carrier {
                    super::super::launchd::Job::Carrier
                } else {
                    super::super::launchd::Job::Host
                };
                if !loaded {
                    let definition = job.alternate_plist(&fixture.paths);
                    std::fs::create_dir_all(definition.parent().unwrap()).unwrap();
                    std::fs::write(definition, b"").unwrap();
                }
                let system_target = format!("system/{}", job.label());
                let mut manager = service_manager(true);
                let mut fake = Fake::with(move |program, args| {
                    if loaded && program == "/bin/launchctl" && args == ["print", &system_target] {
                        return crate::testing::output(0, "", "");
                    }
                    manager(program, args)
                });
                std::sync::Arc::get_mut(&mut fake).unwrap().euid = 501;
                fixture.paths.service.uid = 501;
                let request = if force {
                    force_request(&fixture)
                } else {
                    fixture.request("reinstall-1", "reinstall", "reset")
                };
                let error = Production {
                    context: &fake.context(),
                }
                .stop(&fixture.paths, &request)
                .unwrap_err();
                assert!(error.message.contains("administrator"), "{error}");
                assert!(fake.calls().is_empty());
                assert!(
                    fake.commands
                        .lock()
                        .unwrap()
                        .iter()
                        .all(|cmd| !cmd.contains("bootout"))
                );
            }
        }
    }
}

#[test]
fn force_retries_admission_and_removes_the_displaced_active_stage() {
    let mut fixture = fixture();
    let old = fixture.request("old-active", "update", "preserve");
    fixture.kill_in(&old, "replace");
    let stage = fixture.stage(&old.request_id);

    let force = force_request(&fixture);
    fixture.actions.commits.borrow_mut().push_back(false);
    let (_, result) = run(
        &fixture.context,
        &fixture.paths,
        &force,
        &mut fixture.actions,
    );
    assert!(result.unwrap_err().message.contains("disk full"));
    assert_eq!(fixture.state().active_request, old.request_id);
    assert!(fixture.actions.take_log().is_empty() && stage.is_dir());

    fixture.run(&force).1.unwrap();
    assert_eq!(
        fixture.actions.take_log(),
        ["stop", "reset", "replace", "restore", "verify"]
    );
    assert!(!stage.exists());
    assert_eq!(
        fixture.state().superseded_by(&old.request_id),
        force.request_id
    );
}

#[test]
fn rebuilding_fences_service_replays_and_inherits_missing_predecessors() {
    let mut fixture = fixture();
    let old = LifecycleOperation {
        operation_id: "old-host-update".into(),
        outcome: "pending".into(),
        ..LifecycleOperation::unknown("old-host-update", "update")
    };
    journal::persist(&fixture.context, &fixture.paths, &old).unwrap();
    let state_path = fixture.paths.application_data.join("state.json");
    let mut force = force_request(&fixture);
    force.supersedes_request_id = "missing-comma-id".into();
    for (id, previous) in [("force-1", "missing-comma-id"), ("force-2", "")] {
        force.request_id = id.into();
        force.supersedes_request_id = previous.into();
        std::fs::write(&state_path, b"{").unwrap();
        fixture.run(&force).1.unwrap();
        fixture.actions.take_log();

        let mut calls = 0;
        let (receipt, result) = operation::run(
            &fixture.context,
            &fixture.paths,
            operation::Request::new("update", &old.request_id),
            &mut || {
                calls += 1;
                Ok(())
            },
        );
        assert_eq!(receipt.outcome, "superseded");
        assert!(result.unwrap_err().message.contains(id));
        assert_eq!(calls, 0);
        let missing = fixture.request("missing-comma-id", "reinstall", "reset");
        let (_, result) = run(
            &fixture.context,
            &fixture.paths,
            &missing,
            &mut fixture.actions,
        );
        assert!(
            result
                .unwrap_err()
                .message
                .contains("receipt is unavailable")
        );
        assert!(fixture.actions.take_log().is_empty());
    }
}

#[test]
fn lifecycle_admission_and_mutation_release_only_a_failed_software_pointer() {
    for mutation in [false, true] {
        for outcome in ["failed", "succeeded", "unknown", "retryable"] {
            let mut fixture = fixture();
            let old = fixture.request("old-active", "update", "preserve");
            fixture.kill_in(&old, "restore");
            let journal = Journal::open(&fixture.context, &fixture.paths).unwrap();
            let mut receipt = fixture.status(&old.request_id).unwrap();
            receipt.outcome = if outcome == "retryable" {
                "failed"
            } else {
                outcome
            }
            .into();
            receipt.retryable = outcome == "retryable";
            let name = receipt_name(&old.request_id);
            journal.write(&name, &receipt).unwrap();
            let mut calls = 0;
            let result = if mutation {
                journal::lock_mutation(&fixture.context, &fixture.paths).map(|_| ())
            } else {
                operation::run(
                    &fixture.context,
                    &fixture.paths,
                    operation::Request::new("update", "new-update"),
                    &mut || {
                        calls += 1;
                        Ok(())
                    },
                )
                .1
            };
            if outcome == "failed" {
                result.unwrap();
                assert_eq!(calls, u8::from(!mutation));
                assert!(fixture.state().active_request.is_empty());
            } else {
                assert_eq!(
                    result.unwrap_err().kind,
                    Kind::ExclusiveBusy(old.request_id.clone())
                );
                assert_eq!(fixture.state().active_request, old.request_id);
                assert_eq!(calls, 0);
            }
            assert_eq!(journal.read::<MaintenanceReceipt>(&name).unwrap(), receipt);
            if outcome == "succeeded" {
                let next = fixture.request("next-software", "update", "preserve");
                let (_, result) = run(
                    &fixture.context,
                    &fixture.paths,
                    &next,
                    &mut fixture.actions,
                );
                assert!(result.is_err());
                assert_eq!(fixture.state().active_request, old.request_id);
            }
        }
    }
}

fn daemon_paths(fixture: &mut Fixture) {
    use super::super::launchd::Job;
    fixture.paths.service.mode = ServiceMode::Daemon;
    fixture.paths.host_plist = fixture.paths.daemon_plist.clone();
    std::fs::remove_file(&fixture.paths.agent_plist).unwrap();
    std::fs::create_dir_all(fixture.paths.daemon_plist.parent().unwrap()).unwrap();
    for job in [Job::Host, Job::Carrier] {
        std::fs::write(
            job.plist(&fixture.paths),
            job.definition(&fixture.paths, true),
        )
        .unwrap();
    }
}

#[test]
fn stopped_daemon_definitions_allow_non_root_host_and_runtime_stops() {
    use super::super::service::{Scope, stop};
    let mut fixture = fixture();
    daemon_paths(&mut fixture);
    let mut fake = Fake::with(service_manager(false));
    std::sync::Arc::get_mut(&mut fake).unwrap().euid = 501;
    let context = fake.context();
    stop(
        &context,
        &fixture.paths,
        Scope::Host,
        crate::error::Deadline::after(std::time::Duration::from_secs(2)),
    )
    .unwrap();
    let request = fixture.request("ordinary", "reinstall", "reset");
    Production { context: &context }
        .stop(&fixture.paths, &request)
        .unwrap();
    assert!(fake.calls().is_empty());
    assert!(fixture.paths.daemon_plist.is_file());
}

#[test]
fn daemon_host_update_leaves_the_matching_system_carrier_running() {
    use super::super::{carrier, launchd::Job};
    let mut fixture = fixture();
    daemon_paths(&mut fixture);
    let request = fixture.request("new-update", "update", "preserve");
    for bundle in [&fixture.paths.app, Path::new(&request.source_app)] {
        for file in [
            carrier::CARRIER_EXECUTABLE,
            "Contents/Resources/Guest/manifest.json",
        ] {
            let path = bundle.join(file);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, b"same release content").unwrap();
        }
    }
    let carrier = format!("system/{}", Job::Carrier.label());
    let mut manager = service_manager(false);
    let mut fake = Fake::with(move |program, args| {
        if program == "/bin/launchctl" && args == ["print", &carrier] {
            return crate::testing::output(0, "pid = 4242", "");
        }
        manager(program, args)
    });
    std::sync::Arc::get_mut(&mut fake).unwrap().euid = 501;
    let context = fake.context();
    carrier::record(&context, &fixture.paths).unwrap();
    Production { context: &context }
        .stop(&fixture.paths, &request)
        .unwrap();
    assert!(fake.calls().is_empty());
    let commands = fake.commands.lock().unwrap();
    assert_eq!(
        commands
            .iter()
            .filter(|command| command.contains("-carrier"))
            .count(),
        1
    );
    assert!(commands.iter().all(|command| !command.contains("bootout")));
}

#[test]
fn daemon_maintenance_restores_after_admin_loads_the_replacement() {
    use super::super::carrier;
    let mut fixture = fixture();
    daemon_paths(&mut fixture);
    for file in [
        carrier::CARRIER_EXECUTABLE,
        "Contents/Resources/Guest/manifest.json",
    ] {
        let path = fixture.paths.app.join(file);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, b"replacement release content").unwrap();
    }
    use std::sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    };
    let loaded = Arc::new(AtomicBool::new(false));
    let launched = loaded.clone();
    let mut manager = service_manager(false);
    let mut fake = Fake::with(move |program, args| {
        if launched.load(Ordering::Relaxed)
            && program == "/bin/launchctl"
            && args[0] == "print"
            && args[1].starts_with("system/")
        {
            return crate::testing::output(0, "pid = 4242", "");
        }
        manager(program, args)
    });
    std::sync::Arc::get_mut(&mut fake).unwrap().euid = 501;
    let context = fake.context();
    assert!(!carrier::started_from(
        &context,
        &fixture.paths,
        &fixture.paths.app
    ));
    let mut actions = Production { context: &context };
    let error = actions
        .restore(&fixture.paths, "resume-daemon")
        .unwrap_err();
    assert!(error.message.contains("administrator"));
    assert!(fake.calls().is_empty() && !fixture.paths.service_config_file.exists());
    loaded.store(true, Ordering::Relaxed);
    actions.restore(&fixture.paths, "resume-daemon").unwrap();
    assert!(carrier::started_from(
        &context,
        &fixture.paths,
        &fixture.paths.app
    ));
    assert!(fixture.paths.service_config_file.is_file());
}

#[test]
fn force_fences_pending_service_receipts_before_the_owner_index_commit() {
    let mut replays = Vec::new();
    for index in ["missing", "previous", "malformed"] {
        let mut fixture = fixture();
        let journal = Journal::open_or_create(&fixture.context, &fixture.paths).unwrap();
        match index {
            "previous" => journal
                .write_state(&MaintenanceState {
                    version: 1,
                    latest_request: "previous".into(),
                    data_epoch: 9,
                    superseded_requests: [("old-fenced".into(), "earlier-force".into())].into(),
                    ..MaintenanceState::default()
                })
                .unwrap(),
            "malformed" => journal
                .dir()
                .write("state.json", b"{", 0o600, None)
                .unwrap(),
            _ => {}
        }
        // The executor stops after writing each pending receipt and before updating the owner index.
        for id in ["pending-update", "old-fenced"] {
            let old = LifecycleOperation {
                operation_id: id.into(),
                outcome: "pending".into(),
                ..LifecycleOperation::unknown(id, "update")
            };
            journal.write(&receipt_name(id), &old).unwrap();
        }
        fixture.run(&force_request(&fixture)).1.unwrap();
        let state = fixture.state();

        let mut action_calls = 0;
        let (receipt, result) = operation::run(
            &fixture.context,
            &fixture.paths,
            operation::Request::retryable("update", "pending-update", ""),
            &mut || {
                action_calls += 1;
                Ok(())
            },
        );
        let expected_epoch = if index == "previous" {
            state.data_epoch == 10
        } else {
            state.data_epoch > 1
        };
        let expected_prior_fence = if index == "previous" {
            "earlier-force"
        } else {
            "force-1"
        };
        replays.push((
            index,
            receipt.outcome,
            result.is_err(),
            action_calls,
            expected_epoch,
            state.superseded_by("old-fenced") == expected_prior_fence,
        ));
    }
    assert_eq!(
        replays,
        ["missing", "previous", "malformed"].map(|index| (
            index,
            "superseded".to_string(),
            true,
            0,
            true,
            true
        ))
    );
}

#[test]
fn a_staged_first_force_receipt_keeps_the_initial_epoch_on_retry() {
    let mut fixture = fixture();
    let force = force_request(&fixture);
    fixture.actions.commits.borrow_mut().push_back(false);
    let (_, result) = run(
        &fixture.context,
        &fixture.paths,
        &force,
        &mut fixture.actions,
    );
    assert!(result.unwrap_err().message.contains("disk full"));
    assert!(!fixture.paths.application_data.join("state.json").exists());

    fixture.run(&force).1.unwrap();
    assert_eq!(fixture.state().data_epoch, 1);
}
