use aegis_crypto::{
    csprng::EntropyPool,
    kdf::{blake3_hash_chunks, ct_eq},
    pairing::{
        pubkey_fingerprint_hex, InitiatorPairing, PairingConfirm, PairingOffer, PairingOutcome,
        PairingResponse, ResponderPairing, MAX_AEGIS_TEXT_LEN,
    },
    ratchet::RatchetState,
    SigningKey,
};
use aegis_proto::{
    fhss::{channel_for_slot, slot_for_unix_ms, FIXED_FREQ_HZ},
    frame::{
        build_cover_chaff_frame, open_body, open_header, seal_frame, validate_outer_frame,
        MessageBody, ModemPreset, FRAME_LEN, MAX_TEXT_LEN, OFF_DEDUP_ID, OFF_ENC_HDR, OFF_CRC16,
        OFF_ROUTING_TAG,
    },
    relay::RelayEngine,
};
use aegis_vault::{
    vault::{
        BufferedVaultStorage, ContactRecord, FlashOp, UnlockOutcome, VaultManager, VaultStatus,
        MAX_CONTACTS,
    },
    VaultError,
};
use heapless::{String, Vec};
use zeroize::{Zeroize, ZeroizeOnDrop};

use crate::NodeError;

pub const PAIRING_TTL_MS: u64 = 600_000;
pub const MAX_TX_ATTEMPTS: u8 = 3;
pub const ACK_TIMEOUT_MS: u64 = 12_000;
pub const DUP_DIGEST_RING: usize = 8;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RfMode {
    Fixed,
    Fhss,
}

impl RfMode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Fixed => "fixed",
            Self::Fhss => "fhss",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LockReason {
    Manual,
    Idle,
    Panic,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TxOutcome {
    Acknowledged,
    Unconfirmed,
    ContactBlocked,
    ChannelBusy,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum NodeEvent {
    Received {
        contact_id: u8,
        n: u32,
        epoch: u32,
        text: Vec<u8, MAX_TEXT_LEN>,
    },
    TxResult {
        contact_id: u8,
        status: TxOutcome,
    },
    VaultLocked {
        reason: LockReason,
    },
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct NodeCounters {
    pub tx_attempts: u32,
    pub tx_ok: u32,
    pub rx_ok: u32,
    pub rx_crc_bad: u32,
    pub auth_fail: u32,
    pub replay_drop: u32,
    pub forwards: u32,
    pub chaff_tx: u32,
}

#[derive(Clone)]
pub struct TxPacket {
    pub frame: [u8; FRAME_LEN],
    pub is_ack_or_chaff: bool,
    pub contact_id: Option<u8>,
    pub tx_power_dbm: i8,
    pub preset: ModemPreset,
    pub freq_hz: u32,
}

#[derive(Clone, Debug)]
pub struct ContactSummary {
    pub contact_id: u8,
    pub pubkey_fp: String<16>,
    pub blocked: bool,
    pub ns: u32,
    pub nr: u32,
}

#[derive(Clone, Debug)]
pub struct NodeStatus {
    pub vault_status: VaultStatus,
    pub label: Option<String<16>>,
    pub radio_available: bool,
    pub rf_enabled: bool,
    pub armed_next_boot: bool,
    pub relay_while_locked: bool,
    pub tx_power_dbm: i8,
    pub preset: ModemPreset,
    pub rf_mode: RfMode,
    pub cover_traffic: bool,
    pub cover_mean_secs: u16,
    pub has_mesh_rf_key: bool,
    pub time_valid: bool,
    pub unix_seconds: u64,
    pub contacts_count: usize,
    pub counters: NodeCounters,
}

#[derive(Clone, Zeroize, ZeroizeOnDrop)]
struct DupRing {
    digests: [[u8; 32]; DUP_DIGEST_RING],
    ns: [u32; DUP_DIGEST_RING],
    valid: [bool; DUP_DIGEST_RING],
    cursor: u8,
}

impl Default for DupRing {
    fn default() -> Self {
        Self {
            digests: [[0u8; 32]; DUP_DIGEST_RING],
            ns: [0u32; DUP_DIGEST_RING],
            valid: [false; DUP_DIGEST_RING],
            cursor: 0,
        }
    }
}

impl DupRing {
    fn find_n(&self, digest: &[u8; 32]) -> Option<u32> {
        for i in 0..DUP_DIGEST_RING {
            if self.valid[i] && ct_eq(&self.digests[i], digest) {
                return Some(self.ns[i]);
            }
        }
        None
    }

    fn insert(&mut self, digest: [u8; 32], n: u32) {
        let idx = (self.cursor as usize) % DUP_DIGEST_RING;
        self.digests[idx] = digest;
        self.ns[idx] = n;
        self.valid[idx] = true;
        self.cursor = ((idx + 1) % DUP_DIGEST_RING) as u8;
    }

    fn clear(&mut self) {
        self.zeroize();
    }
}

struct PendingSend {
    contact_id: u8,
    acked_tag: [u8; 8],
    acked_dedup: [u8; 4],
    acked_n: u32,
    frame: [u8; FRAME_LEN],
    attempts_sent: u8,
    next_retry_ms: u64,
}

enum PairingPhase {
    Initiator(InitiatorPairing),
    Responder(ResponderPairing),
}

struct ActivePairing {
    started_at_ms: u64,
    phase: PairingPhase,
}

pub struct NodeEngine {
    pub storage: BufferedVaultStorage,
    vault: VaultManager,
    radio_available: bool,
    rf_enabled: bool,
    tx_power_dbm: i8,
    preset: ModemPreset,
    rf_mode: RfMode,
    active_mesh_rf_key: Option<[u8; 32]>,
    cover_traffic: bool,
    cover_mean_secs: u16,
    next_cover_tx_ms: u64,

    time_valid: bool,
    unix_base_ms: u64,
    mono_base_ms: u64,
    last_activity_ms: u64,

    relay: RelayEngine,
    pairing: Option<ActivePairing>,
    pending_sends: [Option<PendingSend>; MAX_CONTACTS],
    dup_rings: [DupRing; MAX_CONTACTS],
    tx_queue: Vec<TxPacket, 12>,
    events: Vec<NodeEvent, 16>,
    pub counters: NodeCounters,
}

impl NodeEngine {
    /// Constructs a new `NodeEngine` from pre-loaded flash storage.
    /// Cold-boot defaults: vault locked, TX power = +2 dBm, RF off unless `armed_next_boot`
    /// was atomically cleared by the caller prior to enabling.
    pub fn new(
        chip_uid: [u8; 8],
        storage: BufferedVaultStorage,
        radio_available: bool,
        armed_rf_at_boot: bool,
        now_ms: u64,
    ) -> Self {
        let mut storage = storage;
        let vault = VaultManager::load_from_storage(chip_uid, &mut storage);
        Self {
            storage,
            vault,
            radio_available,
            rf_enabled: radio_available && armed_rf_at_boot,
            tx_power_dbm: 2,
            preset: ModemPreset::Fast,
            rf_mode: RfMode::Fixed,
            active_mesh_rf_key: None,
            cover_traffic: false,
            cover_mean_secs: 45,
            next_cover_tx_ms: 0,
            time_valid: false,
            unix_base_ms: 0,
            mono_base_ms: 0,
            last_activity_ms: now_ms,
            relay: RelayEngine::new(),
            pairing: None,
            pending_sends: core::array::from_fn(|_| None),
            dup_rings: core::array::from_fn(|_| DupRing::default()),
            tx_queue: Vec::new(),
            events: Vec::new(),
            counters: NodeCounters::default(),
        }
    }

    pub fn touch(&mut self, now_ms: u64) {
        self.last_activity_ms = now_ms;
    }

    pub fn take_pending_flash_ops(&mut self) -> Vec<FlashOp, 24> {
        self.storage.take_pending()
    }

    pub fn pop_pending_flash_op(&mut self) -> Option<FlashOp> {
        self.storage.pop_pending()
    }

    pub fn pop_tx_packet(&mut self) -> Option<TxPacket> {
        if self.tx_queue.is_empty() {
            return None;
        }
        // Prioritize locally generated ACKs / chaff ahead of queued forwards/data.
        if let Some(idx) = self.tx_queue.iter().position(|p| p.is_ack_or_chaff) {
            return Some(self.tx_queue.remove(idx));
        }
        Some(self.tx_queue.remove(0))
    }

    pub fn pop_event(&mut self) -> Option<NodeEvent> {
        if self.events.is_empty() {
            None
        } else {
            Some(self.events.remove(0))
        }
    }

    pub fn current_unix_ms(&self, now_ms: u64) -> Option<u64> {
        if !self.time_valid {
            return None;
        }
        Some(self.unix_base_ms.saturating_add(now_ms.saturating_sub(self.mono_base_ms)))
    }

    pub fn current_freq_hz(&self, now_ms: u64) -> u32 {
        if self.rf_mode == RfMode::Fhss {
            if let (Some(unix_ms), Some(ref key)) =
                (self.current_unix_ms(now_ms), self.active_mesh_rf_key)
            {
                let slot = slot_for_unix_ms(unix_ms);
                return channel_for_slot(key, slot).1;
            }
        }
        FIXED_FREQ_HZ
    }

    pub fn status(&self, now_ms: u64) -> NodeStatus {
        let meta = self.vault.meta();
        let unlocked = self.vault.unlocked();
        let contacts_count = unlocked
            .map(|u| u.contacts.iter().filter(|c| c.is_some()).count())
            .unwrap_or(0);
        NodeStatus {
            vault_status: self.vault.status(),
            label: unlocked.map(|u| u.core.label.clone()),
            radio_available: self.radio_available,
            rf_enabled: self.rf_enabled,
            armed_next_boot: meta.map(|m| m.armed_next_boot).unwrap_or(false),
            relay_while_locked: meta.map(|m| m.relay_while_locked).unwrap_or(false),
            tx_power_dbm: self.tx_power_dbm,
            preset: self.preset,
            rf_mode: self.rf_mode,
            cover_traffic: self.cover_traffic,
            cover_mean_secs: self.cover_mean_secs,
            has_mesh_rf_key: self.active_mesh_rf_key.is_some()
                || unlocked
                    .and_then(|u| u.core.mesh_rf_key.as_ref())
                    .is_some(),
            time_valid: self.time_valid,
            unix_seconds: self.current_unix_ms(now_ms).unwrap_or(0) / 1000,
            contacts_count,
            counters: self.counters,
        }
    }

    pub fn provision(
        &mut self,
        label: &str,
        pin: &[u8],
        duress_pin: Option<&[u8]>,
        relay_while_locked: bool,
        rng: &mut EntropyPool,
        now_ms: u64,
    ) -> Result<(), NodeError> {
        self.touch(now_ms);
        self.vault
            .provision(
                label,
                pin,
                duress_pin,
                relay_while_locked,
                &mut self.storage,
                rng,
            )
            .map_err(map_vault_err)?;
        self.apply_vault_rf_preferences();
        Ok(())
    }

    pub fn unlock(
        &mut self,
        pin: &[u8],
        rng: &mut EntropyPool,
        now_ms: u64,
    ) -> Result<UnlockOutcome, NodeError> {
        self.touch(now_ms);
        let res = self
            .vault
            .unlock(pin, &mut self.storage, rng)
            .map_err(map_vault_err)?;
        self.apply_vault_rf_preferences();
        Ok(res)
    }

    pub fn lock(&mut self, reason: LockReason) {
        let keep_relay_fhss = self.rf_enabled
            && self
                .vault
                .meta()
                .map(|m| m.relay_while_locked)
                .unwrap_or(false);
        if !keep_relay_fhss {
            if let Some(ref mut k) = self.active_mesh_rf_key {
                k.zeroize();
            }
            self.active_mesh_rf_key = None;
        }
        self.vault.lock();
        self.pairing = None;
        for ps in &mut self.pending_sends {
            *ps = None;
        }
        for dr in &mut self.dup_rings {
            dr.clear();
        }
        let _ = self.events.push(NodeEvent::VaultLocked { reason });
    }

    pub fn panic_wipe(&mut self) -> Result<(), NodeError> {
        self.rf_enabled = false;
        self.tx_power_dbm = 2;
        self.rf_mode = RfMode::Fixed;
        if let Some(ref mut k) = self.active_mesh_rf_key {
            k.zeroize();
        }
        self.active_mesh_rf_key = None;
        self.cover_traffic = false;
        self.pairing = None;
        self.tx_queue.clear();
        self.relay.clear_pending();
        for ps in &mut self.pending_sends {
            *ps = None;
        }
        for dr in &mut self.dup_rings {
            dr.clear();
        }
        self.vault
            .panic_wipe(&mut self.storage)
            .map_err(map_vault_err)?;
        let _ = self.events.push(NodeEvent::VaultLocked {
            reason: LockReason::Panic,
        });
        Ok(())
    }

    pub fn set_time(&mut self, unix_seconds: u64, now_ms: u64) -> Result<(), NodeError> {
        self.touch(now_ms);
        if unix_seconds < 1_700_000_000 {
            return Err(NodeError::BadRequest);
        }
        let new_ms = unix_seconds.saturating_mul(1000);
        if let Some(cur_ms) = self.current_unix_ms(now_ms) {
            if new_ms + 300_000 < cur_ms {
                return Err(NodeError::TimeRollback);
            }
        }
        self.unix_base_ms = new_ms;
        self.mono_base_ms = now_ms;
        self.time_valid = true;
        Ok(())
    }

    pub fn rf_enable(&mut self, enabled: bool, now_ms: u64) -> Result<(), NodeError> {
        self.touch(now_ms);
        if !self.radio_available {
            return Err(NodeError::RadioUnavailable);
        }
        if enabled && self.rf_mode == RfMode::Fhss && !self.time_valid {
            return Err(NodeError::TimeUnset);
        }
        self.rf_enabled = enabled;
        if !enabled {
            if !self.vault.is_unlocked() {
                if let Some(ref mut k) = self.active_mesh_rf_key {
                    k.zeroize();
                }
                self.active_mesh_rf_key = None;
            }
            self.tx_queue.clear();
            self.relay.clear_pending();
            for ps in &mut self.pending_sends {
                *ps = None;
            }
            if let Some(mut meta) = self.vault.meta().copied() {
                if meta.armed_next_boot {
                    meta.armed_next_boot = false;
                    self.vault
                        .update_meta(meta, &mut self.storage)
                        .map_err(map_vault_err)?;
                }
            }
        } else if self.cover_traffic {
            self.next_cover_tx_ms = now_ms + (self.cover_mean_secs as u64) * 1000;
        }
        Ok(())
    }

    pub fn rf_arm_next_boot(&mut self, armed: bool, now_ms: u64) -> Result<(), NodeError> {
        self.touch(now_ms);
        if !self.radio_available {
            return Err(NodeError::RadioUnavailable);
        }
        let mut meta = self
            .vault
            .meta()
            .copied()
            .ok_or(NodeError::NotProvisioned)?;
        meta.armed_next_boot = armed;
        self.vault
            .update_meta(meta, &mut self.storage)
            .map_err(map_vault_err)
    }

    #[allow(clippy::too_many_arguments)]
    pub fn rf_config_set(
        &mut self,
        tx_power_dbm: Option<i8>,
        preset: Option<ModemPreset>,
        rf_mode: Option<RfMode>,
        cover_traffic: Option<bool>,
        cover_mean_secs: Option<u16>,
        relay_while_locked: Option<bool>,
        rng: &mut EntropyPool,
        now_ms: u64,
    ) -> Result<(), NodeError> {
        self.touch(now_ms);
        if let Some(p) = tx_power_dbm {
            if !(2..=20).contains(&p) {
                return Err(NodeError::BadRequest);
            }
            self.tx_power_dbm = p;
        }
        if let Some(pr) = preset {
            self.preset = pr;
        }
        if let Some(mode) = rf_mode {
            if mode == RfMode::Fhss {
                let u = self.vault.unlocked().ok_or(NodeError::Locked)?;
                if u.core.mesh_rf_key.is_none() {
                    return Err(NodeError::MissingMeshRfKey);
                }
                if !self.time_valid {
                    return Err(NodeError::TimeUnset);
                }
            }
            self.rf_mode = mode;
        }
        if let Some(cov) = cover_traffic {
            self.cover_traffic = cov;
            if cov {
                self.next_cover_tx_ms = now_ms + (self.cover_mean_secs as u64) * 1000;
            }
        }
        if let Some(ms) = cover_mean_secs {
            if !(15..=120).contains(&ms) {
                return Err(NodeError::BadRequest);
            }
            self.cover_mean_secs = ms;
        }
        if let Some(rwl) = relay_while_locked {
            if let Some(mut meta) = self.vault.meta().copied() {
                meta.relay_while_locked = rwl;
                self.vault
                    .update_meta(meta, &mut self.storage)
                    .map_err(map_vault_err)?;
            }
        }
        if let Some(u) = self.vault.unlocked_mut() {
            u.core.rf_defaults.preset = self.preset;
            u.core.rf_defaults.fhss_enabled = self.rf_mode == RfMode::Fhss;
            u.core.rf_defaults.cover_traffic = self.cover_traffic;
            u.core.rf_defaults.cover_mean_secs = self.cover_mean_secs;
            self.vault
                .save_core(&mut self.storage, rng)
                .map_err(map_vault_err)?;
        }
        Ok(())
    }

    pub fn mesh_rf_key_set(
        &mut self,
        key: [u8; 32],
        rng: &mut EntropyPool,
        now_ms: u64,
    ) -> Result<(), NodeError> {
        self.touch(now_ms);
        if self.rf_enabled {
            return Err(NodeError::RadioMustBeOff);
        }
        let u = self.vault.unlocked_mut().ok_or(NodeError::Locked)?;
        u.core.mesh_rf_key = Some(key);
        self.active_mesh_rf_key = Some(key);
        self.vault
            .save_core(&mut self.storage, rng)
            .map_err(map_vault_err)
    }

    pub fn contacts(&self) -> Result<Vec<ContactSummary, MAX_CONTACTS>, NodeError> {
        let u = self.vault.unlocked().ok_or(NodeError::Locked)?;
        let mut out = Vec::new();
        for c in u.contacts.iter().flatten() {
            let _ = out.push(ContactSummary {
                contact_id: c.contact_id,
                pubkey_fp: pubkey_fingerprint_hex(&c.peer_ed25519_pub),
                blocked: c.blocked,
                ns: c.ratchet.ns(),
                nr: c.ratchet.nr(),
            });
        }
        Ok(out)
    }

    pub fn pair_offer(
        &mut self,
        rng: &mut EntropyPool,
        now_ms: u64,
    ) -> Result<String<MAX_AEGIS_TEXT_LEN>, NodeError> {
        self.touch(now_ms);
        if self.rf_enabled {
            return Err(NodeError::RadioMustBeOff);
        }
        let u = self.vault.unlocked().ok_or(NodeError::Locked)?;
        if let Some(ref ap) = self.pairing {
            if now_ms.saturating_sub(ap.started_at_ms) < PAIRING_TTL_MS {
                if let PairingPhase::Initiator(ref init) = ap.phase {
                    return init
                        .offer()
                        .and_then(|o| o.to_aegis_string())
                        .map_err(|_| NodeError::InvalidPairingRecord);
                }
            }
        }
        let sk = SigningKey::from_bytes(&u.core.ed25519_secret);
        let (init, offer) = InitiatorPairing::start(&sk, rng).map_err(|_| NodeError::RngFault)?;
        let text = offer
            .to_aegis_string()
            .map_err(|_| NodeError::InvalidPairingRecord)?;
        self.pairing = Some(ActivePairing {
            started_at_ms: now_ms,
            phase: PairingPhase::Initiator(init),
        });
        Ok(text)
    }

    pub fn pair_respond(
        &mut self,
        offer_str: &str,
        rng: &mut EntropyPool,
        now_ms: u64,
    ) -> Result<
        (
            String<MAX_AEGIS_TEXT_LEN>,
            String<MAX_AEGIS_TEXT_LEN>,
            [&'static str; 6],
            String<16>,
        ),
        NodeError,
    > {
        self.touch(now_ms);
        if self.rf_enabled {
            return Err(NodeError::RadioMustBeOff);
        }
        let u = self.vault.unlocked().ok_or(NodeError::Locked)?;
        let offer =
            PairingOffer::from_aegis_string(offer_str).map_err(|_| NodeError::InvalidPairingRecord)?;
        let sk = SigningKey::from_bytes(&u.core.ed25519_secret);
        let (resp_state, resp_msg, confirm_msg, sas, fp) =
            ResponderPairing::respond(&sk, &offer, rng)
                .map_err(|_| NodeError::InvalidPairingRecord)?;
        let resp_str = resp_msg
            .to_aegis_string()
            .map_err(|_| NodeError::InvalidPairingRecord)?;
        let conf_str = confirm_msg
            .to_aegis_string()
            .map_err(|_| NodeError::InvalidPairingRecord)?;
        self.pairing = Some(ActivePairing {
            started_at_ms: now_ms,
            phase: PairingPhase::Responder(resp_state),
        });
        Ok((resp_str, conf_str, sas, fp))
    }

    pub fn pair_import_response(
        &mut self,
        resp_str: &str,
        now_ms: u64,
    ) -> Result<(String<MAX_AEGIS_TEXT_LEN>, [&'static str; 6], String<16>), NodeError> {
        self.touch(now_ms);
        if self.rf_enabled {
            return Err(NodeError::RadioMustBeOff);
        }
        let resp = PairingResponse::from_aegis_string(resp_str)
            .map_err(|_| NodeError::InvalidPairingRecord)?;
        let ap = self.pairing.as_mut().ok_or(NodeError::NoActivePairing)?;
        if now_ms.saturating_sub(ap.started_at_ms) >= PAIRING_TTL_MS {
            self.pairing = None;
            return Err(NodeError::PairingExpired);
        }
        let init = match &mut ap.phase {
            PairingPhase::Initiator(i) => i,
            PairingPhase::Responder(_) => return Err(NodeError::BadRequest),
        };
        let (confirm, sas, fp) = init
            .process_response(&resp)
            .map_err(|_| NodeError::InvalidPairingRecord)?;
        let conf_str = confirm
            .to_aegis_string()
            .map_err(|_| NodeError::InvalidPairingRecord)?;
        Ok((conf_str, sas, fp))
    }

    pub fn pair_confirm(
        &mut self,
        confirm_str: &str,
        replace: bool,
        rng: &mut EntropyPool,
        now_ms: u64,
    ) -> Result<(u8, String<16>, [&'static str; 6]), NodeError> {
        self.touch(now_ms);
        if self.rf_enabled {
            return Err(NodeError::RadioMustBeOff);
        }
        if self.vault.unlocked().is_none() {
            return Err(NodeError::Locked);
        }
        let peer_confirm = PairingConfirm::from_aegis_string(confirm_str)
            .map_err(|_| NodeError::InvalidPairingRecord)?;
        let ap = self.pairing.as_mut().ok_or(NodeError::NoActivePairing)?;
        if now_ms.saturating_sub(ap.started_at_ms) >= PAIRING_TTL_MS {
            self.pairing = None;
            return Err(NodeError::PairingExpired);
        }
        let outcome: PairingOutcome = match &mut ap.phase {
            PairingPhase::Initiator(i) => i
                .finish(&peer_confirm)
                .map_err(|_| NodeError::InvalidPairingRecord)?,
            PairingPhase::Responder(r) => r
                .finish(&peer_confirm)
                .map_err(|_| NodeError::InvalidPairingRecord)?,
        };
        let fp = outcome.fingerprint_hex();
        let sas = outcome.sas_words;

        let u = self.vault.unlocked_mut().ok_or(NodeError::Locked)?;
        let existing_idx = u
            .contacts
            .iter()
            .position(|c| c.as_ref().is_some_and(|rec| ct_eq(&rec.peer_ed25519_pub, &outcome.peer_ed25519_pub)));
        let slot = match existing_idx {
            Some(idx) => {
                if !replace {
                    return Err(NodeError::DuplicateContact);
                }
                idx
            }
            None => u
                .contacts
                .iter()
                .position(|c| c.is_none())
                .ok_or(NodeError::NoFreeContactSlot)?,
        };

        let ratchet = RatchetState::from_pairing(&outcome).map_err(|_| NodeError::BadRequest)?;
        let contact_id = (slot + 1) as u8;
        u.contacts[slot] = Some(ContactRecord {
            contact_id,
            peer_ed25519_pub: outcome.peer_ed25519_pub,
            blocked: false,
            ratchet,
        });
        self.dup_rings[slot].clear();
        self.pending_sends[slot] = None;
        self.vault
            .save_contact(slot, &mut self.storage, rng)
            .map_err(map_vault_err)?;
        self.pairing = None;
        Ok((contact_id, fp, sas))
    }

    pub fn pair_abort(&mut self) {
        self.pairing = None;
    }

    pub fn block_contact(
        &mut self,
        contact_id: u8,
        blocked: bool,
        rng: &mut EntropyPool,
        now_ms: u64,
    ) -> Result<(), NodeError> {
        self.touch(now_ms);
        let slot = contact_slot(contact_id)?;
        let u = self.vault.unlocked_mut().ok_or(NodeError::Locked)?;
        let rec = u.contacts[slot].as_mut().ok_or(NodeError::ContactNotFound)?;
        rec.blocked = blocked;
        self.vault
            .save_contact(slot, &mut self.storage, rng)
            .map_err(map_vault_err)?;

        if blocked {
            if self.pending_sends[slot].take().is_some() {
                let _ = self.events.push(NodeEvent::TxResult {
                    contact_id,
                    status: TxOutcome::ContactBlocked,
                });
            }
            self.tx_queue.retain(|pkt| pkt.contact_id != Some(contact_id));
        }
        Ok(())
    }

    pub fn delete_contact(&mut self, contact_id: u8, now_ms: u64) -> Result<(), NodeError> {
        self.touch(now_ms);
        let slot = contact_slot(contact_id)?;
        self.pending_sends[slot] = None;
        self.dup_rings[slot].clear();
        self.tx_queue.retain(|pkt| pkt.contact_id != Some(contact_id));
        self.vault
            .delete_contact(slot, &mut self.storage)
            .map_err(map_vault_err)
    }

    pub fn send_text(
        &mut self,
        contact_id: u8,
        text: &[u8],
        rng: &mut EntropyPool,
        now_ms: u64,
    ) -> Result<(), NodeError> {
        self.touch(now_ms);
        if !self.radio_available {
            return Err(NodeError::RadioUnavailable);
        }
        if !self.rf_enabled {
            return Err(NodeError::RadioOff);
        }
        let unix_ms = self.current_unix_ms(now_ms).ok_or(NodeError::TimeUnset)?;
        if text.is_empty() || text.len() > MAX_TEXT_LEN || core::str::from_utf8(text).is_err() {
            return Err(NodeError::BadRequest);
        }
        let slot = contact_slot(contact_id)?;
        if self.pending_sends[slot].is_some() || self.tx_queue.is_full() {
            return Err(NodeError::Busy);
        }

        let epoch = (unix_ms / 1000 / 3600) as u32;
        let freq_hz = self.current_freq_hz(now_ms);

        let u = self.vault.unlocked_mut().ok_or(NodeError::Locked)?;
        let rec = u.contacts[slot].as_mut().ok_or(NodeError::ContactNotFound)?;
        if rec.blocked {
            return Err(NodeError::ContactBlocked);
        }

        let plan = rec
            .ratchet
            .ratchet_encrypt_step(rng)
            .map_err(|_| NodeError::RngFault)?;
        let mut dedup_id = [0u8; 4];
        rng.fill_bytes_checked(&mut dedup_id)
            .map_err(|_| NodeError::RngFault)?;

        let mut body_vec = Vec::<u8, MAX_TEXT_LEN>::new();
        body_vec
            .extend_from_slice(text)
            .map_err(|_| NodeError::BadRequest)?;
        let frame = seal_frame(
            plan.routing_tag,
            dedup_id,
            1,
            &plan.header_key,
            &plan.mk.0,
            plan.dh_pub,
            plan.pn,
            plan.n,
            epoch,
            &MessageBody::TextData(body_vec),
            rng,
        )
        .map_err(|_| NodeError::BadRequest)?;

        // Persist updated ratchet state BEFORE queueing RF transmission.
        self.vault
            .save_contact(slot, &mut self.storage, rng)
            .map_err(map_vault_err)?;

        self.relay.record_local_tx(&frame, now_ms);
        self.pending_sends[slot] = Some(PendingSend {
            contact_id,
            acked_tag: plan.routing_tag,
            acked_dedup: dedup_id,
            acked_n: plan.n,
            frame,
            attempts_sent: 1,
            next_retry_ms: now_ms + ACK_TIMEOUT_MS,
        });
        let _ = self.tx_queue.push(TxPacket {
            frame,
            is_ack_or_chaff: false,
            contact_id: Some(contact_id),
            tx_power_dbm: self.tx_power_dbm,
            preset: self.preset,
            freq_hz,
        });
        self.counters.tx_attempts = self.counters.tx_attempts.saturating_add(1);
        Ok(())
    }

    /// Processes a raw RF frame received by the radio driver.
    pub fn on_rf_frame(&mut self, raw: &[u8], rng: &mut EntropyPool, now_ms: u64) {
        if !self.rf_enabled {
            return;
        }
        let frame = match validate_outer_frame(raw) {
            Ok(f) => f,
            Err(_) => {
                self.counters.rx_crc_bad = self.counters.rx_crc_bad.saturating_add(1);
                return;
            }
        };

        let meta_relay_locked = self
            .vault
            .meta()
            .map(|m| m.relay_while_locked)
            .unwrap_or(false);

        if !self.vault.is_unlocked() {
            if meta_relay_locked {
                let _ = self.relay.observe_for_relay(frame, now_ms, rng);
            }
            return;
        }

        // 1. Check duplicate ciphertext ring first (handles re-ACK after lost ACK without retaining MK).
        let ct_digest = blake3_hash_chunks(&[&frame[OFF_ENC_HDR..OFF_CRC16]]);
        let mut dup_match: Option<(usize, u32)> = None;
        for slot in 0..MAX_CONTACTS {
            if let Some(orig_n) = self.dup_rings[slot].find_n(&ct_digest) {
                dup_match = Some((slot, orig_n));
                break;
            }
        }
        if let Some((slot, orig_n)) = dup_match {
            self.relay.cancel_if_addressed_to_us(frame);
            self.counters.replay_drop = self.counters.replay_drop.saturating_add(1);
            let is_blocked = self
                .vault
                .unlocked()
                .and_then(|u| u.contacts[slot].as_ref())
                .map(|c| c.blocked)
                .unwrap_or(true);
            if !is_blocked {
                let mut acked_tag = [0u8; 8];
                let mut acked_dedup = [0u8; 4];
                acked_tag.copy_from_slice(&frame[OFF_ROUTING_TAG..OFF_DEDUP_ID]);
                acked_dedup.copy_from_slice(&frame[OFF_DEDUP_ID..OFF_DEDUP_ID + 4]);
                let _ = self.queue_auth_ack(slot, acked_tag, acked_dedup, orig_n, rng, now_ms);
            }
            return;
        }

        // 2. O(1)-bounded routing_tag lookahead across paired contacts.
        let mut routing_tag = [0u8; 8];
        routing_tag.copy_from_slice(&frame[OFF_ROUTING_TAG..OFF_DEDUP_ID]);
        let mut dedup_id = [0u8; 4];
        dedup_id.copy_from_slice(&frame[OFF_DEDUP_ID..OFF_DEDUP_ID + 4]);

        let mut matched_slot: Option<usize> = None;
        let mut matched_body: Option<MessageBody> = None;
        let mut matched_n: u32 = 0;
        let mut matched_epoch: u32 = 0;
        let mut matched_blocked = false;
        let mut saw_tag_candidate = false;

        {
            let u = self.vault.unlocked_mut().unwrap();
            for slot in 0..MAX_CONTACTS {
                let Some(rec) = u.contacts[slot].as_mut() else {
                    continue;
                };
                let Ok(Some(plan)) = rec.ratchet.match_routing_tag(&routing_tag) else {
                    continue;
                };
                saw_tag_candidate = true;
                let expected_n = match plan.tag_match {
                    aegis_crypto::ratchet::TagMatch::CurrentChain { n }
                    | aegis_crypto::ratchet::TagMatch::NextHeaderStep { n }
                    | aegis_crypto::ratchet::TagMatch::Skipped { n, .. } => n,
                };
                let Ok((hdr, hdr_tag)) = open_header(frame, &plan.header_key, expected_n) else {
                    continue;
                };
                let Ok(mk) = rec
                    .ratchet
                    .derive_incoming_mk(&plan, &hdr.dh_pub, hdr.pn, hdr.n)
                else {
                    continue;
                };
                let Ok(body) = open_body(frame, &mk.0, hdr.n, &hdr_tag) else {
                    continue;
                };
                if rec
                    .ratchet
                    .commit_incoming(&plan, &hdr.dh_pub, hdr.pn, hdr.n)
                    .is_err()
                {
                    continue;
                }
                matched_slot = Some(slot);
                matched_body = Some(body);
                matched_n = hdr.n;
                matched_epoch = hdr.epoch;
                matched_blocked = rec.blocked;
                break;
            }
        }

        let Some(slot) = matched_slot else {
            if saw_tag_candidate {
                self.counters.auth_fail = self.counters.auth_fail.saturating_add(1);
            }
            // Blind transit relay if not addressed to us.
            let _ = self.relay.observe_for_relay(frame, now_ms, rng);
            return;
        };

        self.relay.cancel_if_addressed_to_us(frame);
        self.counters.rx_ok = self.counters.rx_ok.saturating_add(1);

        // Save updated ratchet state BEFORE emitting received event or ACK.
        if self
            .vault
            .save_contact(slot, &mut self.storage, rng)
            .is_err()
        {
            return;
        }

        if matched_blocked {
            return;
        }

        let contact_id = (slot + 1) as u8;
        match matched_body.as_ref().unwrap() {
            MessageBody::TextData(text) => {
                self.dup_rings[slot].insert(ct_digest, matched_n);
                let _ = self.events.push(NodeEvent::Received {
                    contact_id,
                    n: matched_n,
                    epoch: matched_epoch,
                    text: text.clone(),
                });
                let _ = self.queue_auth_ack(slot, routing_tag, dedup_id, matched_n, rng, now_ms);
            }
            MessageBody::AuthAck {
                acked_tag,
                acked_dedup,
                acked_n,
            } => {
                if let Some(ref ps) = self.pending_sends[slot] {
                    if ct_eq(&ps.acked_tag, acked_tag)
                        && ct_eq(&ps.acked_dedup, acked_dedup)
                        && ps.acked_n == *acked_n
                    {
                        self.pending_sends[slot] = None;
                        let _ = self.events.push(NodeEvent::TxResult {
                            contact_id,
                            status: TxOutcome::Acknowledged,
                        });
                    }
                }
            }
            MessageBody::RatchetSync | MessageBody::CoverChaff => {}
        }
    }

    pub fn tick(&mut self, rng: &mut EntropyPool, now_ms: u64) {
        // 1. Idle auto-lock.
        if let Some(u) = self.vault.unlocked() {
            let lock_ms = (u.core.rf_defaults.idle_lock_secs as u64).saturating_mul(1000);
            if lock_ms > 0 && now_ms.saturating_sub(self.last_activity_ms) >= lock_ms {
                self.lock(LockReason::Idle);
            }
        }

        // 2. Pairing TTL expiry.
        if let Some(ref ap) = self.pairing {
            if now_ms.saturating_sub(ap.started_at_ms) >= PAIRING_TTL_MS {
                self.pairing = None;
            }
        }

        if !self.rf_enabled {
            return;
        }

        let freq_hz = self.current_freq_hz(now_ms);

        // 3. Pending blind relay forwards.
        if let Some(fwd_frame) = self.relay.pop_due_forward(now_ms) {
            if !self.tx_queue.is_full() {
                let _ = self.tx_queue.push(TxPacket {
                    frame: fwd_frame,
                    is_ack_or_chaff: false,
                    contact_id: None,
                    tx_power_dbm: self.tx_power_dbm,
                    preset: self.preset,
                    freq_hz,
                });
                self.counters.forwards = self.counters.forwards.saturating_add(1);
                self.counters.tx_attempts = self.counters.tx_attempts.saturating_add(1);
            }
        }

        // 4. Send retries / timeouts.
        for slot in 0..MAX_CONTACTS {
            let mut timed_out_cid = None;
            if let Some(ref mut ps) = self.pending_sends[slot] {
                if now_ms >= ps.next_retry_ms {
                    if ps.attempts_sent < MAX_TX_ATTEMPTS {
                        if !self.tx_queue.is_full() {
                            ps.attempts_sent += 1;
                            ps.next_retry_ms = now_ms + ACK_TIMEOUT_MS;
                            self.relay.record_local_tx(&ps.frame, now_ms);
                            let _ = self.tx_queue.push(TxPacket {
                                frame: ps.frame,
                                is_ack_or_chaff: false,
                                contact_id: Some(ps.contact_id),
                                tx_power_dbm: self.tx_power_dbm,
                                preset: self.preset,
                                freq_hz,
                            });
                            self.counters.tx_attempts = self.counters.tx_attempts.saturating_add(1);
                        }
                    } else {
                        timed_out_cid = Some(ps.contact_id);
                    }
                }
            }
            if let Some(cid) = timed_out_cid {
                self.pending_sends[slot] = None;
                let _ = self.events.push(NodeEvent::TxResult {
                    contact_id: cid,
                    status: TxOutcome::Unconfirmed,
                });
            }
        }

        // 5. Opt-in Poisson-jittered Cover Traffic chaff.
        if self.cover_traffic && self.vault.is_unlocked() && now_ms >= self.next_cover_tx_ms {
            let mut jitter_raw = [0u8; 4];
            let mean_ms = (self.cover_mean_secs as u64) * 1000;
            let next_delta = if rng.fill_bytes_checked(&mut jitter_raw).is_ok() {
                let r = (u32::from_be_bytes(jitter_raw) % 1000) as u64;
                (mean_ms / 2) + (mean_ms * r) / 1000
            } else {
                mean_ms
            };
            self.next_cover_tx_ms = now_ms + next_delta.max(5_000);

            if !self.tx_queue.is_full() {
                if let Ok(chaff) = build_cover_chaff_frame(rng) {
                    let _ = self.tx_queue.push(TxPacket {
                        frame: chaff,
                        is_ack_or_chaff: true,
                        contact_id: None,
                        tx_power_dbm: self.tx_power_dbm,
                        preset: self.preset,
                        freq_hz,
                    });
                    self.counters.chaff_tx = self.counters.chaff_tx.saturating_add(1);
                    self.counters.tx_attempts = self.counters.tx_attempts.saturating_add(1);
                }
            }
        }
    }

    pub fn notify_tx_outcome(&mut self, ok: bool, contact_id: Option<u8>, channel_busy: bool) {
        if ok {
            self.counters.tx_ok = self.counters.tx_ok.saturating_add(1);
        } else if channel_busy {
            if let Some(cid) = contact_id {
                if let Ok(slot) = contact_slot(cid) {
                    if self.pending_sends[slot].take().is_some() {
                        let _ = self.events.push(NodeEvent::TxResult {
                            contact_id: cid,
                            status: TxOutcome::ChannelBusy,
                        });
                    }
                }
            }
        }
    }

    fn queue_auth_ack(
        &mut self,
        slot: usize,
        acked_tag: [u8; 8],
        acked_dedup: [u8; 4],
        acked_n: u32,
        rng: &mut EntropyPool,
        now_ms: u64,
    ) -> Result<(), NodeError> {
        let epoch = self
            .current_unix_ms(now_ms)
            .map(|ms| (ms / 1000 / 3600) as u32)
            .unwrap_or(0);
        let freq_hz = self.current_freq_hz(now_ms);
        let u = self.vault.unlocked_mut().ok_or(NodeError::Locked)?;
        let rec = u.contacts[slot].as_mut().ok_or(NodeError::ContactNotFound)?;
        let plan = rec
            .ratchet
            .ratchet_encrypt_step(rng)
            .map_err(|_| NodeError::RngFault)?;
        let mut dedup_id = [0u8; 4];
        rng.fill_bytes_checked(&mut dedup_id)
            .map_err(|_| NodeError::RngFault)?;
        let frame = seal_frame(
            plan.routing_tag,
            dedup_id,
            1,
            &plan.header_key,
            &plan.mk.0,
            plan.dh_pub,
            plan.pn,
            plan.n,
            epoch,
            &MessageBody::AuthAck {
                acked_tag,
                acked_dedup,
                acked_n,
            },
            rng,
        )
        .map_err(|_| NodeError::BadRequest)?;
        self.vault
            .save_contact(slot, &mut self.storage, rng)
            .map_err(map_vault_err)?;
        self.relay.record_local_tx(&frame, now_ms);
        let _ = self.tx_queue.push(TxPacket {
            frame,
            is_ack_or_chaff: true,
            contact_id: Some((slot + 1) as u8),
            tx_power_dbm: self.tx_power_dbm,
            preset: self.preset,
            freq_hz,
        });
        self.counters.tx_attempts = self.counters.tx_attempts.saturating_add(1);
        Ok(())
    }

    fn apply_vault_rf_preferences(&mut self) {
        if let Some(u) = self.vault.unlocked() {
            // Cold-boot TX power safety rule: always default to +2 dBm at boot/unlock!
            self.preset = u.core.rf_defaults.preset;
            self.cover_traffic = u.core.rf_defaults.cover_traffic;
            self.cover_mean_secs = u.core.rf_defaults.cover_mean_secs;
            self.active_mesh_rf_key = u.core.mesh_rf_key;
            if u.core.rf_defaults.fhss_enabled && u.core.mesh_rf_key.is_some() && self.time_valid {
                self.rf_mode = RfMode::Fhss;
            } else {
                self.rf_mode = RfMode::Fixed;
            }
        }
    }
}

fn contact_slot(contact_id: u8) -> Result<usize, NodeError> {
    if contact_id == 0 || contact_id as usize > MAX_CONTACTS {
        return Err(NodeError::BadRequest);
    }
    Ok((contact_id - 1) as usize)
}

fn map_vault_err(e: VaultError) -> NodeError {
    match e {
        VaultError::NotProvisioned => NodeError::NotProvisioned,
        VaultError::AlreadyProvisioned => NodeError::AlreadyProvisioned,
        VaultError::Locked => NodeError::Locked,
        VaultError::UnlockFailed => NodeError::UnlockFailed,
        VaultError::VaultWiped => NodeError::VaultWiped,
        VaultError::StorageFault => NodeError::StorageFault,
        VaultError::InvalidInput => NodeError::BadRequest,
        VaultError::NoFreeContactSlot => NodeError::NoFreeContactSlot,
        VaultError::ContactNotFound => NodeError::ContactNotFound,
        VaultError::Crypto(_) => NodeError::RngFault,
    }
}
