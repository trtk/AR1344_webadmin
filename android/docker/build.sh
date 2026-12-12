#!/usr/bin/env bash
# Runs inside the builder container. Builds a signed release APK into android/dist/.
set -euo pipefail
if [ ! -f /src/app/server.py ]; then
  echo "ERROR: /src/app/server.py not found." >&2
  echo "The APK packages the Python web app from the repository's top-level app/ folder, next to android/." >&2
  echo "Build from a full copy of the repository (not android/ alone); /src is the repository root mounted by" >&2
  echo "android/docker-compose.yml. Contents of /src:" >&2
  ls -la /src >&2
  exit 1
fi
cd /src/android
mkdir -p dist signing "${GRADLE_USER_HOME:-/cache/gradle}"

# Release signing key: created once and kept in android/signing/ (gitignored).
# Keep it: Android only installs an update over the app if it is signed with the same key.
if [ ! -f signing/keystore.properties ]; then
  echo ">> creating a release signing key in android/signing/ (back it up)"
  pw=$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)
  keytool -genkeypair -noprompt -keystore signing/release.jks -storetype PKCS12 -alias kaon \
    -keyalg RSA -keysize 3072 -validity 10000 -storepass "$pw" -keypass "$pw" \
    -dname "CN=Kaon AP manager (self-signed)" > /dev/null
  printf 'storeFile=release.jks\nstorePassword=%s\nkeyAlias=kaon\nkeyPassword=%s\n' "$pw" "$pw" > signing/keystore.properties
  chmod 600 signing/keystore.properties signing/release.jks
fi

build() { gradle --no-daemon --console=plain -Dorg.gradle.vfs.watch=false :app:assembleRelease 2>&1 | tee /tmp/gradle.log; }
if ! build; then
  # An interrupted earlier build can leave broken entries in Gradle's transform cache
  # ("Could not read workspace metadata"). They are only derived files: drop them and retry once.
  if grep -q "Could not read workspace metadata" /tmp/gradle.log; then
    echo ">> Gradle transform cache is damaged – clearing it and retrying"
    rm -rf "${GRADLE_USER_HOME:-/cache/gradle}"/caches/*/transforms
    build || exit 1
  else
    exit 1
  fi
fi

ver=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' /src/app/server.py)
out="dist/kaon-ap-manager-v${ver}.apk"
cp app/build/outputs/apk/release/app-release.apk "$out"

# Hand the outputs back to the host user (Linux bind mounts; set HOST_UID/HOST_GID)
if [ -n "${HOST_UID:-}" ]; then
  chown -R "$HOST_UID:${HOST_GID:-$HOST_UID}" dist signing .gradle build app/build 2>/dev/null || true
fi

"$ANDROID_HOME"/build-tools/34.0.0/apksigner verify --print-certs "$out" | sed -n '1,3p'
echo ">> built android/$out ($(du -h "$out" | cut -f1))"
