#!/usr/bin/env bash
# Builds and runs the host tests (no ESP32 needed).
set -euo pipefail
cd "$(dirname "$0")"
out="${TMPDIR:-/tmp}/espresso-scale-host-tests"
c++ -std=c++17 -Wall -Wextra -O1 -o "$out" test_main.cpp
"$out"
