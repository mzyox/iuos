use chrono::{SecondsFormat, Utc};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::Ring0Error;

const GENESIS: &str = "0000000000000000000000000000000000000000000000000000000000000000";

#[derive(Debug, Deserialize, Serialize)]
pub struct AuditEntry {
    pub seq: u64,
    pub timestamp: String,
    pub actor: String,
    pub action: String,
    pub subject_id: String,
    pub payload_digest: String,
    pub prev_hash: String,
    pub entry_hash: String,
}

impl AuditEntry {
    fn calculate_hash(&self) -> Result<String, serde_json::Error> {
        let fields = (
            self.seq,
            &self.timestamp,
            &self.actor,
            &self.action,
            &self.subject_id,
            &self.payload_digest,
            &self.prev_hash,
        );
        Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(&fields)?)))
    }
}

#[derive(Default)]
pub struct AuditLog {
    entries: Vec<AuditEntry>,
}

impl AuditLog {
    pub fn prepare(
        &self,
        actor: String,
        action: String,
        subject_id: String,
        payload_digest: String,
    ) -> Result<AuditEntry, Ring0Error> {
        let index = self.entries.len();
        let prev_hash = self.entries.last().map_or(GENESIS, |entry| &entry.entry_hash);
        let mut entry = AuditEntry {
            seq: index as u64 + 1,
            timestamp: Utc::now().to_rfc3339_opts(SecondsFormat::Nanos, true),
            actor,
            action,
            subject_id,
            payload_digest,
            prev_hash: prev_hash.into(),
            entry_hash: String::new(),
        };
        entry.entry_hash = entry.calculate_hash()?;
        Ok(entry)
    }

    pub fn append(
        &mut self, actor: String, action: String, subject_id: String, payload_digest: String,
    ) -> Result<&AuditEntry, Ring0Error> {
        let index = self.entries.len();
        let entry = self.prepare(actor, action, subject_id, payload_digest)?;
        self.entries.push(entry);
        Ok(&self.entries[index])
    }

    pub fn extend(&mut self, entries: Vec<AuditEntry>) -> Result<(), Ring0Error> {
        let previous = self.entries.last().map_or(GENESIS, |entry| &entry.entry_hash);
        if !Self::valid_suffix(&entries, self.entries.len(), previous) {
            return Err(Ring0Error::Invalid("invalid persisted audit chain"));
        }
        self.entries.extend(entries);
        Ok(())
    }

    pub fn list(&self, limit: Option<usize>) -> &[AuditEntry] {
        let count = self.entries.len();
        &self.entries[count.saturating_sub(limit.unwrap_or(count))..]
    }

    pub fn verify_chain(&self) -> bool {
        Self::valid_suffix(&self.entries, 0, GENESIS)
    }

    fn valid_suffix<'a>(entries: &'a [AuditEntry], offset: usize, mut previous: &'a str) -> bool {
        for (index, entry) in entries.iter().enumerate() {
            if entry.seq != (offset + index) as u64 + 1
                || entry.prev_hash != previous
                || !entry.calculate_hash().is_ok_and(|hash| hash == entry.entry_hash)
            {
                return false;
            }
            previous = &entry.entry_hash;
        }
        true
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn verifies_chain_and_detects_a_modified_entry() {
        let mut log = AuditLog::default();
        assert!(log.verify_chain());
        for action in ["stage", "approve", "commit"] {
            log.append("actor".into(), action.into(), "subject".into(), "digest".into()).unwrap();
        }
        assert_eq!(log.list(None)[0].prev_hash, GENESIS);
        assert_eq!(log.list(Some(1))[0].seq, 3);
        assert!(log.list(Some(0)).is_empty());
        assert!(log.verify_chain());
        log.entries[1].payload_digest = "modified".into();
        assert!(!log.verify_chain());
        log.entries[1].entry_hash = log.entries[1].calculate_hash().unwrap();
        assert!(!log.verify_chain());
    }
}
