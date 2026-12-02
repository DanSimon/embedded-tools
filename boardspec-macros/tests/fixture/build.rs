//! Hands the spec to the fixture's code, as a board crate's build.rs does.

use boardspec::build;

fn main() {
    let spec = build::emit().unwrap_or_else(|e| build::fail(&e));
    build::check_parts(&spec, &["bmp", "epd"]).unwrap_or_else(|e| build::fail(&e));
}
