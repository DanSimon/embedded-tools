//! blinky: turns the board's LED on and off every half second and logs each change. The LED, and the chip's
//! settings, come from the board's spec (src/board.rs, by the flags and variables build.rs sets).

#![no_std]
#![no_main]

#[macro_use]
mod board;
mod led;
#[cfg(spec_led_model = "ws2812")]
mod ws2812;

use defmt_rtt as _;
use embassy_executor::Spawner;
use embassy_time::Duration;
use led::Led;
use panic_probe as _;

/// How long the LED stays on, and then off.
const HALF_PERIOD: Duration = Duration::from_millis(300);

#[embassy_executor::main]
async fn main(_spawner: Spawner) {
    let p = embassy_nrf::init(board::config());
    let mut led = create_led!(p);
    defmt::info!("blinky started");

    loop {
        led.set(true);
        defmt::info!("on");
        wait().await;
        led.set(false);
        defmt::info!("off");
        wait().await;
    }
}

async fn wait() {
    embassy_time::Timer::after(HALF_PERIOD).await;
}
