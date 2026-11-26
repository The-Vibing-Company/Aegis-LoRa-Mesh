use aegis_crypto::{csprng::EntropyPool, kdf::ct_eq};
use heapless::Vec;

use crate::frame::{
    decrement_hop_and_recompute_crc, FRAME_LEN, OFF_CRC16, OFF_DEDUP_ID, OFF_HOP_BUDGET,
    OFF_PROTO_VER,
};

pub const RELAY_CACHE_CAP: usize = 64;
pub const RELAY_PENDING_CAP: usize = 4;
pub const RELAY_CACHE_TTL_MS: u64 = 8_000;
pub const RELAY_JITTER_MIN_MS: u64 = 100;
pub const RELAY_JITTER_MAX_MS: u64 = 300;

/// Computes the 32-byte relay deduplication digest over all immutable frame bytes
/// (excluding mutable `hop_budget` at offset 12 and outer `crc16` at 246..248).
pub fn relay_digest(frame: &[u8; FRAME_LEN]) -> [u8; 32] {
    let mut hasher = blake3::Hasher::new();
    hasher.update(&frame[..OFF_HOP_BUDGET]);
    hasher.update(&frame[OFF_PROTO_VER..OFF_CRC16]);
    *hasher.finalize().as_bytes()
}

#[derive(Clone, Copy)]
struct CacheEntry {
    occupied: bool,
    local_originated: bool,
    digest: [u8; 32],
    first_seen_ms: u64,
    lowest_hop_seen: u8,
}

impl Default for CacheEntry {
    fn default() -> Self {
        Self {
            occupied: false,
            local_originated: false,
            digest: [0u8; 32],
            first_seen_ms: 0,
            lowest_hop_seen: 0xff,
        }
    }
}

#[derive(Clone)]
pub struct PendingForward {
    pub digest: [u8; 32],
    pub frame: [u8; FRAME_LEN],
    pub forward_at_ms: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RelayObservation {
    LocalEchoIgnored,
    DuplicateSameOrHigherHop,
    DuplicateLowerHopCanceledPending,
    NoHopsRemaining,
    ScheduledForward { forward_at_ms: u64 },
}

/// Zero-trust, fixed-capacity managed-flooding relay engine.
pub struct RelayEngine {
    cache: [CacheEntry; RELAY_CACHE_CAP],
    pending: Vec<PendingForward, RELAY_PENDING_CAP>,
}

impl Default for RelayEngine {
    fn default() -> Self {
        Self::new()
    }
}

impl RelayEngine {
    pub fn new() -> Self {
        Self {
            cache: [CacheEntry::default(); RELAY_CACHE_CAP],
            pending: Vec::new(),
        }
    }

    /// Marks an outbound locally generated frame so its echo is never relayed.
    pub fn record_local_tx(&mut self, frame: &[u8; FRAME_LEN], now_ms: u64) {
        let digest = relay_digest(frame);
        self.insert_or_update(digest, now_ms, 0, true);
    }

    /// Processes a structurally validated frame arriving over RF for potential blind relaying.
    pub fn observe_for_relay(
        &mut self,
        frame: &[u8; FRAME_LEN],
        now_ms: u64,
        rng: &mut EntropyPool,
    ) -> RelayObservation {
        self.expire_cache(now_ms);
        let digest = relay_digest(frame);
        let hop = frame[OFF_HOP_BUDGET];

        if let Some(slot) = self.find_entry(&digest) {
            if self.cache[slot].local_originated {
                return RelayObservation::LocalEchoIgnored;
            }
            let prev_hop = self.cache[slot].lowest_hop_seen;
            if hop < prev_hop {
                self.cache[slot].lowest_hop_seen = hop;
                let before = self.pending.len();
                self.pending.retain(|p| !ct_eq(&p.digest, &digest));
                if self.pending.len() < before {
                    return RelayObservation::DuplicateLowerHopCanceledPending;
                }
            }
            return RelayObservation::DuplicateSameOrHigherHop;
        }

        self.insert_or_update(digest, now_ms, hop, false);

        if hop == 0 {
            return RelayObservation::NoHopsRemaining;
        }

        let mut fwd = *frame;
        if decrement_hop_and_recompute_crc(&mut fwd).is_err() {
            return RelayObservation::NoHopsRemaining;
        }

        let span = (RELAY_JITTER_MAX_MS - RELAY_JITTER_MIN_MS + 1) as u32;
        let mut b = [0u8; 4];
        let rand_offset = if rng.fill_bytes_checked(&mut b).is_ok() {
            (u32::from_be_bytes(b) % span) as u64
        } else {
            50
        };
        let forward_at_ms = now_ms + RELAY_JITTER_MIN_MS + rand_offset;

        if self
            .pending
            .push(PendingForward {
                digest,
                frame: fwd,
                forward_at_ms,
            })
            .is_ok()
        {
            RelayObservation::ScheduledForward { forward_at_ms }
        } else {
            RelayObservation::DuplicateSameOrHigherHop
        }
    }

    /// Cancels any pending forward matching a frame that was just authenticated locally as an endpoint.
    pub fn cancel_if_addressed_to_us(&mut self, frame: &[u8; FRAME_LEN]) {
        let digest = relay_digest(frame);
        self.pending.retain(|p| !ct_eq(&p.digest, &digest));
    }

    pub fn next_forward_deadline_ms(&self) -> Option<u64> {
        self.pending.iter().map(|p| p.forward_at_ms).min()
    }

    pub fn pop_due_forward(&mut self, now_ms: u64) -> Option<[u8; FRAME_LEN]> {
        let idx = self
            .pending
            .iter()
            .position(|p| now_ms >= p.forward_at_ms)?;
        let item = self.pending.remove(idx);
        Some(item.frame)
    }

    pub fn clear_pending(&mut self) {
        self.pending.clear();
    }

    fn expire_cache(&mut self, now_ms: u64) {
        for entry in &mut self.cache {
            if entry.occupied && now_ms.saturating_sub(entry.first_seen_ms) >= RELAY_CACHE_TTL_MS {
                entry.occupied = false;
            }
        }
    }

    fn find_entry(&self, digest: &[u8; 32]) -> Option<usize> {
        self.cache
            .iter()
            .position(|e| e.occupied && ct_eq(&e.digest, digest))
    }

    fn insert_or_update(&mut self, digest: [u8; 32], now_ms: u64, hop: u8, local: bool) {
        if let Some(idx) = self.find_entry(&digest) {
            if local {
                self.cache[idx].local_originated = true;
            }
            if hop < self.cache[idx].lowest_hop_seen {
                self.cache[idx].lowest_hop_seen = hop;
            }
            return;
        }
        let target = if let Some(empty) = self.cache.iter().position(|e| !e.occupied) {
            empty
        } else {
            // Oldest first_seen_ms eviction.
            let mut oldest_idx = 0;
            let mut oldest_ts = u64::MAX;
            for (i, e) in self.cache.iter().enumerate() {
                if e.first_seen_ms < oldest_ts {
                    oldest_ts = e.first_seen_ms;
                    oldest_idx = i;
                }
            }
            oldest_idx
        };
        self.cache[target] = CacheEntry {
            occupied: true,
            local_originated: local,
            digest,
            first_seen_ms: now_ms,
            lowest_hop_seen: hop,
        };
    }

    pub fn dedup_id_of(frame: &[u8; FRAME_LEN]) -> [u8; 4] {
        [
            frame[OFF_DEDUP_ID],
            frame[OFF_DEDUP_ID + 1],
            frame[OFF_DEDUP_ID + 2],
            frame[OFF_DEDUP_ID + 3],
        ]
    }
}
