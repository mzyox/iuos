use std::collections::{BTreeMap, BTreeSet};
use std::time::{Duration, Instant};

use chrono::Utc;
use serde::Serialize;

use crate::Ring0Error;

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct LeaseGrant {
    pub holder_id: String,
    pub epoch: u64,
    pub resource_ids: BTreeSet<String>,
    pub expires_at_unix: Option<i64>,
}

struct ActiveLease {
    grant: LeaseGrant,
    deadline: Instant,
}

#[derive(Default)]
pub struct LeaseManager {
    pub(crate) epoch: u64,
    active: BTreeMap<u64, ActiveLease>,
}

impl LeaseManager {
    pub fn acquire(
        &mut self,
        holder_id: String,
        resource_ids: BTreeSet<String>,
        ttl_seconds: u64,
    ) -> Result<LeaseGrant, Ring0Error> {
        if holder_id.is_empty() || resource_ids.is_empty() || resource_ids.contains("") {
            return Err(Ring0Error::Invalid("holder and resource IDs are required"));
        }
        if ttl_seconds == 0 {
            return Err(Ring0Error::Invalid("lease TTL must be positive"));
        }
        let now = Instant::now();
        let deadline = now
            .checked_add(Duration::from_secs(ttl_seconds))
            .ok_or(Ring0Error::Invalid("lease TTL is too large"))?;
        let expires_at_unix = i64::try_from(ttl_seconds)
            .ok()
            .and_then(|ttl| Utc::now().timestamp().checked_add(ttl))
            .ok_or(Ring0Error::Invalid("lease TTL is too large"))?;
        self.expire(now);
        let other_holders = self.active.values().filter(|lease| {
            lease.grant.holder_id != holder_id || lease.grant.expires_at_unix.is_none()
        });
        for lease in other_holders {
            if let Some(resource) = resource_ids.intersection(&lease.grant.resource_ids).next() {
                return Err(Ring0Error::LeaseConflict(resource.clone()));
            }
        }

        let epoch = self.epoch.checked_add(1).ok_or(Ring0Error::EpochExhausted)?;
        let grant = LeaseGrant {
            holder_id,
            epoch,
            resource_ids,
            expires_at_unix: Some(expires_at_unix),
        };
        // Overlapping grants at this point belong to this holder. A new epoch
        // fences releases of any resources that move into the new grant.
        self.active.retain(|_, lease| {
            lease.grant.resource_ids.retain(|id| !grant.resource_ids.contains(id));
            !lease.grant.resource_ids.is_empty()
        });
        self.active.insert(epoch, ActiveLease { grant: grant.clone(), deadline });
        self.epoch = epoch;
        Ok(grant)
    }

    pub fn release(&mut self, holder_id: &str, epoch: u64) -> bool {
        self.expire(Instant::now());
        if self.active.get(&epoch).is_some_and(|lease| lease.grant.holder_id == holder_id) {
            self.active.remove(&epoch);
            return true;
        }
        false
    }

    pub fn ensure_holdable(&mut self, holder_id: &str, epoch: u64) -> Result<(), Ring0Error> {
        self.expire(Instant::now());
        if self.active.get(&epoch).is_some_and(|lease| lease.grant.holder_id == holder_id) {
            return Ok(());
        }
        Err(Ring0Error::Invalid("dispatch lease is no longer held"))
    }

    // A consumed decision may spend longer than its verification lease compiling or
    // rolling back. The in-process grant is then held until release or kernel exit.
    pub fn hold_for_dispatch(&mut self, holder_id: &str, epoch: u64) -> Result<(), Ring0Error> {
        self.ensure_holdable(holder_id, epoch)?;
        self.active.get_mut(&epoch).expect("checked").grant.expires_at_unix = None;
        Ok(())
    }

    pub fn status(&mut self) -> Vec<LeaseGrant> {
        self.expire(Instant::now());
        self.active.values().map(|lease| lease.grant.clone()).collect()
    }

    fn expire(&mut self, now: Instant) {
        self.active.retain(|_, lease| lease.grant.expires_at_unix.is_none() || now < lease.deadline);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ids(names: &[&str]) -> BTreeSet<String> {
        names.iter().map(|name| name.to_string()).collect()
    }

    #[test]
    fn conflict_preserves_existing_grant_and_never_acquires_a_prefix() {
        let mut leases = LeaseManager::default();
        let first = leases.acquire("one".into(), ids(&["b"]), 60).unwrap();
        assert!(matches!(
            leases.acquire("two".into(), ids(&["a", "b"]), 60),
            Err(Ring0Error::LeaseConflict(id)) if id == "b"
        ));
        assert_eq!(leases.status(), vec![first.clone()]);
        let next = leases.acquire("two".into(), ids(&["a"]), 60).unwrap();
        assert_eq!(next.epoch, first.epoch + 1);
    }

    #[test]
    fn release_checks_holder_and_epoch_after_reacquire() {
        let mut leases = LeaseManager::default();
        let first = leases.acquire("one".into(), ids(&["a", "b"]), 60).unwrap();
        let second = leases.acquire("one".into(), ids(&["b"]), 60).unwrap();
        assert!(!leases.release("two", second.epoch));
        assert!(leases.release("one", first.epoch));
        assert_eq!(leases.status(), vec![second.clone()]);
        assert!(leases.release("one", second.epoch));
        assert!(leases.status().is_empty());
    }

    #[test]
    fn active_dispatch_retains_ownership_through_deadline_until_fenced_release() {
        let mut leases = LeaseManager::default();
        let first = leases.acquire("one".into(), ids(&["a"]), 60).unwrap();
        assert!(leases.hold_for_dispatch("two", first.epoch).is_err());
        leases.hold_for_dispatch("one", first.epoch).unwrap();
        leases.expire(leases.active[&first.epoch].deadline);
        assert!(leases.acquire("two".into(), ids(&["a"]), 60).is_err());
        assert!(leases.acquire("one".into(), ids(&["a"]), 60).is_err());
        assert!(leases.release("one", first.epoch));
        assert!(leases.acquire("two".into(), ids(&["a"]), 60).is_ok());
    }

    #[test]
    fn expiry_is_exclusive_at_the_deadline_and_does_not_reuse_epochs() {
        let mut leases = LeaseManager::default();
        let first = leases.acquire("one".into(), ids(&["a"]), 60).unwrap();
        let deadline = leases.active[&first.epoch].deadline;
        leases.expire(deadline - Duration::from_millis(1));
        assert!(leases.active.contains_key(&first.epoch));
        leases.expire(deadline);
        assert!(leases.status().is_empty());
        let second = leases.acquire("two".into(), ids(&["a"]), 60).unwrap();
        assert!(second.epoch > first.epoch);
        assert!(!leases.release("one", first.epoch));
    }
}
