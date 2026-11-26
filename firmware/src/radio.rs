use aegis_node::engine::TxPacket;
use aegis_proto::frame::{ModemPreset, FRAME_LEN};
use embassy_sync::{blocking_mutex::raw::CriticalSectionRawMutex, channel::Channel};

#[allow(dead_code)]
pub enum RadioCommand {
    Transmit(TxPacket),
    SetConfig {
        enabled: bool,
        freq_hz: u32,
        preset: ModemPreset,
    },
}

#[allow(dead_code)]
pub enum RadioEvent {
    Probe {
        version: u8,
        available: bool,
        dio0_ok: bool,
        stage: &'static str,
    },
    Frame([u8; FRAME_LEN]),
    TxDone {
        ok: bool,
        contact_id: Option<u8>,
        channel_busy: bool,
    },
}

pub static RADIO_CMD_CH: Channel<CriticalSectionRawMutex, RadioCommand, 8> = Channel::new();
pub static RADIO_EVT_CH: Channel<CriticalSectionRawMutex, RadioEvent, 8> = Channel::new();

#[cfg(not(feature = "radio"))]
#[embassy_executor::task]
pub async fn radio_task() {
    RADIO_EVT_CH
        .send(RadioEvent::Probe {
            version: 0,
            available: false,
            dio0_ok: false,
            stage: "disabled",
        })
        .await;
}

#[cfg(feature = "radio")]
pub mod hw {
    use super::*;
    use embassy_futures::select::{select, Either};
    use embassy_rp::{
        gpio::{Input, Level, Output, Pull},
        peripherals::{DMA_CH0, DMA_CH1, PIN_16, PIN_17, PIN_18, PIN_19, PIN_20, PIN_21, SPI0},
        spi::{Config as SpiConfig, Spi},
    };
    use embassy_time::{with_timeout, Delay, Duration, Instant, Timer};
    use embedded_hal_async::spi::SpiDevice;
    use embedded_hal_bus::spi::ExclusiveDevice;
    use lora_phy::{
        iv::GenericSx127xInterfaceVariant,
        mod_params::{Bandwidth, CodingRate, RxMode, SpreadingFactor},
        sx127x::{Config as Sx127xConfig, Sx1276, Sx127x},
        LoRa,
    };

    use crate::board::Irqs;

    pub struct RadioPins<'d> {
        pub spi0: embassy_rp::Peri<'d, SPI0>,
        pub sck: embassy_rp::Peri<'d, PIN_18>,
        pub mosi: embassy_rp::Peri<'d, PIN_19>,
        pub miso: embassy_rp::Peri<'d, PIN_16>,
        pub cs: embassy_rp::Peri<'d, PIN_17>,
        pub rst: embassy_rp::Peri<'d, PIN_20>,
        pub dio0: embassy_rp::Peri<'d, PIN_21>,
        pub dma_tx: embassy_rp::Peri<'d, DMA_CH0>,
        pub dma_rx: embassy_rp::Peri<'d, DMA_CH1>,
    }

    fn preset_params(preset: ModemPreset) -> (SpreadingFactor, Bandwidth, CodingRate) {
        match preset {
            ModemPreset::Fast => (SpreadingFactor::_7, Bandwidth::_500KHz, CodingRate::_4_5),
            ModemPreset::Balanced => (SpreadingFactor::_9, Bandwidth::_500KHz, CodingRate::_4_5),
            ModemPreset::Long => (SpreadingFactor::_10, Bandwidth::_500KHz, CodingRate::_4_5),
        }
    }

    #[embassy_executor::task]
    pub async fn radio_task(pins: RadioPins<'static>) {
        let mut spi_cfg = SpiConfig::default();
        spi_cfg.frequency = 1_000_000;

        let spi = Spi::new(
            pins.spi0,
            pins.sck,
            pins.mosi,
            pins.miso,
            pins.dma_tx,
            pins.dma_rx,
            Irqs,
            spi_cfg,
        );
        let cs = Output::new(pins.cs, Level::High);
        let mut spi_dev = match ExclusiveDevice::new(spi, cs, Delay) {
            Ok(d) => d,
            Err(_) => {
                RADIO_EVT_CH
                    .send(RadioEvent::Probe {
                        version: 0,
                        available: false,
                        dio0_ok: false,
                        stage: "spi_init_err",
                    })
                    .await;
                return;
            }
        };

        let mut rst = Output::new(pins.rst, Level::High);
        rst.set_low();
        Timer::after(Duration::from_millis(10)).await;
        rst.set_high();
        Timer::after(Duration::from_millis(10)).await;

        // Probe SX1276 RegVersion (0x42 -> 0x12).
        let mut reg_buf = [0x42u8, 0x00u8];
        let reg_ver = if spi_dev.transfer_in_place(&mut reg_buf).await.is_ok() {
            reg_buf[1]
        } else {
            0
        };

        if reg_ver != 0x12 {
            RADIO_EVT_CH
                .send(RadioEvent::Probe {
                    version: reg_ver,
                    available: false,
                    dio0_ok: false,
                    stage: "no_sx1276",
                })
                .await;
            return;
        }

        let dio0 = Input::new(pins.dio0, Pull::Down);
        let iv = match GenericSx127xInterfaceVariant::new(rst, dio0, None, None) {
            Ok(iv) => iv,
            Err(_) => {
                RADIO_EVT_CH
                    .send(RadioEvent::Probe {
                        version: reg_ver,
                        available: false,
                        dio0_ok: false,
                        stage: "iv_init_err",
                    })
                    .await;
                return;
            }
        };
        let sx = Sx127x::new(
            spi_dev,
            iv,
            Sx127xConfig {
                chip: Sx1276,
                tcxo_used: false,
                tx_boost: true,
                rx_boost: false,
            },
        );
        let mut lora = match LoRa::new(sx, false, Delay).await {
            Ok(l) => l,
            Err(_) => {
                RADIO_EVT_CH
                    .send(RadioEvent::Probe {
                        version: reg_ver,
                        available: false,
                        dio0_ok: false,
                        stage: "lora_init_err",
                    })
                    .await;
                return;
            }
        };

        // Passive (RX-only, zero TX) CAD self-test: SX1276 raises CadDone on DIO0 within a few ms.
        // If GP21 never sees it, the G0/DIO0 wire (or its solder joint) is open.
        let dio0_ok = match lora.create_modulation_params(
            SpreadingFactor::_7,
            Bandwidth::_500KHz,
            CodingRate::_4_5,
            915_000_000,
        ) {
            Ok(mdltn) => {
                if lora.prepare_for_cad(&mdltn).await.is_ok() {
                    matches!(
                        with_timeout(Duration::from_millis(250), lora.cad(&mdltn)).await,
                        Ok(Ok(_))
                    )
                } else {
                    false
                }
            }
            Err(_) => false,
        };
        let _ = lora.sleep(false).await;

        RADIO_EVT_CH
            .send(RadioEvent::Probe {
                version: reg_ver,
                available: true,
                dio0_ok,
                stage: if dio0_ok { "ready" } else { "dio0_timeout" },
            })
            .await;
        let _ = lora.sleep(false).await;

        let mut enabled = false;
        let mut active_freq = 915_000_000u32;
        let mut active_preset = ModemPreset::Fast;
        let mut in_rx = false;
        let mut rx_buf = [0u8; 255];

        loop {
            if !enabled {
                if in_rx {
                    let _ = lora.sleep(false).await;
                    in_rx = false;
                }
                match RADIO_CMD_CH.receive().await {
                    RadioCommand::SetConfig {
                        enabled: en,
                        freq_hz,
                        preset,
                    } => {
                        enabled = en;
                        active_freq = freq_hz;
                        active_preset = preset;
                    }
                    RadioCommand::Transmit(pkt) => {
                        RADIO_EVT_CH
                            .send(RadioEvent::TxDone {
                                ok: false,
                                contact_id: pkt.contact_id,
                                channel_busy: false,
                            })
                            .await;
                    }
                }
                continue;
            }

            if !in_rx {
                let (sf, bw, cr) = preset_params(active_preset);
                if let Ok(mdltn) = lora.create_modulation_params(sf, bw, cr, active_freq) {
                    if let Ok(rx_pkt) = lora.create_rx_packet_params(8, false, 255, true, false, &mdltn)
                    {
                        if lora
                            .prepare_for_rx(RxMode::Continuous, &mdltn, &rx_pkt)
                            .await
                            .is_ok()
                            && lora.start_rx().await.is_ok()
                        {
                            in_rx = true;
                        }
                    }
                }
                if !in_rx {
                    Timer::after(Duration::from_millis(50)).await;
                    continue;
                }
            }

            match select(lora.wait_for_irq(), RADIO_CMD_CH.receive()).await {
                Either::First(irq_res) => {
                    if irq_res.is_ok() {
                        let (sf, bw, cr) = preset_params(active_preset);
                        if let Ok(mdltn) = lora.create_modulation_params(sf, bw, cr, active_freq) {
                            if let Ok(rx_pkt) =
                                lora.create_rx_packet_params(8, false, 255, true, false, &mdltn)
                            {
                                if let Ok(Some(lora_phy::mod_traits::IrqState::Done)) =
                                    lora.get_irq_state().await
                                {
                                    if let Ok((len, _status)) =
                                        lora.get_rx_result(&rx_pkt, &mut rx_buf).await
                                    {
                                        if len as usize == FRAME_LEN {
                                            let mut frame = [0u8; FRAME_LEN];
                                            frame.copy_from_slice(&rx_buf[..FRAME_LEN]);
                                            let _ = RADIO_EVT_CH
                                                .try_send(RadioEvent::Frame(frame));
                                        }
                                    }
                                }
                            }
                        }
                        let _ = lora.clear_irq_status().await;
                    }
                }
                Either::Second(cmd) => match cmd {
                    RadioCommand::SetConfig {
                        enabled: en,
                        freq_hz,
                        preset,
                    } => {
                        enabled = en;
                        if !en {
                            let _ = lora.sleep(false).await;
                            in_rx = false;
                        } else if preset != active_preset {
                            active_preset = preset;
                            active_freq = freq_hz;
                            in_rx = false;
                        } else if freq_hz != active_freq {
                            active_freq = freq_hz;
                            if lora.rx_switch_channel(active_freq).await.is_err() {
                                in_rx = false;
                            }
                        }
                    }
                    RadioCommand::Transmit(pkt) => {
                        let (ok, busy) = transmit_checked(&mut lora, &pkt).await;
                        in_rx = false;
                        let _ = RADIO_EVT_CH
                            .send(RadioEvent::TxDone {
                                ok,
                                contact_id: pkt.contact_id,
                                channel_busy: busy,
                            })
                            .await;
                    }
                },
            }
        }
    }

    async fn transmit_checked<RK, DLY>(lora: &mut LoRa<RK, DLY>, pkt: &TxPacket) -> (bool, bool)
    where
        RK: lora_phy::mod_traits::RadioKind,
        DLY: embedded_hal_async::delay::DelayNs,
    {
        let (sf, bw, cr) = preset_params(pkt.preset);
        let Ok(mdltn) = lora.create_modulation_params(sf, bw, cr, pkt.freq_hz) else {
            return (false, false);
        };
        let Ok(mut tx_pkt) = lora.create_tx_packet_params(8, false, true, false, &mdltn) else {
            return (false, false);
        };

        // Listen-before-talk CAD: up to 5 attempts, 20-100ms initial jitter, doubled up to 800ms.
        let mut backoff_ms = 20 + ((Instant::now().as_ticks() as u64) % 81);
        let mut channel_clear = false;
        for _attempt in 0..5 {
            if lora.prepare_for_cad(&mdltn).await.is_err() {
                return (false, false);
            }
            match with_timeout(Duration::from_secs(1), lora.cad(&mdltn)).await {
                Ok(Ok(false)) => {
                    channel_clear = true;
                    break;
                }
                Ok(Ok(true)) => {
                    Timer::after(Duration::from_millis(backoff_ms)).await;
                    backoff_ms = (backoff_ms * 2).min(800);
                }
                Ok(Err(_)) | Err(_) => return (false, false),
            }
        }

        if !channel_clear {
            return (false, true);
        }

        let power = (pkt.tx_power_dbm as i32).clamp(2, 20);
        if lora
            .prepare_for_tx(&mdltn, &mut tx_pkt, power, &pkt.frame)
            .await
            .is_err()
        {
            return (false, false);
        }
        match with_timeout(Duration::from_secs(5), lora.tx()).await {
            Ok(Ok(())) => (true, false),
            _ => (false, false),
        }
    }
}
