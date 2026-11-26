#![no_std]
#![forbid(unsafe_code)]

//! Clean-room encrypted flash vault (`aegis-vault`) for AEGIS-LoRa.
//!
//! Security model:
//! - Only `VaultMeta` (salt, failed-unlock counter, constant-time duress verifier,
//!   armed-next-boot & locked-relay booleans) is unencrypted.
//! - Node identity private key, `mesh_rf_key`, RF preferences, and every paired
//!   contact's Double Ratchet state live inside AEAD-encrypted records under an
//!   Argon2id RAM-only KEK bound to `salt || chip_uid`.
//! - Brute-force PIN failures auto-wipe the entire flash region at threshold.
//! - Entering the silent Duress PIN atomically wipes the real vault and presents
//!   a clean empty decoy vault without signaling duress.

pub mod vault;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VaultError {
    NotProvisioned,
    AlreadyProvisioned,
    Locked,
    UnlockFailed,
    VaultWiped,
    StorageFault,
    InvalidInput,
    NoFreeContactSlot,
    ContactNotFound,
    Crypto(aegis_crypto::CryptoError),
}

impl From<aegis_crypto::CryptoError> for VaultError {
    fn from(e: aegis_crypto::CryptoError) -> Self {
        Self::Crypto(e)
    }
}
