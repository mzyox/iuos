//! Native state seals and delayed replies. The SQLite owner acknowledges only after FULL commit.
use std::collections::BTreeMap;
use chrono::Utc;
use serde::{Deserialize, Serialize};
use serde_json::{Value, to_value};
use crate::{Request, Ring0Error, Ring0Kernel};
use crate::token::{constant_time_eq, hmac_sha256};

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    version: u8,
    serial: u64,
    epoch: u64,
    latest_unix: i64,
    consumed: BTreeMap<String, i64>,
    seq: u64,
    head: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Seal {
    body: Snapshot,
    mac: String,
}

#[derive(Default)]
pub(crate) struct Authority {
    key: Vec<u8>,
    serial: u64,
    pending: Option<(String, Result<Value, Ring0Error>)>,
}

fn tag(key: &[u8], body: &Snapshot) -> Result<String, Ring0Error> {
    let bytes = serde_json::to_vec(&("iuos.ring0.state.v1", body))?;
    Ok(format!("{:x}", hmac_sha256(key, &bytes)))
}

impl Ring0Kernel {
    fn head(&self) -> (u64, String) {
        self.audit.list(Some(1)).last().map(|r| (r.seq, r.entry_hash.clone())).unwrap_or_default()
    }

    fn restore(&mut self, key: Vec<u8>, state: Option<Seal>) -> Result<(), Ring0Error> {
        if key.len() != 32 || !self.durable.key.is_empty() || self.leases.epoch != 0
            || self.tokens.latest_unix != i64::MIN {
            return Err(Ring0Error::Invalid("state requires an unused authority and 32-byte key"));
        }
        if let Some(Seal { body, mac }) = state {
            if body.version != 1 || !constant_time_eq(mac.as_bytes(), tag(&key, &body)?.as_bytes())
                || self.head() != (body.seq, body.head) {
                return Err(Ring0Error::Invalid("invalid Ring-0 seal or audit head"));
            }
            self.durable.serial = body.serial;
            self.leases.epoch = body.epoch;
            self.tokens.latest_unix = body.latest_unix;
            self.tokens.consumed = body.consumed;
        }
        self.durable.key = key;
        Ok(())
    }

    fn stage(&mut self, result: Result<Value, Ring0Error>) -> Result<Value, Ring0Error> {
        let (seq, head) = self.head();
        let serial = self.durable.serial.checked_add(1).ok_or(Ring0Error::EpochExhausted)?;
        let body = Snapshot { version: 1, serial, seq, head, epoch: self.leases.epoch,
            latest_unix: self.tokens.latest_unix, consumed: self.tokens.consumed.clone() };
        let mac = tag(&self.durable.key, &body)?;
        self.durable.serial = serial;
        self.durable.pending = Some((mac.clone(), result));
        Ok(to_value(Seal { body, mac })?)
    }

    fn observe(&mut self, now: i64) -> Result<(), Ring0Error> {
        if now < self.tokens.latest_unix {
            return Err(Ring0Error::Invalid("Ring-0 clock moved backwards"));
        }
        self.tokens.latest_unix = now;
        self.tokens.consumed.retain(|_, expiry| *expiry > now);
        Ok(())
    }

    pub(crate) fn dispatch(&mut self, request: Request) -> Result<Value, Ring0Error> {
        if let Request::Ack { mac } = request {
            if self.durable.pending.as_ref().is_some_and(|(expected, _)| expected == &mac) {
                return self.durable.pending.take().expect("checked").1;
            }
            return Err(Ring0Error::Invalid("invalid durable acknowledgement"));
        }
        if self.durable.pending.is_some() {
            return Err(Ring0Error::Invalid("pending durable acknowledgement"));
        }
        if let Request::Bind { key, state } = request {
            self.restore(key, state)?;
            self.observe(Utc::now().timestamp())?;
            return self.stage(Ok(true.into()));
        }
        if self.durable.key.is_empty() {
            return self.execute(request);
        }
        match request {
            Request::Append { .. } => Err(Ring0Error::Invalid("use atomic audit commit")),
            Request::Acquire { .. } | Request::Mint { .. } | Request::VerifyAndConsume { .. }
            | Request::Extend { .. } => {
                self.observe(Utc::now().timestamp())?;
                let result = self.execute(request);
                self.stage(result)
            }
            _ => self.execute(request),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bind(kernel: &mut Ring0Kernel, state: Option<Seal>) -> Value {
        let seal = kernel.dispatch(Request::Bind { key: vec![9; 32], state }).unwrap();
        let ack = Request::Ack { mac: seal["mac"].as_str().unwrap().into() };
        assert_eq!(kernel.dispatch(ack).unwrap(), true);
        seal
    }

    #[test]
    fn no_grant_before_commit_and_restart_never_restores_active_lease() {
        let mut service = Ring0Kernel::new(None).unwrap();
        let initial = bind(&mut service, None);
        let acquire = || Request::Acquire {
            holder_id: "owner".into(), resource_ids: ["cell".into()].into(), ttl_seconds: 60,
        };
        let next = service.dispatch(acquire()).unwrap();
        assert!(next.get("holder_id").is_none());
        assert!(service.dispatch(Request::LeaseStatus).is_err());
        assert!(service.dispatch(Request::Ack { mac: initial["mac"].as_str().unwrap().into() }).is_err());
        let ack = Request::Ack { mac: next["mac"].as_str().unwrap().into() };
        assert_eq!(service.dispatch(ack).unwrap()["epoch"], 1);
        let mut other = Ring0Kernel::new(None).unwrap();
        bind(&mut other, Some(serde_json::from_value(next).unwrap()));
        assert!(other.leases.status().is_empty());
        assert_eq!(other.dispatch(acquire()).unwrap()["body"]["epoch"], 2);
    }

    #[test]
    fn cleanup_at_expiry_cannot_be_reversed_and_seals_reject_edits() {
        let mut service = Ring0Kernel::new(None).unwrap();
        let mut seal = bind(&mut service, None);
        let now = service.tokens.latest_unix;
        service.tokens.consumed.insert("marker".into(), now + 10);
        service.observe(now + 10).unwrap();
        assert!(service.tokens.consumed.is_empty());
        assert!(service.observe(now).is_err());
        seal["body"]["epoch"] = 2.into();
        let mut other = Ring0Kernel::new(None).unwrap();
        let state = Some(serde_json::from_value(seal).unwrap());
        assert!(other.dispatch(Request::Bind { key: vec![9; 32], state }).is_err());
    }
}
