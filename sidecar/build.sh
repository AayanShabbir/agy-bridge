#!/usr/bin/env bash
# Build the Go transport sidecar the Python bridge runs in AGY_BRIDGE_TRANSPORT=go mode.
# Output: sidecar/agy-sidecar (gitignored; never commit a binary).
# The app family is built with Go 1.28; gotip is closer than the 1.27.1 on PATH,
# and the two produce different ClientHellos (docs/re/sidecar.md).
set -euo pipefail
cd "$(dirname "$0")"
go version
CGO_ENABLED=0 go build -trimpath -o agy-sidecar .
./agy-sidecar -version
