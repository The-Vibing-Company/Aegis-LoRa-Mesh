use aegis_crypto::kdf::blake3_keyed_chunks;

/// US 915 MHz ISM band parameters (50 non-overlapping 500 kHz channels).
pub const FIXED_FREQ_HZ: u32 = 915_000_000;
pub const FHSS_NUM_CHANNELS: u8 = 50;
pub const FHSS_BASE_FREQ_HZ: u32 = 902_500_000;
pub const FHSS_CHANNEL_STEP_HZ: u32 = 500_000;
pub const FHSS_SLOT_MS: u64 = 2_000;
pub const FHSS_TX_GUARD_MS: u64 = 150;

/// Returns the current 2-second FHSS slot index for `unix_ms`.
#[inline]
pub fn slot_for_unix_ms(unix_ms: u64) -> u64 {
    unix_ms / FHSS_SLOT_MS
}

/// Computes the deterministic `(channel_index, frequency_hz)` for a given `mesh_rf_key` and slot.
pub fn channel_for_slot(mesh_rf_key: &[u8; 32], slot: u64) -> (u8, u32) {
    let digest = blake3_keyed_chunks(mesh_rf_key, &[b"AEGIS-FHSS-v2", &slot.to_be_bytes()]);
    let raw = u32::from_be_bytes([digest[0], digest[1], digest[2], digest[3]]);
    let ch = (raw % (FHSS_NUM_CHANNELS as u32)) as u8;
    let freq_hz = FHSS_BASE_FREQ_HZ + (ch as u32) * FHSS_CHANNEL_STEP_HZ;
    (ch, freq_hz)
}

/// Returns `true` if there is enough time left in the current 2 s slot to start a TX cleanly.
#[inline]
pub fn can_tx_in_slot(unix_ms: u64) -> bool {
    let elapsed_in_slot = unix_ms % FHSS_SLOT_MS;
    FHSS_SLOT_MS - elapsed_in_slot >= FHSS_TX_GUARD_MS
}

/// Milliseconds until the next FHSS slot boundary.
#[inline]
pub fn ms_until_next_slot(unix_ms: u64) -> u64 {
    FHSS_SLOT_MS - (unix_ms % FHSS_SLOT_MS)
}
