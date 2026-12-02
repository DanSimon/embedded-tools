//! Uses each macro on the widget5_1 conformance spec and prints what they expanded to, for tests/fixture.rs to check.

use boardspec_macros::{spec, spec_field, spec_tokens};

#[allow(non_camel_case_types, dead_code)]
mod peripherals {
    pub struct TWISPI1;
    pub struct P0_05;
    pub struct P1_09;
}

/// Stands in for embassy-nrf's `Peripherals`, whose fields are named by the spec.
#[allow(non_snake_case)]
struct Peripherals {
    P0_05: peripherals::P0_05,
    P1_09: peripherals::P1_09,
    TWISPI1: peripherals::TWISPI1,
}

/// A type named by a fact, through a path.
type Bus = spec!("peripherals::", bmp.instance);

/// What a `bind_interrupts!` sees: an identifier in a position no macro call can take.
macro_rules! name_of {
    ($irq:ident => $handler:ty) => {
        concat!(stringify!($irq), " => ", stringify!($handler))
    };
}

fn main() {
    let addr: u8 = spec!(bmp.addr);
    println!("addr={addr:#x}");
    println!("model={}", spec!("\"", bmp.model, "\""));

    let p = Peripherals { P0_05: peripherals::P0_05, P1_09: peripherals::P1_09, TWISPI1: peripherals::TWISPI1 };
    let _sda: peripherals::P0_05 = spec_field!(p, bmp.sda_pin);
    let _bus: Bus = spec_field!(p, bmp.instance);
    println!("bus={}", std::any::type_name::<Bus>().rsplit("::").next().unwrap());

    println!("irq={}", spec_tokens!(name_of!(#(bmp.irq) => Handler<peripherals::#(bmp.instance)>)));
    let _scl: peripherals::P1_09 = spec_tokens!(p.#(bmp.scl_pin));
    let nested: [(u8,); 1] = spec_tokens!([(#(bmp.addr),)]);
    println!("nested={:#x}", nested[0].0);

    #[cfg(spec_bmp_model = "bmp581")]
    println!("cfg=bmp581");
    #[cfg(spec_bmp)]
    println!("cfg=bmp");
    #[cfg(not(spec_epd))]
    println!("cfg=no epd");

    #[cfg(feature = "unknown-fact")]
    let _ = spec!(bmp.nope);
}
