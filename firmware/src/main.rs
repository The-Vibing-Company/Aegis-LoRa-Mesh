#![no_std]
#![no_main]

mod board;
mod glitch;
mod radio;
mod runtime;
mod storage;
mod usb;

use aegis_node::engine::NodeEngine;
use aegis_vault::vault::BufferedVaultStorage;
use embassy_executor::Spawner;
use embassy_time::Instant;
use panic_probe as _;
use static_cell::StaticCell;

use crate::runtime::RuntimeState;

static RUNTIME_STATE: StaticCell<RuntimeState> = StaticCell::new();

#[embassy_executor::main]
async fn main(spawner: Spawner) {
    // 1. Arm RP2350 runtime Glitch Detector immediately (100% reversible, zero OTP writes).
    glitch::arm_runtime_glitch_detector();

    let p = embassy_rp::init(Default::default());
    let chip_uid = glitch::read_chip_uid();

    // 2. Initialize hardware TRNG (sample_count=200) and fail-closed ChaCha20 CSPRNG pool.
    let (trng, rng) = glitch::init_trng_and_pool(p.TRNG).await;

    // 3. Load encrypted flash vault records & safely consume one-shot armed_next_boot flag.
    let mut flash = storage::FlashVaultStore::new(p.FLASH, p.DMA_CH2);
    let mut buffered = BufferedVaultStorage::new();
    let armed_boot = flash.load_into(&mut buffered).await;

    // 4. Spawn radio task (or radio-free stub) and probe SX1276 RegVersion.
    #[cfg(feature = "radio")]
    let radio_probe = {
        let pins = radio::hw::RadioPins {
            spi0: p.SPI0,
            sck: p.PIN_18,
            mosi: p.PIN_19,
            miso: p.PIN_16,
            cs: p.PIN_17,
            rst: p.PIN_20,
            dio0: p.PIN_21,
            dma_tx: p.DMA_CH0,
            dma_rx: p.DMA_CH1,
        };
        spawner.spawn(radio::hw::radio_task(pins).unwrap());
        match radio::RADIO_EVT_CH.receive().await {
            radio::RadioEvent::Probe {
                version,
                available,
                dio0_ok,
                stage,
            } => (available, version, dio0_ok, stage),
            _ => (false, 0, false, "no_probe"),
        }
    };

    #[cfg(not(feature = "radio"))]
    let radio_probe = {
        spawner.spawn(radio::radio_task().unwrap());
        match radio::RADIO_EVT_CH.receive().await {
            radio::RadioEvent::Probe {
                version,
                available,
                dio0_ok,
                stage,
            } => (available, version, dio0_ok, stage),
            _ => (false, 0, false, "no_probe"),
        }
    };
    let (radio_available, radio_version, radio_dio0_ok, radio_stage) = radio_probe;

    // 5. Initialize NodeEngine in .bss static cell (never on async task stack).
    let now_ms = Instant::now().as_millis();
    let state = RUNTIME_STATE.init(RuntimeState {
        engine: NodeEngine::new(chip_uid, buffered, radio_available, armed_boot, now_ms),
        rng,
        radio_version,
        radio_dio0_ok,
        radio_stage,
        pending_send_req_id: [None; 16],
        pending_reboot: None,
    });

    // 6. Initialize USB CDC (zero WiFi/BLE) and spawn device/CDC/runtime tasks.
    let usb_handle = usb::init_usb(p.USB, &chip_uid);
    spawner.spawn(usb::usb_device_task(usb_handle.dev).unwrap());
    spawner.spawn(usb::usb_cdc_task(usb_handle.cdc).unwrap());
    spawner.spawn(runtime::runtime_task(state, flash, trng).unwrap());
}
