#![no_std]
#![forbid(unsafe_code)]

//! Clean-room zero-metadata wire frame codec, blind managed-flood relay engine,
//! and 50-channel US 902-928 MHz FHSS scheduler for AEGIS-LoRa.

pub mod fhss;
pub mod frame;
pub mod relay;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProtoError {
    InvalidLength,
    InvalidVersion,
    InvalidCrc,
    InvalidHops,
    InvalidBodyType,
    TextTooLong,
    AeadFailed,
    Crypto(aegis_crypto::CryptoError),
}

impl From<aegis_crypto::CryptoError> for ProtoError {
    fn from(e: aegis_crypto::CryptoError) -> Self {
        Self::Crypto(e)
    }
}
