# Stockfish runtime bundle

Upstream source: [official Stockfish 19 release, tag `sf_19`](https://github.com/official-stockfish/Stockfish/tree/sf_19)

Upstream Windows asset: `stockfish-windows-x86-64-universal.zip`  
Download: https://github.com/official-stockfish/Stockfish/releases/download/sf_19/stockfish-windows-x86-64-universal.zip  
SHA-256: `3c8bf1f9ea66a09350a40df4f632288285ac206d99f33ab5842c408fc30b48a7`

This official unmodified x86-64 universal binary is licensed under GPL-3.0. The add-on builder verifies this SHA-256 before copying the executable, upstream `Copying.txt`, and `AUTHORS` notices into the package. It also writes a source and release pointer alongside the binary. `--include-stockfish` is supported for 64-bit Windows add-ons.
