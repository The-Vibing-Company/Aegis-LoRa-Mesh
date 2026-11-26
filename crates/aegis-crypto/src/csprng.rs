use rand_chacha::ChaCha20Rng;
use rand_core::{CryptoRng, RngCore, SeedableRng};
use sha2::{Digest, Sha256};
use zeroize::{Zeroize, ZeroizeOnDrop};

use crate::CryptoError;

/// Fail-closed CSPRNG pool backed by ChaCha20Rng and seeded from hardware TRNG.
#[derive(Zeroize, ZeroizeOnDrop)]
pub struct EntropyPool {
    #[zeroize(skip)]
    rng: ChaCha20Rng,
    state_mix: [u8; 32],
    seeded: bool,
    faulted: bool,
    draws_since_reseed: u32,
}

impl EntropyPool {
    /// Creates an unseeded, fail-closed entropy pool.
    pub fn new_unseeded() -> Self {
        Self {
            rng: ChaCha20Rng::from_seed([0u8; 32]),
            state_mix: [0u8; 32],
            seeded: false,
            faulted: false,
            draws_since_reseed: 0,
        }
    }

    /// Seeds or reseeds the pool from a 32-byte hardware TRNG sample.
    /// Rejects all-zero inputs as a hardware entropy fault.
    pub fn reseed(&mut self, trng_seed: &[u8; 32]) -> Result<(), CryptoError> {
        if trng_seed.iter().all(|&b| b == 0) {
            self.mark_faulted();
            return Err(CryptoError::RngFaulted);
        }
        let mut hasher = Sha256::new();
        hasher.update(b"AEGIS-CSPRNG-RESEED-v2");
        if self.seeded {
            let mut prev = [0u8; 32];
            self.rng.fill_bytes(&mut prev);
            hasher.update(prev);
            prev.zeroize();
            hasher.update(self.state_mix);
        }
        hasher.update(trng_seed);
        let mixed: [u8; 32] = hasher.finalize().into();
        self.state_mix = mixed;
        self.rng = ChaCha20Rng::from_seed(mixed);
        self.seeded = true;
        self.faulted = false;
        self.draws_since_reseed = 0;
        Ok(())
    }

    /// Marks the pool faulted and scrubs internal mixing state.
    pub fn mark_faulted(&mut self) {
        self.faulted = true;
        self.seeded = false;
        self.state_mix.zeroize();
        self.rng = ChaCha20Rng::from_seed([0u8; 32]);
    }

    pub fn is_ready(&self) -> bool {
        self.seeded && !self.faulted
    }

    pub fn needs_reseed(&self) -> bool {
        !self.seeded || self.draws_since_reseed >= 512
    }

    pub fn fill_bytes_checked(&mut self, dest: &mut [u8]) -> Result<(), CryptoError> {
        if self.faulted {
            return Err(CryptoError::RngFaulted);
        }
        if !self.seeded {
            return Err(CryptoError::RngNotSeeded);
        }
        self.rng.fill_bytes(dest);
        self.draws_since_reseed = self.draws_since_reseed.saturating_add(1);
        Ok(())
    }
}

impl RngCore for EntropyPool {
    fn next_u32(&mut self) -> u32 {
        assert!(self.is_ready(), "EntropyPool used before seeding or after fault");
        self.draws_since_reseed = self.draws_since_reseed.saturating_add(1);
        self.rng.next_u32()
    }

    fn next_u64(&mut self) -> u64 {
        assert!(self.is_ready(), "EntropyPool used before seeding or after fault");
        self.draws_since_reseed = self.draws_since_reseed.saturating_add(1);
        self.rng.next_u64()
    }

    fn fill_bytes(&mut self, dest: &mut [u8]) {
        assert!(self.is_ready(), "EntropyPool used before seeding or after fault");
        self.draws_since_reseed = self.draws_since_reseed.saturating_add(1);
        self.rng.fill_bytes(dest);
    }

    fn try_fill_bytes(&mut self, dest: &mut [u8]) -> Result<(), rand_core::Error> {
        if !self.is_ready() {
            return Err(rand_core::Error::from(core::num::NonZeroU32::new(1).unwrap()));
        }
        self.draws_since_reseed = self.draws_since_reseed.saturating_add(1);
        self.rng.try_fill_bytes(dest)
    }
}

impl CryptoRng for EntropyPool {}
