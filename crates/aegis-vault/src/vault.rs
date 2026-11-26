use aegis_crypto::{
    csprng::EntropyPool,
    kdf::{ct_eq, derive_duress_verifier, derive_vault_kek},
    ratchet::{RatchetState, RATCHET_SERIALIZED_LEN},
};
use aegis_proto::frame::{crc16_ccitt_false, ModemPreset};
use chacha20poly1305::{
    aead::{AeadInPlace, KeyInit},
    ChaCha20Poly1305, Nonce, Tag,
};
use heapless::{String, Vec};
use zeroize::{Zeroize, ZeroizeOnDrop};

use crate::VaultError;

pub const MAX_CONTACTS: usize = 16;
pub const MAX_LABEL_LEN: usize = 16;
pub const DEFAULT_MAX_FAILED_UNLOCKS: u8 = 5;

pub const KEY_META: u8 = 0x01;
pub const KEY_CORE: u8 = 0x02;
pub const KEY_CONTACT_BASE: u8 = 0x10; // 0x10..=0x1F

pub const META_LEN: usize = 84;
pub const CORE_PLAIN_LEN: usize = 1 + MAX_LABEL_LEN + 32 + 1 + 32 + 7; // 89 bytes
pub const CONTACT_PLAIN_LEN: usize = 1 + 32 + 1 + RATCHET_SERIALIZED_LEN; // 2706 bytes
pub const MAX_RECORD_BYTES: usize = 12 + CONTACT_PLAIN_LEN + 16; // 2734 bytes (< 4096 B page!)

const META_MAGIC: [u8; 4] = *b"AEGM";
const META_VERSION: u8 = 1;
const CORE_VERSION: u8 = 1;
const CONTACT_VERSION: u8 = 1;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct VaultMeta {
    pub salt: [u8; 32],
    pub failed_unlock_count: u8,
    pub max_failed_unlocks: u8,
    pub duress_enabled: bool,
    pub duress_verifier: [u8; 32],
    pub relay_while_locked: bool,
    pub armed_next_boot: bool,
}

impl VaultMeta {
    pub fn to_bytes(&self) -> [u8; META_LEN] {
        let mut out = [0u8; META_LEN];
        out[0..4].copy_from_slice(&META_MAGIC);
        out[4] = META_VERSION;
        out[5] = self.failed_unlock_count;
        out[6] = self.max_failed_unlocks;
        out[7] = (self.duress_enabled as u8)
            | ((self.relay_while_locked as u8) << 1)
            | ((self.armed_next_boot as u8) << 2);
        out[8..40].copy_from_slice(&self.salt);
        out[40..72].copy_from_slice(&self.duress_verifier);
        // 72..82 reserved zero
        let crc = crc16_ccitt_false(&out[0..82]);
        out[82..84].copy_from_slice(&crc.to_be_bytes());
        out
    }

    pub fn from_bytes(raw: &[u8]) -> Result<Self, VaultError> {
        if raw.len() != META_LEN || raw[0..4] != META_MAGIC || raw[4] != META_VERSION {
            return Err(VaultError::StorageFault);
        }
        let expected_crc = crc16_ccitt_false(&raw[0..82]);
        let actual_crc = u16::from_be_bytes([raw[82], raw[83]]);
        if expected_crc != actual_crc {
            return Err(VaultError::StorageFault);
        }
        let flags = raw[7];
        let mut salt = [0u8; 32];
        let mut duress_verifier = [0u8; 32];
        salt.copy_from_slice(&raw[8..40]);
        duress_verifier.copy_from_slice(&raw[40..72]);
        Ok(Self {
            salt,
            failed_unlock_count: raw[5],
            max_failed_unlocks: raw[6].max(1),
            duress_enabled: (flags & 1) != 0,
            duress_verifier,
            relay_while_locked: (flags & 2) != 0,
            armed_next_boot: (flags & 4) != 0,
        })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RfDefaults {
    pub tx_power_dbm: i8,
    pub preset: ModemPreset,
    pub fhss_enabled: bool,
    pub cover_traffic: bool,
    pub cover_mean_secs: u16,
    pub idle_lock_secs: u16,
}

impl Default for RfDefaults {
    fn default() -> Self {
        Self {
            tx_power_dbm: 2,
            preset: ModemPreset::Fast,
            fhss_enabled: false,
            cover_traffic: false,
            cover_mean_secs: 45,
            idle_lock_secs: 900,
        }
    }
}

#[derive(Clone, Zeroize, ZeroizeOnDrop)]
pub struct VaultCore {
    #[zeroize(skip)]
    pub label: String<MAX_LABEL_LEN>,
    pub ed25519_secret: [u8; 32],
    pub mesh_rf_key: Option<[u8; 32]>,
    #[zeroize(skip)]
    pub rf_defaults: RfDefaults,
}

impl VaultCore {
    pub fn empty() -> Self {
        Self {
            label: String::new(),
            ed25519_secret: [0u8; 32],
            mesh_rf_key: None,
            rf_defaults: RfDefaults::default(),
        }
    }

    pub fn to_bytes(&self) -> [u8; CORE_PLAIN_LEN] {
        let mut out = [0u8; CORE_PLAIN_LEN];
        let lbl = self.label.as_bytes();
        out[0] = lbl.len() as u8;
        out[1..1 + lbl.len()].copy_from_slice(lbl);
        let mut pos = 1 + MAX_LABEL_LEN;
        out[pos..pos + 32].copy_from_slice(&self.ed25519_secret);
        pos += 32;
        if let Some(ref k) = self.mesh_rf_key {
            out[pos] = 1;
            out[pos + 1..pos + 33].copy_from_slice(k);
        } else {
            out[pos] = 0;
        }
        pos += 33;
        out[pos] = self.rf_defaults.tx_power_dbm as u8;
        out[pos + 1] = self.rf_defaults.preset.to_u8();
        out[pos + 2] =
            (self.rf_defaults.fhss_enabled as u8) | ((self.rf_defaults.cover_traffic as u8) << 1);
        out[pos + 3..pos + 5].copy_from_slice(&self.rf_defaults.cover_mean_secs.to_be_bytes());
        out[pos + 5..pos + 7].copy_from_slice(&self.rf_defaults.idle_lock_secs.to_be_bytes());
        out
    }

    pub fn from_bytes(raw: &[u8]) -> Result<Self, VaultError> {
        if raw.len() != CORE_PLAIN_LEN {
            return Err(VaultError::StorageFault);
        }
        let lbl_len = raw[0] as usize;
        if lbl_len == 0 || lbl_len > MAX_LABEL_LEN {
            return Err(VaultError::StorageFault);
        }
        let lbl_str = core::str::from_utf8(&raw[1..1 + lbl_len])
            .map_err(|_| VaultError::StorageFault)?;
        let mut label = String::<MAX_LABEL_LEN>::new();
        label
            .push_str(lbl_str)
            .map_err(|_| VaultError::StorageFault)?;

        let mut pos = 1 + MAX_LABEL_LEN;
        let mut ed25519_secret = [0u8; 32];
        ed25519_secret.copy_from_slice(&raw[pos..pos + 32]);
        pos += 32;

        let mesh_rf_key = if raw[pos] == 1 {
            let mut k = [0u8; 32];
            k.copy_from_slice(&raw[pos + 1..pos + 33]);
            Some(k)
        } else if raw[pos] == 0 {
            None
        } else {
            return Err(VaultError::StorageFault);
        };
        pos += 33;

        let tx_power_dbm = (raw[pos] as i8).clamp(2, 20);
        let preset = ModemPreset::from_u8(raw[pos + 1]).ok_or(VaultError::StorageFault)?;
        let flags = raw[pos + 2];
        let cover_mean_secs = u16::from_be_bytes([raw[pos + 3], raw[pos + 4]]).clamp(15, 120);
        let idle_lock_secs = u16::from_be_bytes([raw[pos + 5], raw[pos + 6]]);

        Ok(Self {
            label,
            ed25519_secret,
            mesh_rf_key,
            rf_defaults: RfDefaults {
                tx_power_dbm,
                preset,
                fhss_enabled: (flags & 1) != 0,
                cover_traffic: (flags & 2) != 0,
                cover_mean_secs,
                idle_lock_secs,
            },
        })
    }
}

#[derive(Clone, Zeroize, ZeroizeOnDrop)]
pub struct ContactRecord {
    pub contact_id: u8, // 1..=16
    pub peer_ed25519_pub: [u8; 32],
    pub blocked: bool,
    pub ratchet: RatchetState,
}

impl ContactRecord {
    pub fn to_bytes(&self) -> [u8; CONTACT_PLAIN_LEN] {
        let mut out = [0u8; CONTACT_PLAIN_LEN];
        out[0] = self.contact_id;
        out[1..33].copy_from_slice(&self.peer_ed25519_pub);
        out[33] = self.blocked as u8;
        out[34..].copy_from_slice(&self.ratchet.to_bytes());
        out
    }

    pub fn from_bytes(raw: &[u8]) -> Result<Self, VaultError> {
        if raw.len() != CONTACT_PLAIN_LEN {
            return Err(VaultError::StorageFault);
        }
        let contact_id = raw[0];
        if contact_id == 0 || contact_id as usize > MAX_CONTACTS {
            return Err(VaultError::StorageFault);
        }
        let mut peer_ed25519_pub = [0u8; 32];
        peer_ed25519_pub.copy_from_slice(&raw[1..33]);
        let blocked = raw[33] != 0;
        let ratchet = RatchetState::from_bytes(&raw[34..])?;
        Ok(Self {
            contact_id,
            peer_ed25519_pub,
            blocked,
            ratchet,
        })
    }
}

/// Abstract key-value flash storage backing the encrypted vault.
pub trait VaultStorage {
    fn load_key(&mut self, key: u8, out: &mut [u8]) -> Result<Option<usize>, VaultError>;
    fn save_key(&mut self, key: u8, data: &[u8]) -> Result<(), VaultError>;
    fn delete_key(&mut self, key: u8) -> Result<(), VaultError>;
    fn wipe_all(&mut self) -> Result<(), VaultError>;
}

/// Lightweight pending flash operation descriptor (48 bytes total for queue of 24!).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FlashOp {
    Save(u8),
    Delete(u8),
    WipeAll,
}

/// RAM-cached `VaultStorage` that records pending flash mutations for async commit.
pub struct BufferedVaultStorage {
    meta: Option<Vec<u8, META_LEN>>,
    core: Option<Vec<u8, MAX_RECORD_BYTES>>,
    contacts: [Option<Vec<u8, MAX_RECORD_BYTES>>; MAX_CONTACTS],
    pending: Vec<FlashOp, 24>,
}

impl Default for BufferedVaultStorage {
    fn default() -> Self {
        Self::new()
    }
}

impl BufferedVaultStorage {
    pub fn new() -> Self {
        Self {
            meta: None,
            core: None,
            contacts: core::array::from_fn(|_| None),
            pending: Vec::new(),
        }
    }

    /// Pre-loads a record read from hardware flash at boot without queueing a dirty op.
    pub fn seed_from_flash(&mut self, key: u8, data: &[u8]) -> Result<(), VaultError> {
        match key {
            KEY_META => {
                let mut v = Vec::new();
                v.extend_from_slice(data)
                    .map_err(|_| VaultError::StorageFault)?;
                self.meta = Some(v);
            }
            KEY_CORE => {
                let mut v = Vec::new();
                v.extend_from_slice(data)
                    .map_err(|_| VaultError::StorageFault)?;
                self.core = Some(v);
            }
            k if (KEY_CONTACT_BASE..KEY_CONTACT_BASE + MAX_CONTACTS as u8).contains(&k) => {
                let idx = (k - KEY_CONTACT_BASE) as usize;
                let mut v = Vec::new();
                v.extend_from_slice(data)
                    .map_err(|_| VaultError::StorageFault)?;
                self.contacts[idx] = Some(v);
            }
            _ => {}
        }
        Ok(())
    }

    pub fn take_pending(&mut self) -> Vec<FlashOp, 24> {
        core::mem::take(&mut self.pending)
    }

    pub fn pop_pending(&mut self) -> Option<FlashOp> {
        if self.pending.is_empty() {
            None
        } else {
            Some(self.pending.remove(0))
        }
    }

    pub fn peek_key(&self, key: u8) -> Option<&[u8]> {
        match key {
            KEY_META => self.meta.as_deref(),
            KEY_CORE => self.core.as_deref(),
            k if (KEY_CONTACT_BASE..KEY_CONTACT_BASE + MAX_CONTACTS as u8).contains(&k) => {
                self.contacts[(k - KEY_CONTACT_BASE) as usize].as_deref()
            }
            _ => None,
        }
    }

    pub fn has_pending(&self) -> bool {
        !self.pending.is_empty()
    }

    fn queue_op(&mut self, op: FlashOp) -> Result<(), VaultError> {
        match op {
            FlashOp::WipeAll => {
                self.pending.clear();
                self.pending.push(FlashOp::WipeAll).map_err(|_| VaultError::StorageFault)
            }
            FlashOp::Save(k) | FlashOp::Delete(k) => {
                self.pending.retain(|existing| match existing {
                    FlashOp::Save(ek) | FlashOp::Delete(ek) => *ek != k,
                    FlashOp::WipeAll => true,
                });
                self.pending.push(op).map_err(|_| VaultError::StorageFault)
            }
        }
    }
}

impl VaultStorage for BufferedVaultStorage {
    fn load_key(&mut self, key: u8, out: &mut [u8]) -> Result<Option<usize>, VaultError> {
        let found = match key {
            KEY_META => self.meta.as_deref(),
            KEY_CORE => self.core.as_deref(),
            k if (KEY_CONTACT_BASE..KEY_CONTACT_BASE + MAX_CONTACTS as u8).contains(&k) => {
                self.contacts[(k - KEY_CONTACT_BASE) as usize].as_deref()
            }
            _ => None,
        };
        match found {
            Some(bytes) => {
                if bytes.len() > out.len() {
                    return Err(VaultError::StorageFault);
                }
                out[..bytes.len()].copy_from_slice(bytes);
                Ok(Some(bytes.len()))
            }
            None => Ok(None),
        }
    }

    fn save_key(&mut self, key: u8, data: &[u8]) -> Result<(), VaultError> {
        match key {
            KEY_META => {
                let mut v = Vec::new();
                v.extend_from_slice(data)
                    .map_err(|_| VaultError::StorageFault)?;
                self.meta = Some(v);
            }
            KEY_CORE => {
                let mut v = Vec::new();
                v.extend_from_slice(data)
                    .map_err(|_| VaultError::StorageFault)?;
                self.core = Some(v);
            }
            k if (KEY_CONTACT_BASE..KEY_CONTACT_BASE + MAX_CONTACTS as u8).contains(&k) => {
                let idx = (k - KEY_CONTACT_BASE) as usize;
                let mut v = Vec::new();
                v.extend_from_slice(data)
                    .map_err(|_| VaultError::StorageFault)?;
                self.contacts[idx] = Some(v);
            }
            _ => return Err(VaultError::StorageFault),
        }
        self.queue_op(FlashOp::Save(key))
    }

    fn delete_key(&mut self, key: u8) -> Result<(), VaultError> {
        match key {
            KEY_META => self.meta = None,
            KEY_CORE => self.core = None,
            k if (KEY_CONTACT_BASE..KEY_CONTACT_BASE + MAX_CONTACTS as u8).contains(&k) => {
                self.contacts[(k - KEY_CONTACT_BASE) as usize] = None;
            }
            _ => {}
        }
        self.queue_op(FlashOp::Delete(key))
    }

    fn wipe_all(&mut self) -> Result<(), VaultError> {
        self.meta = None;
        self.core = None;
        for c in &mut self.contacts {
            if let Some(ref mut v) = c {
                v.zeroize();
            }
            *c = None;
        }
        self.queue_op(FlashOp::WipeAll)
    }
}

#[derive(Zeroize, ZeroizeOnDrop)]
pub struct UnlockedVault {
    kek: [u8; 32],
    pub core: VaultCore,
    pub contacts: [Option<ContactRecord>; MAX_CONTACTS],
}

impl UnlockedVault {
    pub fn empty() -> Self {
        Self {
            kek: [0u8; 32],
            core: VaultCore::empty(),
            contacts: core::array::from_fn(|_| None),
        }
    }

    pub fn clear_and_zeroize(&mut self) {
        self.kek.zeroize();
        self.core.label.clear();
        self.core.ed25519_secret.zeroize();
        if let Some(ref mut k) = self.core.mesh_rf_key {
            k.zeroize();
        }
        self.core.mesh_rf_key = None;
        self.core.rf_defaults = RfDefaults::default();
        for slot in &mut self.contacts {
            *slot = None;
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum VaultStatus {
    Unprovisioned,
    Locked,
    Unlocked,
    WipedOrFaulted,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum UnlockOutcome {
    Unlocked { contacts_count: usize },
}

/// Manages boot metadata, PIN/Argon2id unlocking, duress wipe, brute-force auto-wipe,
/// and AEAD encryption of all sensitive node and Double Ratchet state.
#[derive(Zeroize, ZeroizeOnDrop)]
pub struct VaultManager {
    chip_uid: [u8; 8],
    #[zeroize(skip)]
    meta: Option<VaultMeta>,
    #[zeroize(skip)]
    is_unlocked: bool,
    unlocked_buf: UnlockedVault,
    #[zeroize(skip)]
    storage_fault: bool,
}

impl VaultManager {
    pub fn load_from_storage(chip_uid: [u8; 8], storage: &mut impl VaultStorage) -> Self {
        let mut buf = [0u8; META_LEN];
        match storage.load_key(KEY_META, &mut buf) {
            Ok(Some(len)) => match VaultMeta::from_bytes(&buf[..len]) {
                Ok(meta) => Self {
                    chip_uid,
                    meta: Some(meta),
                    is_unlocked: false,
                    unlocked_buf: UnlockedVault::empty(),
                    storage_fault: false,
                },
                Err(_) => Self {
                    chip_uid,
                    meta: None,
                    is_unlocked: false,
                    unlocked_buf: UnlockedVault::empty(),
                    storage_fault: true,
                },
            },
            Ok(None) => Self {
                chip_uid,
                meta: None,
                is_unlocked: false,
                unlocked_buf: UnlockedVault::empty(),
                storage_fault: false,
            },
            Err(_) => Self {
                chip_uid,
                meta: None,
                is_unlocked: false,
                unlocked_buf: UnlockedVault::empty(),
                storage_fault: true,
            },
        }
    }

    pub fn status(&self) -> VaultStatus {
        if self.storage_fault {
            return VaultStatus::WipedOrFaulted;
        }
        match (&self.meta, self.is_unlocked) {
            (None, _) => VaultStatus::Unprovisioned,
            (Some(_), false) => VaultStatus::Locked,
            (Some(_), true) => VaultStatus::Unlocked,
        }
    }

    pub fn meta(&self) -> Option<&VaultMeta> {
        self.meta.as_ref()
    }

    pub fn is_unlocked(&self) -> bool {
        self.is_unlocked
    }

    pub fn unlocked(&self) -> Option<&UnlockedVault> {
        if self.is_unlocked {
            Some(&self.unlocked_buf)
        } else {
            None
        }
    }

    pub fn unlocked_mut(&mut self) -> Option<&mut UnlockedVault> {
        if self.is_unlocked {
            Some(&mut self.unlocked_buf)
        } else {
            None
        }
    }

    /// Provisions a brand-new encrypted vault (fails if already provisioned unless wiped first).
    pub fn provision(
        &mut self,
        label: &str,
        pin: &[u8],
        duress_pin: Option<&[u8]>,
        relay_while_locked: bool,
        storage: &mut impl VaultStorage,
        rng: &mut EntropyPool,
    ) -> Result<(), VaultError> {
        if self.meta.is_some() && !self.storage_fault {
            return Err(VaultError::AlreadyProvisioned);
        }
        if label.is_empty() || label.len() > MAX_LABEL_LEN || pin.len() < 4 {
            return Err(VaultError::InvalidInput);
        }
        if let Some(dp) = duress_pin {
            if dp.len() < 4 || ct_eq(dp, pin) {
                return Err(VaultError::InvalidInput);
            }
        }

        let mut lbl = String::<MAX_LABEL_LEN>::new();
        lbl.push_str(label).map_err(|_| VaultError::InvalidInput)?;

        let mut salt = [0u8; 32];
        let mut ed_secret = [0u8; 32];
        rng.fill_bytes_checked(&mut salt)?;
        rng.fill_bytes_checked(&mut ed_secret)?;

        let mut kek = derive_vault_kek(pin, &salt, &self.chip_uid)?;
        let (duress_enabled, duress_verifier) = if let Some(dp) = duress_pin {
            (true, derive_duress_verifier(dp, &salt, &self.chip_uid)?)
        } else {
            (false, [0u8; 32])
        };

        let meta = VaultMeta {
            salt,
            failed_unlock_count: 0,
            max_failed_unlocks: DEFAULT_MAX_FAILED_UNLOCKS,
            duress_enabled,
            duress_verifier,
            relay_while_locked,
            armed_next_boot: false,
        };

        let core = VaultCore {
            label: lbl,
            ed25519_secret: ed_secret,
            mesh_rf_key: None,
            rf_defaults: RfDefaults::default(),
        };
        ed_secret.zeroize();

        storage.wipe_all()?;
        storage.save_key(KEY_META, &meta.to_bytes())?;
        save_encrypted_core(&kek, &core, storage, rng)?;

        self.meta = Some(meta);
        self.storage_fault = false;
        self.is_unlocked = false;
        self.unlocked_buf.clear_and_zeroize();
        self.unlocked_buf.kek = kek;
        kek.zeroize();
        self.unlocked_buf.core = core;
        self.is_unlocked = true;
        Ok(())
    }

    /// Attempts to unlock the vault using Argon2id.
    /// - Silent Duress PIN match erases real vault & provisions a clean empty decoy.
    /// - Wrong PIN increments persisted `failed_unlock_count` and wipes flash at threshold.
    pub fn unlock(
        &mut self,
        pin: &[u8],
        storage: &mut impl VaultStorage,
        rng: &mut EntropyPool,
    ) -> Result<UnlockOutcome, VaultError> {
        if self.storage_fault {
            return Err(VaultError::StorageFault);
        }
        let meta = self.meta.ok_or(VaultError::NotProvisioned)?;

        // 1. Check silent Duress PIN first in constant time.
        if meta.duress_enabled {
            let candidate_duress = derive_duress_verifier(pin, &meta.salt, &self.chip_uid)?;
            if ct_eq(&candidate_duress, &meta.duress_verifier) {
                let mut decoy_label = String::<MAX_LABEL_LEN>::new();
                let _ = decoy_label.push_str("NODE");
                let mut fresh_salt = [0u8; 32];
                let mut fresh_ed = [0u8; 32];
                rng.fill_bytes_checked(&mut fresh_salt)?;
                rng.fill_bytes_checked(&mut fresh_ed)?;
                let mut decoy_kek = derive_vault_kek(pin, &fresh_salt, &self.chip_uid)?;
                let decoy_meta = VaultMeta {
                    salt: fresh_salt,
                    failed_unlock_count: 0,
                    max_failed_unlocks: meta.max_failed_unlocks,
                    duress_enabled: false,
                    duress_verifier: [0u8; 32],
                    relay_while_locked: meta.relay_while_locked,
                    armed_next_boot: false,
                };
                let decoy_core = VaultCore {
                    label: decoy_label,
                    ed25519_secret: fresh_ed,
                    mesh_rf_key: None,
                    rf_defaults: RfDefaults::default(),
                };
                fresh_ed.zeroize();

                storage.wipe_all()?;
                storage.save_key(KEY_META, &decoy_meta.to_bytes())?;
                save_encrypted_core(&decoy_kek, &decoy_core, storage, rng)?;

                self.meta = Some(decoy_meta);
                self.is_unlocked = false;
                self.unlocked_buf.clear_and_zeroize();
                self.unlocked_buf.kek = decoy_kek;
                decoy_kek.zeroize();
                self.unlocked_buf.core = decoy_core;
                self.is_unlocked = true;
                return Ok(UnlockOutcome::Unlocked { contacts_count: 0 });
            }
        }

        // 2. Derive real KEK and try AEAD decryption of VaultCore.
        let mut kek = derive_vault_kek(pin, &meta.salt, &self.chip_uid)?;
        let core = match load_encrypted_core(&kek, storage) {
            Ok(c) => c,
            Err(VaultError::UnlockFailed) => {
                kek.zeroize();
                let mut next_meta = meta;
                next_meta.failed_unlock_count = next_meta.failed_unlock_count.saturating_add(1);
                if next_meta.failed_unlock_count >= next_meta.max_failed_unlocks {
                    storage.wipe_all()?;
                    self.meta = None;
                    self.is_unlocked = false;
                    self.unlocked_buf.clear_and_zeroize();
                    return Err(VaultError::VaultWiped);
                }
                storage.save_key(KEY_META, &next_meta.to_bytes())?;
                self.meta = Some(next_meta);
                return Err(VaultError::UnlockFailed);
            }
            Err(e) => {
                kek.zeroize();
                return Err(e);
            }
        };

        // 3. Reset failed_unlock_count on successful unlock if non-zero.
        if meta.failed_unlock_count != 0 {
            let mut clean_meta = meta;
            clean_meta.failed_unlock_count = 0;
            storage.save_key(KEY_META, &clean_meta.to_bytes())?;
            self.meta = Some(clean_meta);
        }

        // 4. Decrypt all active contact slots directly into in-place `.bss` storage.
        self.is_unlocked = false;
        self.unlocked_buf.clear_and_zeroize();
        self.unlocked_buf.kek = kek;
        kek.zeroize();
        self.unlocked_buf.core = core;
        let mut count = 0;
        for slot in 0..MAX_CONTACTS {
            match load_encrypted_contact(&self.unlocked_buf.kek, slot as u8, storage) {
                Ok(Some(rec)) => {
                    self.unlocked_buf.contacts[slot] = Some(rec);
                    count += 1;
                }
                Ok(None) => {}
                Err(e) => {
                    self.unlocked_buf.clear_and_zeroize();
                    return Err(e);
                }
            }
        }

        self.is_unlocked = true;
        Ok(UnlockOutcome::Unlocked {
            contacts_count: count,
        })
    }

    pub fn lock(&mut self) {
        self.is_unlocked = false;
        self.unlocked_buf.clear_and_zeroize();
    }

    pub fn panic_wipe(&mut self, storage: &mut impl VaultStorage) -> Result<(), VaultError> {
        self.is_unlocked = false;
        self.unlocked_buf.clear_and_zeroize();
        self.meta = None;
        self.storage_fault = false;
        storage.wipe_all()
    }

    pub fn update_meta(
        &mut self,
        meta: VaultMeta,
        storage: &mut impl VaultStorage,
    ) -> Result<(), VaultError> {
        storage.save_key(KEY_META, &meta.to_bytes())?;
        self.meta = Some(meta);
        Ok(())
    }

    pub fn save_core(
        &mut self,
        storage: &mut impl VaultStorage,
        rng: &mut EntropyPool,
    ) -> Result<(), VaultError> {
        let u = self.unlocked().ok_or(VaultError::Locked)?;
        save_encrypted_core(&u.kek, &u.core, storage, rng)
    }

    pub fn save_contact(
        &mut self,
        slot: usize,
        storage: &mut impl VaultStorage,
        rng: &mut EntropyPool,
    ) -> Result<(), VaultError> {
        let u = self.unlocked().ok_or(VaultError::Locked)?;
        let rec = u.contacts.get(slot).and_then(|c| c.as_ref()).ok_or(VaultError::ContactNotFound)?;
        save_encrypted_contact(&u.kek, slot as u8, rec, storage, rng)
    }

    pub fn delete_contact(
        &mut self,
        slot: usize,
        storage: &mut impl VaultStorage,
    ) -> Result<(), VaultError> {
        let u = self.unlocked_mut().ok_or(VaultError::Locked)?;
        if slot >= MAX_CONTACTS || u.contacts[slot].is_none() {
            return Err(VaultError::ContactNotFound);
        }
        u.contacts[slot] = None;
        storage.delete_key(KEY_CONTACT_BASE + slot as u8)
    }
}

fn save_encrypted_core(
    kek: &[u8; 32],
    core: &VaultCore,
    storage: &mut impl VaultStorage,
    rng: &mut EntropyPool,
) -> Result<(), VaultError> {
    let mut nonce = [0u8; 12];
    rng.fill_bytes_checked(&mut nonce)?;
    let mut buf = [0u8; 12 + CORE_PLAIN_LEN + 16];
    buf[0..12].copy_from_slice(&nonce);
    buf[12..12 + CORE_PLAIN_LEN].copy_from_slice(&core.to_bytes());
    let cipher = ChaCha20Poly1305::new(kek.into());
    let aad = [b'A', b'E', b'G', b'V', KEY_CORE, CORE_VERSION];
    let tag = cipher
        .encrypt_in_place_detached(
            Nonce::from_slice(&nonce),
            &aad,
            &mut buf[12..12 + CORE_PLAIN_LEN],
        )
        .map_err(|_| VaultError::StorageFault)?;
    buf[12 + CORE_PLAIN_LEN..].copy_from_slice(tag.as_slice());
    let res = storage.save_key(KEY_CORE, &buf);
    buf.zeroize();
    res
}

fn load_encrypted_core(
    kek: &[u8; 32],
    storage: &mut impl VaultStorage,
) -> Result<VaultCore, VaultError> {
    let mut buf = [0u8; 12 + CORE_PLAIN_LEN + 16];
    let len = storage
        .load_key(KEY_CORE, &mut buf)?
        .ok_or(VaultError::StorageFault)?;
    if len != buf.len() {
        return Err(VaultError::StorageFault);
    }
    let mut nonce = [0u8; 12];
    nonce.copy_from_slice(&buf[0..12]);
    let mut tag = [0u8; 16];
    tag.copy_from_slice(&buf[12 + CORE_PLAIN_LEN..]);
    let cipher = ChaCha20Poly1305::new(kek.into());
    let aad = [b'A', b'E', b'G', b'V', KEY_CORE, CORE_VERSION];
    if cipher
        .decrypt_in_place_detached(
            Nonce::from_slice(&nonce),
            &aad,
            &mut buf[12..12 + CORE_PLAIN_LEN],
            Tag::from_slice(&tag),
        )
        .is_err()
    {
        buf.zeroize();
        return Err(VaultError::UnlockFailed);
    }
    let core = VaultCore::from_bytes(&buf[12..12 + CORE_PLAIN_LEN]);
    buf.zeroize();
    core
}

fn save_encrypted_contact(
    kek: &[u8; 32],
    slot: u8,
    rec: &ContactRecord,
    storage: &mut impl VaultStorage,
    rng: &mut EntropyPool,
) -> Result<(), VaultError> {
    let mut nonce = [0u8; 12];
    rng.fill_bytes_checked(&mut nonce)?;
    let mut buf = [0u8; MAX_RECORD_BYTES];
    buf[0..12].copy_from_slice(&nonce);
    buf[12..12 + CONTACT_PLAIN_LEN].copy_from_slice(&rec.to_bytes());
    let key_id = KEY_CONTACT_BASE + slot;
    let cipher = ChaCha20Poly1305::new(kek.into());
    let aad = [b'A', b'E', b'G', b'V', key_id, CONTACT_VERSION];
    let tag = cipher
        .encrypt_in_place_detached(
            Nonce::from_slice(&nonce),
            &aad,
            &mut buf[12..12 + CONTACT_PLAIN_LEN],
        )
        .map_err(|_| VaultError::StorageFault)?;
    buf[12 + CONTACT_PLAIN_LEN..].copy_from_slice(tag.as_slice());
    let res = storage.save_key(key_id, &buf);
    buf.zeroize();
    res
}

fn load_encrypted_contact(
    kek: &[u8; 32],
    slot: u8,
    storage: &mut impl VaultStorage,
) -> Result<Option<ContactRecord>, VaultError> {
    let key_id = KEY_CONTACT_BASE + slot;
    let mut buf = [0u8; MAX_RECORD_BYTES];
    let Some(len) = storage.load_key(key_id, &mut buf)? else {
        return Ok(None);
    };
    if len != MAX_RECORD_BYTES {
        return Err(VaultError::StorageFault);
    }
    let mut nonce = [0u8; 12];
    nonce.copy_from_slice(&buf[0..12]);
    let mut tag = [0u8; 16];
    tag.copy_from_slice(&buf[12 + CONTACT_PLAIN_LEN..]);
    let cipher = ChaCha20Poly1305::new(kek.into());
    let aad = [b'A', b'E', b'G', b'V', key_id, CONTACT_VERSION];
    if cipher
        .decrypt_in_place_detached(
            Nonce::from_slice(&nonce),
            &aad,
            &mut buf[12..12 + CONTACT_PLAIN_LEN],
            Tag::from_slice(&tag),
        )
        .is_err()
    {
        buf.zeroize();
        return Err(VaultError::StorageFault);
    }
    let rec = ContactRecord::from_bytes(&buf[12..12 + CONTACT_PLAIN_LEN])?;
    buf.zeroize();
    Ok(Some(rec))
}
