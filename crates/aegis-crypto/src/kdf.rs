use argon2::{Algorithm, Argon2, Block, Params, Version};
use hkdf::Hkdf;
use hmac::{Hmac, Mac};
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;
use zeroize::Zeroize;

use crate::CryptoError;

pub type HmacSha256 = Hmac<Sha256>;

/// Argon2id parameters tuned for RP2350 SRAM (64 KiB workspace, 4 passes, 1 lane).
pub const ARGON2_M_COST_KIB: u32 = 64;
pub const ARGON2_T_COST: u32 = 4;
pub const ARGON2_P_COST: u32 = 1;
pub const ARGON2_BLOCKS: usize = ARGON2_M_COST_KIB as usize;

/// Constant-time byte slice equality.
#[inline]
pub fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    a.ct_eq(b).into()
}

/// Domain-separated HKDF-SHA256 extraction + expansion.
pub fn hkdf_sha256<const N: usize>(
    salt: Option<&[u8]>,
    ikm: &[u8],
    info: &[u8],
) -> Result<[u8; N], CryptoError> {
    let hk = Hkdf::<Sha256>::new(salt, ikm);
    let mut out = [0u8; N];
    hk.expand(info, &mut out).map_err(|_| CryptoError::KdfFailed)?;
    Ok(out)
}

/// HMAC-SHA256 over multiple ordered chunks.
pub fn hmac_sha256_chunks(key: &[u8], chunks: &[&[u8]]) -> Result<[u8; 32], CryptoError> {
    let mut mac = <HmacSha256 as Mac>::new_from_slice(key).map_err(|_| CryptoError::InvalidKey)?;
    for chunk in chunks {
        mac.update(chunk);
    }
    Ok(mac.finalize().into_bytes().into())
}

/// Keyed BLAKE3 PRF over multiple ordered chunks.
pub fn blake3_keyed_chunks(key: &[u8; 32], chunks: &[&[u8]]) -> [u8; 32] {
    let mut hasher = blake3::Hasher::new_keyed(key);
    for chunk in chunks {
        hasher.update(chunk);
    }
    *hasher.finalize().as_bytes()
}

/// Unkeyed BLAKE3 digest over ordered chunks.
pub fn blake3_hash_chunks(chunks: &[&[u8]]) -> [u8; 32] {
    let mut hasher = blake3::Hasher::new();
    for chunk in chunks {
        hasher.update(chunk);
    }
    *hasher.finalize().as_bytes()
}

/// Derives a 32-byte Key Encryption Key using zero-heap Argon2id bound to `salt` and `chip_uid`.
#[inline(never)]
pub fn derive_vault_kek(
    pin: &[u8],
    salt: &[u8; 32],
    chip_uid: &[u8; 8],
) -> Result<[u8; 32], CryptoError> {
    let mut bound_salt = [0u8; 40];
    bound_salt[..32].copy_from_slice(salt);
    bound_salt[32..].copy_from_slice(chip_uid);

    let params = Params::new(ARGON2_M_COST_KIB, ARGON2_T_COST, ARGON2_P_COST, Some(32))
        .map_err(|_| CryptoError::KdfFailed)?;
    let ctx = Argon2::new(Algorithm::Argon2id, Version::V0x13, params);
    let mut blocks = [Block::default(); ARGON2_BLOCKS];
    let mut out = [0u8; 32];
    let res = ctx.hash_password_into_with_memory(pin, &bound_salt, &mut out, &mut blocks);
    for blk in &mut blocks {
        blk.zeroize();
    }
    bound_salt.zeroize();
    res.map_err(|_| CryptoError::KdfFailed)?;
    Ok(out)
}

/// Derives the constant-time duress PIN verifier bound to the same salt and chip UID.
pub fn derive_duress_verifier(
    duress_pin: &[u8],
    salt: &[u8; 32],
    chip_uid: &[u8; 8],
) -> Result<[u8; 32], CryptoError> {
    let mut duress_salt = [0u8; 32];
    let mut h = Sha256::new();
    h.update(b"AEGIS-DURESS-SALT-v1");
    h.update(salt);
    duress_salt.copy_from_slice(&h.finalize());
    let mut kek = derive_vault_kek(duress_pin, &duress_salt, chip_uid)?;
    let verifier = blake3_keyed_chunks(&kek, &[b"AEGIS-DURESS-VERIFY-v1", chip_uid]);
    kek.zeroize();
    duress_salt.zeroize();
    Ok(verifier)
}
