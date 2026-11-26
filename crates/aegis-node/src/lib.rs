#![no_std]
#![forbid(unsafe_code)]

//! Transport-independent AEGIS-LoRa node state machine (`no_std`, zero heap).

pub mod engine;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NodeError {
    NotProvisioned,
    AlreadyProvisioned,
    Locked,
    UnlockFailed,
    VaultWiped,
    StorageFault,
    RadioMustBeOff,
    RadioUnavailable,
    RadioOff,
    TimeUnset,
    TimeRollback,
    ContactBlocked,
    ContactNotFound,
    NoFreeContactSlot,
    DuplicateContact,
    Busy,
    BadRequest,
    RngFault,
    PairingExpired,
    NoActivePairing,
    InvalidPairingRecord,
    MissingMeshRfKey,
}
