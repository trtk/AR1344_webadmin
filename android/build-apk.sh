#!/usr/bin/env bash
# Build the Android APK in Docker (Linux / macOS). Output: android/dist/
set -euo pipefail
cd "$(dirname "$0")"
HOST_UID=$(id -u) HOST_GID=$(id -g) docker compose run --rm --build apk
