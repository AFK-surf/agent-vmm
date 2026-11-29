use crate::{context::core_status, error::operation_in_progress};
use agent_vmm_proto::google::rpc;
use prost::Message;
use std::{future::Future, sync::Arc};
use vmm_core::{BeginOperation, OperationReceipt, ReceiptState, RequestKey, Store};
use vmm_rpc::{Code, Status};

pub(crate) struct ReentrantFailure {
    pub status: Status,
    pub terminal: bool,
}

impl ReentrantFailure {
    pub(crate) fn terminal(status: Status) -> Self {
        Self {
            status,
            terminal: true,
        }
    }

    pub(crate) fn retryable(status: Status) -> Self {
        Self {
            status,
            terminal: false,
        }
    }
}

pub(crate) fn is_terminal_core_error(error: &vmm_core::Error) -> bool {
    matches!(
        error,
        vmm_core::Error::Invalid(_) | vmm_core::Error::Conflict("request fingerprint")
    )
}

fn encode_status(status: &Status) -> Vec<u8> {
    if status.details().is_empty() {
        rpc::Status {
            code: status.code() as i32,
            message: status.message().into(),
            details: vec![],
        }
        .encode_to_vec()
    } else {
        status.details().to_vec()
    }
}

fn decode_status(bytes: &[u8]) -> Result<Status, Status> {
    let wire = rpc::Status::decode(bytes).map_err(|_| Status::internal("invalid stored error"))?;
    Ok(Status::with_details(
        Code::from_i32(wire.code),
        wire.message,
        bytes.to_vec().into(),
    ))
}

/// `InvalidArgument` is the only deterministic error of the re-entrant image domains.
/// A release before `mutate_reentrant` stored each other error as `Failed` too.
pub(crate) fn is_non_terminal_status_bytes(bytes: &[u8]) -> bool {
    decode_status(bytes).is_ok_and(|status| status.code() != Code::InvalidArgument)
}

pub(crate) fn is_retryable_start_status(status: &Status) -> bool {
    match status.code() {
        Code::Internal | Code::Unavailable | Code::DeadlineExceeded | Code::ResourceExhausted => {
            true
        }
        Code::FailedPrecondition => {
            rpc::Status::decode(status.details())
                .ok()
                .is_some_and(|wire| {
                    wire.details.iter().any(|detail| {
                        detail.type_url == "type.googleapis.com/google.rpc.ErrorInfo"
                            && crate::details::ErrorInfo::decode(detail.value.as_slice())
                                .is_ok_and(|info| info.reason == "VM_ADMISSION_CLOSED")
                    })
                })
        }
        _ => false,
    }
}

pub(crate) fn is_retryable_start_status_bytes(bytes: &[u8]) -> bool {
    decode_status(bytes).is_ok_and(|status| is_retryable_start_status(&status))
}

pub(crate) fn is_resumable_domain_receipt(domain: &str, receipt: &OperationReceipt) -> bool {
    match receipt.state {
        ReceiptState::Retryable | ReceiptState::Interrupted => true,
        ReceiptState::Failed => {
            if domain == "runtime-start-container" {
                is_retryable_start_status_bytes(&receipt.response)
            } else {
                is_non_terminal_status_bytes(&receipt.response)
            }
        }
        _ => false,
    }
}

pub(crate) fn is_resumable_receipt(receipt: &OperationReceipt) -> bool {
    is_resumable_domain_receipt("runtime-import-image", receipt)
}

struct PanicRetryableGuard {
    store: Arc<Store>,
    scope: String,
    domain: &'static str,
    id: String,
    input: Vec<u8>,
    armed: bool,
}

impl Drop for PanicRetryableGuard {
    fn drop(&mut self) {
        if self.armed {
            let key = RequestKey {
                scope_id: &self.scope,
                domain: self.domain,
                request_id: &self.id,
            };
            let bytes = encode_status(&Status::unavailable("operation interrupted"));
            let _ = self
                .store
                .finish_operation(key, &self.input, ReceiptState::Retryable, &bytes);
        }
    }
}

/// Commit the attempt before dispatch. Receiver cancellation cannot interrupt settlement.
pub(crate) async fn mutate<R>(
    store: Arc<Store>,
    scope: String,
    domain: &'static str,
    id: String,
    input: Vec<u8>,
    action: impl Future<Output = Result<R, Status>> + Send + 'static,
) -> Result<R, Status>
where
    R: Message + Default + Send + 'static,
{
    if id.is_empty() {
        return Err(Status::invalid_argument("request_id is required"));
    }
    tokio::spawn(async move {
        let key = RequestKey {
            scope_id: &scope,
            domain,
            request_id: &id,
        };
        if let BeginOperation::Replay(old) =
            store.begin_operation(key, &input).map_err(core_status)?
        {
            return match old.state {
                ReceiptState::Succeeded => R::decode(old.response.as_slice())
                    .map_err(|_| Status::internal("invalid stored response")),
                ReceiptState::Failed | ReceiptState::Retryable => {
                    Err(decode_status(old.response.as_slice())?)
                }
                ReceiptState::Running | ReceiptState::Interrupted => Err(Status::unavailable(
                    "accepted operation has no terminal receipt",
                )),
                ReceiptState::Fenced => Err(Status::aborted("operation superseded")),
            };
        }
        let response = action.await;
        let (state, bytes) = match &response {
            Ok(result) => (ReceiptState::Succeeded, result.encode_to_vec()),
            Err(status) => (ReceiptState::Failed, encode_status(status)),
        };
        store
            .finish_operation(key, &input, state, &bytes)
            .map_err(core_status)?;
        response
    })
    .await
    .map_err(|_| Status::internal("operation task interrupted"))?
}

/// Re-entrant idempotent mutation for resumable domains (`runtime-import-image`,
/// `runtime-pull-image`, `runtime-start-container`). Preserves `Failed` only for deterministic
/// errors; records retryable failures as `Retryable` so retries resume via
/// `resume_reentrant_operation`.
pub(crate) async fn mutate_reentrant<R>(
    store: Arc<Store>,
    scope: String,
    domain: &'static str,
    stage: &'static str,
    id: String,
    input: Vec<u8>,
    action: impl Future<Output = Result<R, ReentrantFailure>> + Send + 'static,
) -> Result<R, Status>
where
    R: Message + Default + Send + 'static,
{
    mutate_reentrant_with_context(store, scope, domain, stage, id, input, move |_| action).await
}

pub(crate) async fn mutate_reentrant_with_context<R, F, Fut>(
    store: Arc<Store>,
    scope: String,
    domain: &'static str,
    stage: &'static str,
    id: String,
    input: Vec<u8>,
    action: F,
) -> Result<R, Status>
where
    R: Message + Default + Send + 'static,
    F: FnOnce(bool) -> Fut + Send + 'static,
    Fut: Future<Output = Result<R, ReentrantFailure>> + Send + 'static,
{
    if id.is_empty() {
        return Err(Status::invalid_argument("request_id is required"));
    }
    tokio::spawn(async move {
        let key = RequestKey {
            scope_id: &scope,
            domain,
            request_id: &id,
        };
        let mut resumed = false;
        match store.begin_operation(key, &input).map_err(core_status)? {
            BeginOperation::Accepted => {}
            BeginOperation::Replay(old) => match old.state {
                ReceiptState::Succeeded => {
                    return R::decode(old.response.as_slice())
                        .map_err(|_| Status::internal("invalid stored response"));
                }
                ReceiptState::Failed if !is_resumable_domain_receipt(domain, &old) => {
                    return Err(decode_status(old.response.as_slice())?);
                }
                ReceiptState::Running => {
                    return Err(operation_in_progress(stage));
                }
                ReceiptState::Failed | ReceiptState::Retryable | ReceiptState::Interrupted => {
                    match store.resume_reentrant_operation(key, &input) {
                        Ok(()) => {
                            resumed = true;
                        }
                        Err(vmm_core::Error::Conflict("operation cannot be resumed")) => {
                            return Err(operation_in_progress(stage));
                        }
                        Err(err) => return Err(core_status(err)),
                    }
                }
                ReceiptState::Fenced => {
                    return Err(Status::aborted("operation superseded"));
                }
            },
        }
        let mut guard = PanicRetryableGuard {
            store: store.clone(),
            scope: scope.clone(),
            domain,
            id: id.clone(),
            input: input.clone(),
            armed: true,
        };
        let response = action(resumed).await;
        guard.armed = false;
        let (state, bytes, result) = match response {
            Ok(val) => {
                let encoded = val.encode_to_vec();
                (ReceiptState::Succeeded, encoded, Ok(val))
            }
            Err(failure) => {
                let state = if failure.terminal {
                    ReceiptState::Failed
                } else {
                    ReceiptState::Retryable
                };
                let encoded = encode_status(&failure.status);
                (state, encoded, Err(failure.status))
            }
        };
        store
            .finish_operation(key, &input, state, &bytes)
            .map_err(core_status)?;
        result
    })
    .await
    .map_err(|_| Status::unavailable("operation task interrupted"))?
}
