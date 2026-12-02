//! The board's chip settings and LED, from the board's spec: `spec_*` flags choose the code, and the `spec!` macros
//! put the spec's pins and peripherals into it.

/// Settings for `embassy_nrf::init`.
pub fn config() -> embassy_nrf::config::Config {
    #[allow(unused_mut)]
    let mut config = embassy_nrf::config::Config::default();
    // The GPIO rail (REG0). embassy writes it to the UICR if it differs, and resets to apply it.
    #[cfg(spec_power_reg0_voltage)]
    {
        config.dcdc.reg0_voltage =
            Some(boardspec_macros::spec!("embassy_nrf::config::Reg0Voltage::_", power.reg0_voltage));
    }
    config
}

/// Takes the board's LED's pins from the peripherals `$p`, leaving the rest: a WS2812 on a PWM instance, powered
/// through a pin if the spec names one.
#[cfg(spec_led_model = "ws2812")]
macro_rules! create_led {
    ($p:ident) => {{
        #[cfg(spec_led_enable_pin)]
        let power = Some(boardspec_macros::spec_field!($p, led.enable_pin).into());
        #[cfg(not(spec_led_enable_pin))]
        let power = None;
        $crate::led::Ws2812Led::new(
            boardspec_macros::spec_field!($p, led.instance),
            boardspec_macros::spec_field!($p, led.data_pin).into(),
            power,
        )
    }};
}

/// Takes the board's LED's pin from the peripherals `$p`, leaving the rest: a plain LED.
#[cfg(spec_led_model = "gpio")]
macro_rules! create_led {
    ($p:ident) => {
        $crate::led::GpioLed::new(boardspec_macros::spec_field!($p, led.pin).into(), cfg!(spec_led_active = "high"))
    };
}
