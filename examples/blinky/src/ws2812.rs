//! A driver for one WS2812 LED, its bits played out by a PWM peripheral's sequence.

use embassy_nrf::Peri;
use embassy_nrf::gpio::{AnyPin, Level, Output, OutputDrive};
use embassy_nrf::pwm::{
    Config, CounterMode, Instance, Prescaler, SequenceConfig, SequenceLoad, SequencePwm, SingleSequenceMode,
    SingleSequencer,
};
use embassy_time::{Duration, block_for};

// At 16 MHz with a top of 20, a PWM period is 1.25 µs: one WS2812 bit. Bit 15 set (inverted polarity) makes the
// output high while the counter is below the value.
const ZERO: u16 = 0x8006; // 375 ns high
const ONE: u16 = 0x800D; // 812 ns high
const LOW: u16 = 0x8000; // the latch: low throughout
/// 24 bits, then 50 low periods (62.5 µs) so the LED latches them.
const WORDS: usize = 24 + 50;

/// One WS2812, with the pin that powers it if the board has one.
pub struct Ws2812<'d> {
    pwm: SequencePwm<'d>,
    _power: Option<Output<'d>>,
}

impl<'d> Ws2812<'d> {
    /// Takes the PWM instance and the data pin, and powers the LED up through `power` (driven high) if given.
    pub fn new(pwm: Peri<'d, impl Instance>, data: Peri<'d, AnyPin>, power: Option<Peri<'d, AnyPin>>) -> Self {
        let power = power.map(|pin| Output::new(pin, Level::High, OutputDrive::HighDrive));
        // Let the LED's supply settle before the first bits.
        block_for(Duration::from_millis(1));
        let mut config = Config::default();
        config.prescaler = Prescaler::Div1;
        config.max_duty = 20;
        config.sequence_load = SequenceLoad::Common;
        config.counter_mode = CounterMode::Up;
        config.ch0_idle_level = Level::Low;
        let pwm = SequencePwm::new_1ch(pwm, data, config).expect("the PWM takes one channel");
        Self { pwm, _power: power }
    }

    /// Shows the color (red, green, blue), waiting until the LED has latched it.
    pub fn write(&mut self, [r, g, b]: [u8; 3]) {
        // The LED takes green, red, blue, most significant bit first.
        let grb = (u32::from(g) << 16) | (u32::from(r) << 8) | u32::from(b);
        let mut words = [LOW; WORDS];
        for (i, word) in words[..24].iter_mut().enumerate() {
            *word = if grb >> (23 - i) & 1 == 1 { ONE } else { ZERO };
        }
        let sequence = SingleSequencer::new(&mut self.pwm, &words, SequenceConfig::default());
        sequence.start(SingleSequenceMode::Times(1)).expect("the sequence is in RAM");
        // Waits without sleeping: 74 periods are 92.5 µs.
        block_for(Duration::from_micros(150));
        sequence.stop();
    }
}
