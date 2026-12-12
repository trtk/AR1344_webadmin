# Kaon AP manager for Android

A standalone Android app version of the web app. It needs no server: the phone talks to the APs directly, so it only has to be on the same network as them.

## How it works
- **Same code as the Docker version.** The Python app in [`../app`](../app) is packaged unchanged with [Chaquopy](https://chaquo.com/chaquopy/), together with `paramiko` for SSH. Every feature works the same way: mesh-aware writes, extra SSIDs, VLANs, link aggregation, clients, the mesh topology drawing, and restarts.
- **Local only.** The app runs the server inside itself on `127.0.0.1` and shows the page in a WebView. Nothing else on the network can reach it.
  - There's no password login in the app. The app signs its WebView in by itself, and other apps on the phone can't use the server.
- **Settings tab.** The same Settings tab as the web app, without the app-login part. On first start it opens by itself: the APs are found on the Wi-Fi automatically, and you enter their password.
  - **⋮ → Settings** opens it later. Saved settings take effect at once.
  - **Use these addresses** sets a fixed list instead of the automatic search. **APs on this network** shows what's on the Wi-Fi.
  - The app holds a Wi-Fi multicast lock during each search, because Android filters multicast otherwise.
- **Updating from version 13 or older (before 2.0):** the settings of the former native settings screen are imported into the Settings tab on the first start, then deleted from the old place.
- **Settings stay on the phone.** They're kept in the app's private storage (`config.json`), with backup turned off because they include the AP password. The master choice, auto-sync, LAG and VLAN settings (`settings.json`) are stored there too.
- **Background.** While the app is open, a notification keeps it running in the background. A mesh change that takes several minutes, or a link-aggregation test that must be confirmed, isn't cut off if you switch apps.
  - **Quit** (in the menu or the notification) stops everything.
  - The periodic auto-sync check also runs only while the app is running.

Requirements: Android 7.0 (API 24) or newer, on a 64-bit device (arm64). The APK also includes x86_64 for emulators.

## Building (Docker)
You only need Docker; the image provides the JDK, Android SDK, Gradle and Python 3.12.

Build from a **full copy of the repository**. The APK includes the Python app from the top-level `app/` folder, next to `android/`. The `android/` folder alone is not enough. (`android/app/` is only the Android module.)

```sh
# Linux / macOS
./android/build-apk.sh
```
```powershell
# Windows (Docker Desktop)
.\android\build-apk.ps1
```
Or run it directly:
```sh
docker compose -f android/docker-compose.yml run --rm --build apk
```

The APK is written to `android/dist/kaon-ap-manager-v<VERSION>.apk`. The version comes from `VERSION` in `app/server.py` (for example `kaon-ap-manager-v2.0.apk`). The Android version code is major × 10000 + minor × 100, so 2.0 installs as an update over the older single-number versions.

- **First build:** takes a while, because it downloads Gradle dependencies and the Python packages. These downloads are cached in the Docker volume `android-build-cache`.
- **Apple silicon:** the build runs as `linux/amd64`, because the Android build tools are x86-64 only.

### Troubleshooting
- **"Could not read workspace metadata …/transforms/…":** an earlier build was interrupted and left broken cache entries. The build script clears them and retries once by itself.
- **Odd errors after that:** start with an empty cache by removing the volume. Downloads are then repeated. Use `docker volume ls` to find its exact name.
  ```sh
  docker volume rm android_android-build-cache
  ```

### Signing key
The first build creates a release key in `android/signing/`, which is gitignored. **Back it up.** Android installs an update over the app only if it's signed with the same key. With a new key, you have to uninstall the old app first, which also deletes its settings.

To use your own key instead, put it there with a `keystore.properties`:
```properties
storeFile=release.jks
storePassword=...
keyAlias=...
keyPassword=...
```

## Installing
Copy the APK to the phone and open it, allowing installs from that source. Or use `adb install -r android/dist/kaon-ap-manager-v*.apk`.

## Development
- `app/src/main/python/android_main.py` is the entry point that starts `app/server.py` inside the app.
- The Kotlin code in `app/src/main/java/` is the native shell:
  - the WebView,
  - the keep-alive service,
  - restarting the app when the server failed to start,
  - the one-time import of the old settings (`LegacySettings.kt`).
- To build without Docker, you need the Android SDK, JDK 17 and Python 3.12. Set `BUILD_PYTHON` to the Python 3.12 executable if it isn't on `PATH` as `python3.12`, then run `gradle :app:assembleRelease` in `android/`. Android Studio opens the `android/` folder as a project.
