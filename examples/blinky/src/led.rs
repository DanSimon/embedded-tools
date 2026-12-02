//! The LEDs blinky can drive (a WS2812 or a plain GPIO pin), each built from the pins and peripherals it is handed;
//! `src/board.rs` picks one from the board's spec, and only that one is compiled.

#[cfg(spec_led_model = "gpio")]
pub use gpio::GpioLed;
#[cfg(spec_led_model = "ws2812")]
pub use ws2812::Ws2812Led;

/// An LED that can be lit and put out.
pub trait Led {
    fn set(&mut self, on: bool);
}

#[cfg(spec_led_model = "ws2812")]
mod ws2812 {
    use super::Led;
    use crate::ws2812::Ws2812;
    use embassy_nrf::Peri;
    use embassy_nrf::gpio::AnyPin;

    /// The color when on: a dim blue.
    const ON: [u8; 3] = [30, 0, 16];

    /// A WS2812 and the color it shows when on.
    pub struct Ws2812Led(Ws2812<'static>);

    impl Ws2812Led {
        /// Takes the PWM instance, the data pin, and the pin that powers the LED, if any.
        pub fn new(
            pwm: Peri<'static, impl embassy_nrf::pwm::Instance>,
            data: Peri<'static, AnyPin>,
            power: Option<Peri<'static, AnyPin>>,
        ) -> Self {
            Self(Ws2812::new(pwm, data, power))
        }
    }

    impl Led for Ws2812Led {
        fn set(&mut self, on: bool) {
            self.0.write(if on { ON } else { [0, 0, 0] });
        }
    }
}

#[cfg(spec_led_model = "gpio")]
mod gpio {
    use super::Led;
    use embassy_nrf::Peri;
    use embassy_nrf::gpio::{AnyPin, Level, Output, OutputDrive};

    /// A plain LED on a GPIO pin.
    pub struct GpioLed {
        pin: Output<'static>,
        active_high: bool,
    }

    impl GpioLed {
        /// Takes the LED's pin; `active_high` is whether a high pin lights it.
        pub fn new(pin: Peri<'static, AnyPin>, active_high: bool) -> Self {
            let pin = Output::new(pin, Level::from(!active_high), OutputDrive::Standard);
            Self { pin, active_high }
        }
    }

    impl Led for GpioLed {
        fn set(&mut self, on: bool) {
            self.pin.set_level(Level::from(on == self.active_high));
        }
    }
}
