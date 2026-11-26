use embassy_rp::{
    bind_interrupts,
    peripherals::{DMA_CH0, DMA_CH1, DMA_CH2, TRNG, USB},
};

bind_interrupts!(pub struct Irqs {
    USBCTRL_IRQ => embassy_rp::usb::InterruptHandler<USB>;
    TRNG_IRQ => embassy_rp::trng::InterruptHandler<TRNG>;
    DMA_IRQ_0 =>
        embassy_rp::dma::InterruptHandler<DMA_CH0>,
        embassy_rp::dma::InterruptHandler<DMA_CH1>,
        embassy_rp::dma::InterruptHandler<DMA_CH2>;
});

pub const FW_VERSION: &str = "0.2.0-aegis";
pub const BOARD_NAME: &str = "rpi-pico-2w-rp2350";

#[cfg(feature = "radio")]
pub const IMAGE_NAME: &str = "radio-aegis";
#[cfg(not(feature = "radio"))]
pub const IMAGE_NAME: &str = "bench-noradio";
