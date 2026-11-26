use x25519_dalek::{PublicKey as X25519PublicKey, StaticSecret as X25519Secret};
use zeroize::{Zeroize, ZeroizeOnDrop};

use crate::{
    csprng::EntropyPool,
    kdf::{ct_eq, hkdf_sha256, hmac_sha256_chunks},
    pairing::PairingOutcome,
    CryptoError,
};

pub const MAX_SKIP: usize = 32;
pub const TAG_LOOKAHEAD: u32 = 32;
/// 10*32 + 3*4 + 4 + (1 + 4 + 8 + 32 + 32) * MAX_SKIP = 336 + 77 * 32 = 2800 bytes
pub const RATCHET_SERIALIZED_LEN: usize = 32 * 10 + 4 * 3 + 4 + (1 + 4 + 8 + 32 + 32) * MAX_SKIP;

#[derive(Clone, Zeroize, ZeroizeOnDrop)]
pub struct MessageKey(pub [u8; 32]);

#[derive(Clone, Zeroize, ZeroizeOnDrop)]
pub struct SkippedEntry {
    pub used: bool,
    pub n: u32,
    pub tag: [u8; 8],
    pub hk: [u8; 32],
    pub mk: [u8; 32],
}

impl Default for SkippedEntry {
    fn default() -> Self {
        Self {
            used: false,
            n: 0,
            tag: [0u8; 8],
            hk: [0u8; 32],
            mk: [0u8; 32],
        }
    }
}

/// Signal-style Header-Encrypted Double Ratchet state (fixed capacity, zero heap).
#[derive(Clone, Zeroize, ZeroizeOnDrop)]
pub struct RatchetState {
    rk: [u8; 32],
    dh_self_priv: [u8; 32],
    dh_self_pub: [u8; 32],
    dh_remote: [u8; 32],
    cks: [u8; 32],
    ckr: [u8; 32],
    has_cks: bool,
    has_ckr: bool,
    hks: [u8; 32],
    hkr: [u8; 32],
    nhks: [u8; 32],
    nhkr: [u8; 32],
    ns: u32,
    nr: u32,
    pn: u32,
    needs_dh_step: bool,
    skipped: [SkippedEntry; MAX_SKIP],
    skipped_cursor: u8,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TagMatch {
    Skipped { slot: usize, n: u32 },
    CurrentChain { n: u32 },
    NextHeaderStep { n: u32 },
}

#[derive(Clone, Zeroize, ZeroizeOnDrop)]
pub struct OutgoingCryptoPlan {
    pub routing_tag: [u8; 8],
    pub header_key: [u8; 32],
    pub dh_pub: [u8; 32],
    pub pn: u32,
    pub n: u32,
    pub mk: MessageKey,
}

#[derive(Clone, Zeroize, ZeroizeOnDrop)]
pub struct IncomingDecryptPlan {
    #[zeroize(skip)]
    pub tag_match: TagMatch,
    pub header_key: [u8; 32],
}

impl RatchetState {
    /// Initializes a Double Ratchet session from a verified hybrid pairing ceremony.
    pub fn from_pairing(outcome: &PairingOutcome) -> Result<Self, CryptoError> {
        let dh_self_secret = X25519Secret::from(outcome.initial_dh_priv);
        let dh_self_pub = X25519PublicKey::from(&dh_self_secret).to_bytes();

        let mut state = Self {
            rk: outcome.root_key_0,
            dh_self_priv: outcome.initial_dh_priv,
            dh_self_pub,
            dh_remote: outcome.initial_dh_remote,
            cks: [0u8; 32],
            ckr: [0u8; 32],
            has_cks: false,
            has_ckr: false,
            hks: outcome.hk_send,
            hkr: outcome.hk_recv,
            nhks: outcome.nhk_send,
            nhkr: outcome.nhk_recv,
            ns: 0,
            nr: 0,
            pn: 0,
            needs_dh_step: false,
            skipped: core::array::from_fn(|_| SkippedEntry::default()),
            skipped_cursor: 0,
        };

        if outcome.is_initiator {
            // Initiator establishes initial sending chain immediately.
            let dh_out = x25519_dh(&state.dh_self_priv, &state.dh_remote)?;
            let (rk_new, cks_new, nhks_new) = kdf_rk(&state.rk, &dh_out)?;
            state.rk = rk_new;
            state.cks = cks_new;
            state.has_cks = true;
            state.nhks = nhks_new;
        } else {
            // Responder matches initiator's initial sending chain as its receiving chain.
            let dh_out = x25519_dh(&state.dh_self_priv, &state.dh_remote)?;
            let (rk_new, ckr_new, nhkr_new) = kdf_rk(&state.rk, &dh_out)?;
            state.rk = rk_new;
            state.ckr = ckr_new;
            state.has_ckr = true;
            state.nhkr = nhkr_new;
            state.needs_dh_step = true;
        }

        Ok(state)
    }

    /// Computes the per-packet one-time 8-byte routing tag from `(hk, n)`.
    pub fn compute_routing_tag(hk: &[u8; 32], n: u32) -> Result<[u8; 8], CryptoError> {
        let mac = hmac_sha256_chunks(hk, &[b"AEGIS-TAG", &n.to_be_bytes()])?;
        let mut tag = [0u8; 8];
        tag.copy_from_slice(&mac[..8]);
        Ok(tag)
    }

    /// Advances the sending ratchet (performing a fresh X25519 DH step if we received a peer reply)
    /// and yields a one-time `MessageKey` + header key + routing tag.
    pub fn ratchet_encrypt_step(
        &mut self,
        rng: &mut EntropyPool,
    ) -> Result<OutgoingCryptoPlan, CryptoError> {
        if self.needs_dh_step || !self.has_cks {
            let mut next_priv = [0u8; 32];
            rng.fill_bytes_checked(&mut next_priv)?;
            let next_secret = X25519Secret::from(next_priv);
            let next_pub = X25519PublicKey::from(&next_secret).to_bytes();

            let dh_out = x25519_dh(&next_priv, &self.dh_remote)?;
            let (rk_new, cks_new, nhks_new) = kdf_rk(&self.rk, &dh_out)?;

            self.pn = self.ns;
            self.ns = 0;
            self.hks = self.nhks;
            self.nhks = nhks_new;
            self.rk = rk_new;
            self.cks = cks_new;
            self.has_cks = true;
            self.dh_self_priv.zeroize();
            self.dh_self_priv = next_priv;
            self.dh_self_pub = next_pub;
            self.needs_dh_step = false;
            next_priv.zeroize();
        }

        let n = self.ns;
        let (ck_next, mk) = kdf_ck(&self.cks)?;
        self.cks = ck_next;
        self.ns = self.ns.checked_add(1).ok_or(CryptoError::KdfFailed)?;

        let routing_tag = Self::compute_routing_tag(&self.hks, n)?;
        Ok(OutgoingCryptoPlan {
            routing_tag,
            header_key: self.hks,
            dh_pub: self.dh_self_pub,
            pn: self.pn,
            n,
            mk,
        })
    }

    /// O(1)-bounded tag lookahead against skipped keys, current `hkr`, and `nhkr`.
    pub fn match_routing_tag(&self, tag: &[u8; 8]) -> Result<Option<IncomingDecryptPlan>, CryptoError> {
        for (slot, entry) in self.skipped.iter().enumerate() {
            if entry.used && ct_eq(&entry.tag, tag) {
                return Ok(Some(IncomingDecryptPlan {
                    tag_match: TagMatch::Skipped {
                        slot,
                        n: entry.n,
                    },
                    header_key: entry.hk,
                }));
            }
        }
        if self.has_ckr {
            for offset in 0..TAG_LOOKAHEAD {
                let candidate_n = match self.nr.checked_add(offset) {
                    Some(v) => v,
                    None => break,
                };
                let candidate_tag = Self::compute_routing_tag(&self.hkr, candidate_n)?;
                if ct_eq(&candidate_tag, tag) {
                    return Ok(Some(IncomingDecryptPlan {
                        tag_match: TagMatch::CurrentChain { n: candidate_n },
                        header_key: self.hkr,
                    }));
                }
            }
        }
        for n in 0..TAG_LOOKAHEAD {
            let candidate_tag = Self::compute_routing_tag(&self.nhkr, n)?;
            if ct_eq(&candidate_tag, tag) {
                return Ok(Some(IncomingDecryptPlan {
                    tag_match: TagMatch::NextHeaderStep { n },
                    header_key: self.nhkr,
                }));
            }
        }
        Ok(None)
    }

    /// Derives the one-time `MessageKey` for a matched candidate WITHOUT mutating `self` until
    /// `commit_incoming` is called after AEAD verification succeeds!
    pub fn derive_incoming_mk(
        &self,
        plan: &IncomingDecryptPlan,
        peer_dh_pub: &[u8; 32],
        pn: u32,
        n: u32,
    ) -> Result<MessageKey, CryptoError> {
        match plan.tag_match {
            TagMatch::Skipped { slot, n: expected_n } => {
                if n != expected_n {
                    return Err(CryptoError::ReplayOrUnknownTag);
                }
                let entry = self.skipped.get(slot).ok_or(CryptoError::ReplayOrUnknownTag)?;
                if !entry.used {
                    return Err(CryptoError::ReplayOrUnknownTag);
                }
                Ok(MessageKey(entry.mk))
            }
            TagMatch::CurrentChain { n: matched_n } => {
                if n != matched_n || n < self.nr {
                    return Err(CryptoError::ReplayOrUnknownTag);
                }
                let steps = n - self.nr;
                if steps as usize > MAX_SKIP {
                    return Err(CryptoError::TooManySkippedMessages);
                }
                let mut ck = self.ckr;
                for _ in 0..steps {
                    let (next_ck, _skip_mk) = kdf_ck(&ck)?;
                    ck = next_ck;
                }
                let (_next_ck, mk) = kdf_ck(&ck)?;
                ck.zeroize();
                Ok(mk)
            }
            TagMatch::NextHeaderStep { n: matched_n } => {
                if n != matched_n {
                    return Err(CryptoError::ReplayOrUnknownTag);
                }
                if pn < self.nr || (pn - self.nr) as usize > MAX_SKIP || (n as usize) > MAX_SKIP {
                    return Err(CryptoError::TooManySkippedMessages);
                }
                let dh_out = x25519_dh(&self.dh_self_priv, peer_dh_pub)?;
                let (_rk_new, mut ck_new, _nhkr_new) = kdf_rk(&self.rk, &dh_out)?;
                for _ in 0..n {
                    let (next_ck, _skip_mk) = kdf_ck(&ck_new)?;
                    ck_new = next_ck;
                }
                let (_next_ck, mk) = kdf_ck(&ck_new)?;
                ck_new.zeroize();
                Ok(mk)
            }
        }
    }

    /// Commits ratchet state advancement ONLY after both header and body AEAD tags succeeded.
    /// Stores any skipped message keys in the bounded ring and zeroizes consumed keys immediately.
    pub fn commit_incoming(
        &mut self,
        plan: &IncomingDecryptPlan,
        peer_dh_pub: &[u8; 32],
        pn: u32,
        n: u32,
    ) -> Result<(), CryptoError> {
        match plan.tag_match {
            TagMatch::Skipped { slot, .. } => {
                if let Some(entry) = self.skipped.get_mut(slot) {
                    entry.used = false;
                    entry.n = 0;
                    entry.tag.zeroize();
                    entry.hk.zeroize();
                    entry.mk.zeroize();
                }
                Ok(())
            }
            TagMatch::CurrentChain { .. } => {
                self.skip_message_keys(n)?;
                let (next_ck, _consumed_mk) = kdf_ck(&self.ckr)?;
                self.ckr = next_ck;
                self.nr = n.checked_add(1).ok_or(CryptoError::KdfFailed)?;
                Ok(())
            }
            TagMatch::NextHeaderStep { .. } => {
                if self.has_ckr {
                    self.skip_message_keys(pn)?;
                }
                let dh_out = x25519_dh(&self.dh_self_priv, peer_dh_pub)?;
                let (rk_new, ckr_new, nhkr_new) = kdf_rk(&self.rk, &dh_out)?;
                self.rk = rk_new;
                self.hkr = self.nhkr;
                self.nhkr = nhkr_new;
                self.dh_remote = *peer_dh_pub;
                self.ckr = ckr_new;
                self.has_ckr = true;
                self.nr = 0;
                self.needs_dh_step = true;

                self.skip_message_keys(n)?;
                let (next_ck, _consumed_mk) = kdf_ck(&self.ckr)?;
                self.ckr = next_ck;
                self.nr = n.checked_add(1).ok_or(CryptoError::KdfFailed)?;
                Ok(())
            }
        }
    }

    fn skip_message_keys(&mut self, until: u32) -> Result<(), CryptoError> {
        if until < self.nr {
            return Err(CryptoError::ReplayOrUnknownTag);
        }
        if (until - self.nr) as usize > MAX_SKIP {
            return Err(CryptoError::TooManySkippedMessages);
        }
        while self.nr < until {
            let tag = Self::compute_routing_tag(&self.hkr, self.nr)?;
            let (next_ck, mk) = kdf_ck(&self.ckr)?;
            self.ckr = next_ck;
            let idx = (self.skipped_cursor as usize) % MAX_SKIP;
            self.skipped[idx].zeroize();
            self.skipped[idx] = SkippedEntry {
                used: true,
                n: self.nr,
                tag,
                hk: self.hkr,
                mk: mk.0,
            };
            self.skipped_cursor = ((idx + 1) % MAX_SKIP) as u8;
            self.nr += 1;
        }
        Ok(())
    }

    /// Canonical fixed-size serialization for encrypted storage inside `aegis-vault`.
    pub fn to_bytes(&self) -> [u8; RATCHET_SERIALIZED_LEN] {
        let mut out = [0u8; RATCHET_SERIALIZED_LEN];
        let mut pos = 0;
        let mut write = |src: &[u8]| {
            out[pos..pos + src.len()].copy_from_slice(src);
            pos += src.len();
        };
        write(&self.rk);
        write(&self.dh_self_priv);
        write(&self.dh_self_pub);
        write(&self.dh_remote);
        write(&self.cks);
        write(&self.ckr);
        write(&self.hks);
        write(&self.hkr);
        write(&self.nhks);
        write(&self.nhkr);
        write(&self.ns.to_be_bytes());
        write(&self.nr.to_be_bytes());
        write(&self.pn.to_be_bytes());
        write(&[
            self.has_cks as u8,
            self.has_ckr as u8,
            self.needs_dh_step as u8,
            self.skipped_cursor,
        ]);
        for entry in &self.skipped {
            write(&[entry.used as u8]);
            write(&entry.n.to_be_bytes());
            write(&entry.tag);
            write(&entry.hk);
            write(&entry.mk);
        }
        debug_assert_eq!(pos, RATCHET_SERIALIZED_LEN);
        out
    }

    pub fn from_bytes(raw: &[u8]) -> Result<Self, CryptoError> {
        if raw.len() != RATCHET_SERIALIZED_LEN {
            return Err(CryptoError::InvalidFormat);
        }
        fn read32(raw: &[u8], pos: &mut usize) -> [u8; 32] {
            let mut a = [0u8; 32];
            a.copy_from_slice(&raw[*pos..*pos + 32]);
            *pos += 32;
            a
        }
        fn read_u32(raw: &[u8], pos: &mut usize) -> u32 {
            let v = u32::from_be_bytes(raw[*pos..*pos + 4].try_into().unwrap());
            *pos += 4;
            v
        }
        let mut pos = 0;
        let rk = read32(raw, &mut pos);
        let dh_self_priv = read32(raw, &mut pos);
        let dh_self_pub = read32(raw, &mut pos);
        let dh_remote = read32(raw, &mut pos);
        let cks = read32(raw, &mut pos);
        let ckr = read32(raw, &mut pos);
        let hks = read32(raw, &mut pos);
        let hkr = read32(raw, &mut pos);
        let nhks = read32(raw, &mut pos);
        let nhkr = read32(raw, &mut pos);
        let ns = read_u32(raw, &mut pos);
        let nr = read_u32(raw, &mut pos);
        let pn = read_u32(raw, &mut pos);
        let has_cks = raw[pos] != 0;
        let has_ckr = raw[pos + 1] != 0;
        let needs_dh_step = raw[pos + 2] != 0;
        let skipped_cursor = raw[pos + 3] % (MAX_SKIP as u8);
        pos += 4;
        let mut skipped: [SkippedEntry; MAX_SKIP] = core::array::from_fn(|_| SkippedEntry::default());
        for entry in &mut skipped {
            entry.used = raw[pos] != 0;
            pos += 1;
            entry.n = u32::from_be_bytes(raw[pos..pos + 4].try_into().unwrap());
            pos += 4;
            entry.tag.copy_from_slice(&raw[pos..pos + 8]);
            pos += 8;
            entry.hk.copy_from_slice(&raw[pos..pos + 32]);
            pos += 32;
            entry.mk.copy_from_slice(&raw[pos..pos + 32]);
            pos += 32;
        }
        debug_assert_eq!(pos, RATCHET_SERIALIZED_LEN);
        Ok(Self {
            rk,
            dh_self_priv,
            dh_self_pub,
            dh_remote,
            cks,
            ckr,
            has_cks,
            has_ckr,
            hks,
            hkr,
            nhks,
            nhkr,
            ns,
            nr,
            pn,
            needs_dh_step,
            skipped,
            skipped_cursor,
        })
    }

    pub fn ns(&self) -> u32 {
        self.ns
    }

    pub fn nr(&self) -> u32 {
        self.nr
    }
}

fn x25519_dh(priv_bytes: &[u8; 32], pub_bytes: &[u8; 32]) -> Result<[u8; 32], CryptoError> {
    let secret = X25519Secret::from(*priv_bytes);
    let public = X25519PublicKey::from(*pub_bytes);
    let ss = secret.diffie_hellman(&public);
    let out = *ss.as_bytes();
    if out.iter().all(|&b| b == 0) {
        return Err(CryptoError::NonContributorySharedSecret);
    }
    Ok(out)
}

fn kdf_rk(rk: &[u8; 32], dh_out: &[u8; 32]) -> Result<([u8; 32], [u8; 32], [u8; 32]), CryptoError> {
    let okm = hkdf_sha256::<96>(Some(rk), dh_out, b"AEGIS-DR-RK-v2")?;
    let mut rk_new = [0u8; 32];
    let mut ck_new = [0u8; 32];
    let mut nhk_new = [0u8; 32];
    rk_new.copy_from_slice(&okm[0..32]);
    ck_new.copy_from_slice(&okm[32..64]);
    nhk_new.copy_from_slice(&okm[64..96]);
    Ok((rk_new, ck_new, nhk_new))
}

fn kdf_ck(ck: &[u8; 32]) -> Result<([u8; 32], MessageKey), CryptoError> {
    let mk = hmac_sha256_chunks(ck, &[&[0x01]])?;
    let ck_next = hmac_sha256_chunks(ck, &[&[0x02]])?;
    Ok((ck_next, MessageKey(mk)))
}
