use core::fmt::Write;
use embassy_futures::select::{select, Either};
use embassy_rp::{peripherals::USB, usb::Driver};
use embassy_sync::{blocking_mutex::raw::CriticalSectionRawMutex, channel::Channel};
use embassy_usb::{
    class::cdc_acm::{CdcAcmClass, State},
    Builder, Config as UsbConfig, UsbDevice,
};
use heapless::String;
use static_cell::StaticCell;

use crate::board::{BOARD_NAME, IMAGE_NAME, Irqs};

pub const MAX_USB_REQ_LEN: usize = 2560;
pub const MAX_USB_REPLY_LEN: usize = 2560;

pub static USB_IN_CH: Channel<CriticalSectionRawMutex, String<MAX_USB_REQ_LEN>, 4> =
    Channel::new();
pub static USB_OUT_CH: Channel<CriticalSectionRawMutex, String<MAX_USB_REPLY_LEN>, 4> =
    Channel::new();

static CONFIG_DESC: StaticCell<[u8; 256]> = StaticCell::new();
static BOS_DESC: StaticCell<[u8; 256]> = StaticCell::new();
static CONTROL_BUF: StaticCell<[u8; 64]> = StaticCell::new();
static CDC_STATE: StaticCell<State<'static>> = StaticCell::new();

pub struct UsbHandle {
    pub dev: UsbDevice<'static, Driver<'static, USB>>,
    pub cdc: CdcAcmClass<'static, Driver<'static, USB>>,
}

pub fn init_usb(
    usb: embassy_rp::Peri<'static, USB>,
    chip_uid: &[u8; 8],
) -> UsbHandle {
    static SERIAL_STR: StaticCell<String<24>> = StaticCell::new();
    let serial = SERIAL_STR.init(String::new());
    for &b in chip_uid {
        let _ = write!(serial, "{:02x}", b);
    }

    let driver = Driver::new(usb, Irqs);
    let mut cfg = UsbConfig::new(0x2e8a, 0xa350);
    cfg.manufacturer = Some("AEGIS-LoRa");
    cfg.product = Some(IMAGE_NAME);
    cfg.serial_number = Some(serial.as_str());
    cfg.max_power = 250;
    cfg.max_packet_size_0 = 64;

    let config_desc = CONFIG_DESC.init([0; 256]);
    let bos_desc = BOS_DESC.init([0; 256]);
    let control_buf = CONTROL_BUF.init([0; 64]);
    let state = CDC_STATE.init(State::new());

    let mut builder = Builder::new(driver, cfg, config_desc, bos_desc, &mut [], control_buf);
    let cdc = CdcAcmClass::new(&mut builder, state, 64);
    let dev = builder.build();
    let _ = BOARD_NAME;
    UsbHandle { dev, cdc }
}

#[embassy_executor::task]
pub async fn usb_device_task(mut dev: UsbDevice<'static, Driver<'static, USB>>) {
    dev.run().await;
}

#[embassy_executor::task]
pub async fn usb_cdc_task(mut cdc: CdcAcmClass<'static, Driver<'static, USB>>) {
    loop {
        cdc.wait_connection().await;
        let _ = run_cdc_session(&mut cdc).await;
    }
}

async fn run_cdc_session(cdc: &mut CdcAcmClass<'static, Driver<'static, USB>>) -> Result<(), ()> {
    let mut rx_pkt = [0u8; 64];
    let mut line_buf = [0u8; MAX_USB_REQ_LEN];
    let mut line_len = 0usize;
    let mut discarding = false;

    loop {
        match select(cdc.read_packet(&mut rx_pkt), USB_OUT_CH.receive()).await {
            Either::First(read_res) => {
                let n = read_res.map_err(|_| ())?;
                for &b in &rx_pkt[..n] {
                    if b == b'\n' || b == b'\r' {
                        if discarding {
                            discarding = false;
                            line_len = 0;
                            let mut err = String::<MAX_USB_REPLY_LEN>::new();
                            let _ = err.push_str("{\"id\":0,\"ok\":false,\"error\":\"LINE_TOO_LONG\"}\n");
                            let _ = USB_OUT_CH.try_send(err);
                            continue;
                        }
                        if line_len > 0 {
                            if let Ok(s) = core::str::from_utf8(&line_buf[..line_len]) {
                                let mut req = String::<MAX_USB_REQ_LEN>::new();
                                if req.push_str(s).is_ok() {
                                    if USB_IN_CH.try_send(req).is_err() {
                                        let mut busy = String::<MAX_USB_REPLY_LEN>::new();
                                        let _ = busy.push_str("{\"id\":0,\"ok\":false,\"error\":\"BUSY\"}\n");
                                        let _ = USB_OUT_CH.try_send(busy);
                                    }
                                }
                            } else {
                                let mut bad = String::<MAX_USB_REPLY_LEN>::new();
                                let _ = bad.push_str("{\"id\":0,\"ok\":false,\"error\":\"BAD_REQUEST\"}\n");
                                let _ = USB_OUT_CH.try_send(bad);
                            }
                            line_len = 0;
                        }
                    } else if !discarding {
                        if line_len >= MAX_USB_REQ_LEN {
                            discarding = true;
                        } else {
                            line_buf[line_len] = b;
                            line_len += 1;
                        }
                    }
                }
            }
            Either::Second(out_msg) => {
                write_all_cdc(cdc, out_msg.as_bytes()).await?;
                while let Ok(more) = USB_OUT_CH.try_receive() {
                    write_all_cdc(cdc, more.as_bytes()).await?;
                }
            }
        }
    }
}

async fn write_all_cdc(
    cdc: &mut CdcAcmClass<'static, Driver<'static, USB>>,
    data: &[u8],
) -> Result<(), ()> {
    for chunk in data.chunks(64) {
        cdc.write_packet(chunk).await.map_err(|_| ())?;
    }
    if data.len() % 64 == 0 {
        cdc.write_packet(&[]).await.map_err(|_| ())?;
    }
    Ok(())
}
