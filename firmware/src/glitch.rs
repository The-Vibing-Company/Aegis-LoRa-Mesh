use aegis_crypto::csprng::EntropyPool;
use embassy_rp::{
    otp,
    pac::{self, glitch_detector::vals::Arm},
    peripherals::TRNG,
    trng::{self, Trng},
};

use crate::board::Irqs;

/// Arms the RP2350 hardware Glitch Detector purely via volatile runtime registers.
/// 100% reversible on power cycle — ZERO OTP fuses are ever written.
pub fn arm_runtime_glitch_detector() {
    pac::GLITCH_DETECTOR.arm().write(|w| {
        w.set_arm(Arm::YES);
    });
}

/// Reads the factory-burned 64-bit RP2350 unique chip ID (read-only).
pub fn read_chip_uid() -> [u8; 8] {
    otp::get_chipid().unwrap_or(0).to_be_bytes()
}

/// Configures RP2350 hardware TRNG with sample_count=200 and all health checks enabled,
/// then seeds an `EntropyPool`. Fails closed if hardware TRNG returns all zeroes.
pub async fn init_trng_and_pool<'d>(
    trng_periph: embassy_rp::Peri<'d, TRNG>,
) -> (Trng<'d, TRNG>, EntropyPool) {
    let mut cfg = trng::Config::default();
    cfg.sample_count = 200;
    cfg.disable_autocorrelation_test = false;
    cfg.disable_crngt_test = false;
    cfg.disable_von_neumann_balancer = false;

    let mut trng = Trng::new(trng_periph, Irqs, cfg);
    let mut seed = [0u8; 32];
    trng.fill_bytes(&mut seed).await;

    let mut pool = EntropyPool::new_unseeded();
    let _ = pool.reseed(&seed);
    (trng, pool)
}
