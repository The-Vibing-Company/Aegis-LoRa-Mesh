#![no_std]
#![forbid(unsafe_code)]

//! Clean-room `no_std` cryptographic core for AEGIS-LoRa.
//!
//! Provides:
//! - Hardware-seeded `ChaCha20Rng` CSPRNG pool (`csprng`)
//! - Domain-separated HKDF-SHA256, BLAKE3 PRF, and zero-heap Argon2id (`kdf`)
//! - Hybrid post-quantum ML-KEM-768 + X25519 + Ed25519 in-person pairing (`pairing`)
//! - Signal-style header-encrypted Double Ratchet with one-time routing tags (`ratchet`)

pub mod csprng;
pub mod kdf;
pub mod pairing;
pub mod ratchet;

pub use ed25519_dalek::SigningKey;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CryptoError {
    RngNotSeeded,
    RngFaulted,
    InvalidKey,
    NonContributorySharedSecret,
    InvalidFormat,
    InvalidVersion,
    InvalidSignature,
    InvalidMac,
    DecryptionFailed,
    KdfFailed,
    BufferTooSmall,
    ReplayOrUnknownTag,
    TooManySkippedMessages,
}
