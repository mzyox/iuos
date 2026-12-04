use std::collections::{BTreeMap, btree_map::Entry};
use std::hint::black_box;

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256, digest::Output};
use uuid::Uuid;

use crate::Ring0Error;

#[derive(Clone, Deserialize, Serialize)]
pub struct TokenBinding {
    pub approval_id: String,
    pub change_digest: String,
    pub cert_id: String,
    pub epoch: u64,
    pub expires_at_unix: i64,
}

pub struct TokenAuthority {
    secret: Vec<u8>,
    instance: Uuid,
    pub(crate) consumed: BTreeMap<String, i64>,
    pub(crate) latest_unix: i64,
}

impl TokenAuthority {
    pub fn new(secret: Option<&[u8]>) -> Result<Self, Ring0Error> {
        let secret = match secret {
            Some([]) => return Err(Ring0Error::Invalid("secret must be nonempty")),
            Some(seed) => seed.to_vec(),
            None => [*Uuid::new_v4().as_bytes(), *Uuid::new_v4().as_bytes()].concat(),
        };
        Ok(Self {
            secret,
            instance: Uuid::new_v4(),
            consumed: BTreeMap::new(),
            latest_unix: i64::MIN,
        })
    }

    pub fn mint(&mut self, binding: &TokenBinding, now: i64) -> Result<String, Ring0Error> {
        self.check_expiry(binding, now)?;
        let mac = self.mac(binding)?;
        if self.consumed.contains_key(&marker(binding)?) {
            return Err(Ring0Error::TokenReplay);
        }
        Ok(format!("{mac:x}"))
    }

    pub fn verify_and_consume(
        &mut self,
        token: &str,
        binding: &TokenBinding,
        now: i64,
    ) -> Result<(), Ring0Error> {
        self.check_expiry(binding, now)?;
        let mac = self.mac(binding)?;
        let expected = format!("{mac:x}");
        if !constant_time_eq(token.as_bytes(), expected.as_bytes()) {
            return Err(Ring0Error::InvalidToken);
        }
        match self.consumed.entry(marker(binding)?) {
            Entry::Occupied(_) => Err(Ring0Error::TokenReplay),
            Entry::Vacant(entry) => {
                entry.insert(binding.expires_at_unix);
                Ok(())
            }
        }
    }

    fn check_expiry(&mut self, binding: &TokenBinding, now: i64) -> Result<(), Ring0Error> {
        // Once an expiry is observed, a backward wall-clock adjustment cannot
        // revive the token after its replay marker has been discarded.
        if now > self.latest_unix {
            self.latest_unix = now;
            self.consumed.retain(|_, expiry| *expiry > now);
        }
        if binding.expires_at_unix <= self.latest_unix {
            return Err(Ring0Error::TokenExpired);
        }
        Ok(())
    }

    fn mac(&self, binding: &TokenBinding) -> Result<Output<Sha256>, Ring0Error> {
        let message = serde_json::to_vec(&(self.instance, binding))?;
        Ok(hmac_sha256(&self.secret, &message))
    }
}

// A replay marker identifies the logical authorization, never the bearer credential.
fn marker(binding: &TokenBinding) -> Result<String, Ring0Error> {
    Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(binding)?)))
}

pub(crate) fn hmac_sha256(key: &[u8], message: &[u8]) -> Output<Sha256> {
    const BLOCK_SIZE: usize = 64;
    let mut padded_key = [0; BLOCK_SIZE];
    if key.len() > BLOCK_SIZE {
        padded_key[..32].copy_from_slice(&Sha256::digest(key));
    } else {
        padded_key[..key.len()].copy_from_slice(key);
    }
    let mut inner = Sha256::new();
    inner.update(padded_key.map(|byte| byte ^ 0x36));
    inner.update(message);
    let mut outer = Sha256::new();
    outer.update(padded_key.map(|byte| byte ^ 0x5c));
    outer.update(inner.finalize());
    outer.finalize()
}

pub(crate) fn constant_time_eq(left: &[u8], right: &[u8]) -> bool {
    if left.len() != right.len() {
        return false;
    }
    let mut differing_bits = 0;
    for (left, right) in left.iter().zip(right) {
        differing_bits |= black_box(left ^ right);
    }
    differing_bits == 0
}

#[cfg(test)]
mod tests {
    use super::*;

    fn binding() -> TokenBinding {
        TokenBinding {
            approval_id: "approval".into(), change_digest: "digest".into(), cert_id: "cert".into(),
            epoch: 5, expires_at_unix: 60,
        }
    }

    #[test]
    fn hmac_matches_rfc_4231_vectors_for_short_and_long_keys() {
        assert_eq!(
            format!("{:x}", hmac_sha256(&[0x0b; 20], b"Hi There")),
            "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7",
        );
        assert_eq!(
            format!("{:x}", hmac_sha256(&[0xaa; 131], b"Test Using Larger Than Block-Size Key - Hash Key First")),
            "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54",
        );
    }

    #[test]
    fn verifies_binding_and_rejects_tamper_replay_and_expiry() {
        let mut authority = TokenAuthority::new(Some(b"test seed")).unwrap();
        let binding = binding();
        let token = authority.mint(&binding, 10).unwrap();
        let wrong = TokenBinding { epoch: 6, ..binding.clone() };
        assert!(matches!(authority.verify_and_consume(&token, &wrong, 10), Err(Ring0Error::InvalidToken)));
        let tampered = format!("{}{}", if token.starts_with('a') { 'b' } else { 'a' }, &token[1..]);
        assert!(matches!(authority.verify_and_consume(&tampered, &binding, 10), Err(Ring0Error::InvalidToken)));
        authority.verify_and_consume(&token, &binding, 59).unwrap();
        assert!(matches!(authority.verify_and_consume(&token, &binding, 59), Err(Ring0Error::TokenReplay)));
        assert!(matches!(authority.verify_and_consume(&token, &binding, 60), Err(Ring0Error::TokenExpired)));
        assert!(matches!(authority.verify_and_consume(&token, &binding, 59), Err(Ring0Error::TokenExpired)));
    }
}
