//! In-process lease, approval token, and audit services.

pub mod audit;
mod durable;
pub mod ffi;
pub mod lease;
pub mod token;

use std::collections::BTreeSet;

use chrono::Utc;
use serde::Deserialize;
use serde_json::{Value, json, to_value};
use thiserror::Error;

use audit::{AuditEntry, AuditLog};
use lease::LeaseManager;
use token::{TokenAuthority, TokenBinding};

#[derive(Debug, Error)]
pub enum Ring0Error {
    #[error("{0}")]
    Invalid(&'static str),
    #[error("lease conflict for resource {0}")]
    LeaseConflict(String),
    #[error("lease epochs exhausted")]
    EpochExhausted,
    #[error("invalid approval token")]
    InvalidToken,
    #[error("approval token expired")]
    TokenExpired,
    #[error("approval token replay")]
    TokenReplay,
    #[error("JSON error: {0}")]
    Json(#[from] serde_json::Error),
}

#[derive(Deserialize)]
#[serde(tag = "op")]
enum Request {
    #[serde(rename = "state.bind")]
    Bind { key: Vec<u8>, state: Option<durable::Seal> },
    #[serde(rename = "state.ack")]
    Ack { mac: String },
    #[serde(rename = "lease.acquire")]
    Acquire { holder_id: String, resource_ids: BTreeSet<String>, ttl_seconds: u64 },
    #[serde(rename = "lease.release")]
    Release { holder_id: String, epoch: u64 },
    #[serde(rename = "lease.status")]
    LeaseStatus,
    #[serde(rename = "token.mint")]
    Mint { #[serde(flatten)] binding: TokenBinding },
    #[serde(rename = "token.verify_and_consume")]
    VerifyAndConsume { token: String, lease_epoch: Option<u64>, #[serde(flatten)] binding: TokenBinding },
    #[serde(rename = "audit.append")]
    Append { actor: String, action: String, subject_id: String, payload_digest: String },
    #[serde(rename = "audit.prepare")]
    Prepare { actor: String, action: String, subject_id: String, payload_digest: String },
    #[serde(rename = "audit.extend")]
    Extend { entries: Vec<AuditEntry> },
    #[serde(rename = "audit.list")]
    List { limit: Option<usize> },
    #[serde(rename = "audit.verify_chain")]
    VerifyChain,
}

pub struct Ring0Kernel {
    durable: durable::Authority,
    leases: LeaseManager,
    tokens: TokenAuthority,
    audit: AuditLog,
}

impl Ring0Kernel {
    pub fn new(secret: Option<&[u8]>) -> Result<Self, Ring0Error> {
        Ok(Self {
            durable: durable::Authority::default(),
            leases: LeaseManager::default(),
            tokens: TokenAuthority::new(secret)?,
            audit: AuditLog::default(),
        })
    }

    pub fn dispatch_json(&mut self, req_json: &str) -> String {
        let result = serde_json::from_str(req_json).map_err(Ring0Error::from)
            .and_then(|request| self.dispatch(request));
        match result {
            Ok(value) => json!({"ok": true, "result": value}).to_string(),
            Err(error) => error_json(&error.to_string()),
        }
    }

    fn execute(&mut self, request: Request) -> Result<Value, Ring0Error> {
        let value = match request {
            Request::Bind { .. } | Request::Ack { .. } => return Err(Ring0Error::Invalid("invalid state operation")),
            Request::Acquire { holder_id, resource_ids, ttl_seconds } => {
                to_value(self.leases.acquire(holder_id, resource_ids, ttl_seconds)?)?
            }
            Request::Release { holder_id, epoch } => self.leases.release(&holder_id, epoch).into(),
            Request::LeaseStatus => to_value(self.leases.status())?,
            Request::Mint { binding } => self.tokens.mint(&binding, Utc::now().timestamp())?.into(),
            Request::VerifyAndConsume { token, binding, lease_epoch } => {
                if let Some(epoch) = lease_epoch {
                    self.leases.ensure_holdable(&binding.approval_id, epoch)?;
                }
                self.tokens.verify_and_consume(&token, &binding, Utc::now().timestamp())?;
                if let Some(epoch) = lease_epoch {
                    self.leases.hold_for_dispatch(&binding.approval_id, epoch)?;
                }
                true.into()
            }
            Request::Append { actor, action, subject_id, payload_digest } => {
                to_value(self.audit.append(actor, action, subject_id, payload_digest)?)?
            }
            Request::List { limit } => to_value(self.audit.list(limit))?,
            Request::Prepare { actor, action, subject_id, payload_digest } => {
                to_value(self.audit.prepare(actor, action, subject_id, payload_digest)?)?
            }
            Request::Extend { entries } => {
                self.audit.extend(entries)?;
                true.into()
            }
            Request::VerifyChain => self.audit.verify_chain().into(),
        };
        Ok(value)
    }
}

fn error_json(message: &str) -> String {
    json!({"ok": false, "error": message}).to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn failed_lease_hold_does_not_consume_approval_token() {
        let mut kernel = Ring0Kernel::new(Some(b"test-secret")).unwrap();
        let expires = Utc::now().timestamp() + 120;
        let mint_req = json!({
            "op": "token.mint", "approval_id": "ap-1", "change_digest": "dg",
            "cert_id": "cert-1", "epoch": 0, "expires_at_unix": expires,
        });
        let mint_res: Value = serde_json::from_str(&kernel.dispatch_json(&mint_req.to_string())).unwrap();
        let token = mint_res["result"].as_str().unwrap().to_string();

        let bad_verify = json!({
            "op": "token.verify_and_consume", "token": token, "approval_id": "ap-1",
            "change_digest": "dg", "cert_id": "cert-1", "epoch": 0,
            "expires_at_unix": expires, "lease_epoch": 999,
        });
        let bad_res: Value = serde_json::from_str(&kernel.dispatch_json(&bad_verify.to_string())).unwrap();
        assert_eq!(bad_res["ok"], false);

        let lease_req = json!({"op": "lease.acquire", "holder_id": "ap-1", "resource_ids": ["M1"], "ttl_seconds": 60});
        let lease_res: Value = serde_json::from_str(&kernel.dispatch_json(&lease_req.to_string())).unwrap();
        let epoch = lease_res["result"]["epoch"].as_u64().unwrap();

        let ok_verify = json!({
            "op": "token.verify_and_consume", "token": token, "approval_id": "ap-1",
            "change_digest": "dg", "cert_id": "cert-1", "epoch": 0,
            "expires_at_unix": expires, "lease_epoch": epoch,
        });
        let ok_res: Value = serde_json::from_str(&kernel.dispatch_json(&ok_verify.to_string())).unwrap();
        assert_eq!(ok_res["ok"], true);
    }
}
