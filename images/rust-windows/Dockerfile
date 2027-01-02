# A build image that makes Windows (x64) programs from Rust, on Linux. docs/projects.md has the entry for
# fehrust.
#   docker build -t localmason-rust-windows images/rust-windows
#
# It builds for the target x86_64-pc-windows-gnu, with MinGW as the linker. Nothing here runs Windows
# programs, so it compiles tests but cannot run them.
#
# The tools stay where the official image puts them, and LocalMason keeps the image's PATH. So they are
# found although the entry moves CARGO_HOME to /cache, and builds, which run as 64000:64000, can read them.
# Base images are named by tag, so a rebuild can get newer ones.
FROM rust:1-slim-trixie
LABEL localmason.image=build
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc-mingw-w64-x86-64 \
 && rm -rf /var/lib/apt/lists/*
RUN rustup component add clippy rustfmt \
 && rustup target add x86_64-pc-windows-gnu

# A missing tool should fail here, and not in the first build. The small program shows that linking works.
RUN cargo fmt --version && cargo clippy --version \
 && echo 'fn main() {}' | rustc --target x86_64-pc-windows-gnu -o /tmp/check.exe - \
 && rm /tmp/check.exe
