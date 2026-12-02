# Kaon AP manager

A small self-hosted web app for managing several **Kaon AR1344E** Wi-Fi 6 mesh access points ("Telekom WiFi Extra") from one page. It talks to the APs' own web API, the one behind the stock web UI and the Kaon app. The firmware is not modified.

![SSIDs tab](docs/screenshot-ssids.png)

## Features
- **Mesh-aware, master-only writes**
  - Each AP's name comes from `friendly` in `api/mesh`.
  - Master or slave comes from `mode` in `api/mesh`. You can override it in the page or with `MASTER_HOST`.
  - Changes are written **to the master only**. The Kaon mesh then updates the slaves itself, which the firmware calls "mesh grouping".
  - While grouping runs, every AP refuses changes (HTTP 201 "mesh grouping"). The app waits and retries, does one change at a time, and shows a live log.
- **Main Wi-Fi (base SSID)**
  - Change the name, password and security per band, or the same on both.
  - It's written to the master; the app then follows each slave until it picks up the new settings.
- **Extra SSIDs, identical on every AP**
  - The 2 free slots per band (`wlX.2`, `wlX.3`) are managed as mesh-wide networks: one line per band, so 5 GHz and 2.4 GHz are set independently.
  - Saving writes the master; the app then waits until every slave has the same values.
  - **Disable** switches that line's SSID off, again on the master only; the name and password are kept for re-enabling.
  - **Optional VLAN** per line (802.1Q ID 1–4094): clients of that SSID leave every AP tagged with that VLAN on the wired uplink and the mesh backhaul, while the APs stay in the untagged main LAN. Applied on every AP over SSH, with an option to keep it after reboot. See below.
  - Each slot shows whether it's identical on all APs or which AP differs.
  - **Check & re-sync via master** and the optional periodic check compare all APs. If one differs, they re-send the master's settings, so the mesh updates it again.
- **Link aggregation, per AP** (SSH): bonds `eth0` + `eth1` into `bond0` and puts it in the LAN bridge.
  - Settings per AP: mode (`802.3ad` / `balance-xor` / `balance-rr` / `active-backup`), hash policy, LACP rate, link check interval, and whether to turn off the flow cache.
  - **Test (auto-rollback)**: builds the bond until the next reboot. The AP **reboots itself after 3 minutes unless the app reaches it over the bond and confirms**.
  - **Make permanent**: only after a confirmed test. Installs `/etc/rc3.d/S99kaon_bond` on the AP; a firmware update removes it.
  - **Remove bond**: deletes the boot script and restarts the AP.
  - The status shows the bond mode, each link (state, speed, aggregator), the switch partner, and the AP's log. There are warnings for one link down, no LACP partner, or links in different aggregators.
  - It's refused on APs with a **wireless** mesh uplink, because bonding there can cause a loop. Use it on the wired AP, normally the master.
- **Clients**
  - Every connected device on all APs, with signal, Tx/Rx rate, channel width, connected and idle time, and traffic.
  - The data comes from `wlctl` over SSH where available, otherwise from the AP's web API.
  - The APs' own uplinks and other mesh nodes are tagged and hidden by default.
- **Restart** one AP, or all of them (slaves first, the master last), with "back online after N s" progress.
- **Status over SSH** (read-only): Ethernet links, bridge members, LACP bond state, Wi-Fi interfaces.
- **Own sign-in page** with sessions, lockout after repeated failures, and JSON-only writes.

![Clients tab](docs/screenshot-clients.png)

## Quick start
```sh
git clone https://github.com/trtk/AR1344_webadmin.git
cd AR1344_webadmin
cp .env.example .env        # set AP_HOSTS, AP_PASSWORD, UI_PASSWORD
docker compose up -d --build
```
Open `http://<docker-host>:8080` and sign in with `UI_USER` / `UI_PASSWORD`. The header shows the running version.

**Updating:** run `git pull && docker compose up -d --build`. Plain `docker compose up -d` keeps running the old image.

## Configuration (`.env`)
| Variable | Default | Meaning |
|---|---|---|
| `AP_HOSTS` | – | Comma-separated AP addresses |
| `AP_USER` / `AP_PASSWORD` | `admin` / – | Web login of the APs (same on all) |
| `UI_USER` / `UI_PASSWORD` | `admin` / – | Login for this app. **Set it.** An empty password means no login at all |
| `MASTER_HOST` | – | Force the mesh master instead of detecting it |
| `SSH_ENABLED` | `1` | Use SSH for status and client details |
| `SSH_HOSTS` | all | Only these APs are contacted over SSH |
| `SSH_USER` / `SSH_PASSWORD` | = AP login | SSH credentials |
| `SSH_SHELL_ESCAPE` | `echo ; exec /bin/sh -i` | Command that leaves the Broadcom CLI for a real shell |
| `SESSION_HOURS` | `12` | Login lifetime ("keep me signed in" = 30 days) |
| `COOKIE_SECURE` | `0` | Set to `1` behind an HTTPS reverse proxy |
| `GROUPING_WAIT` | `300` | Seconds to keep retrying while the mesh is grouping |
| `SYNC_WAIT` | `300` | Seconds to wait for the slaves to follow the master |
| `POLL_SECONDS` | `15` | Retry / check interval during mesh changes |
| `PORT` | `8080` | Listen port. Change the `ports:` mapping in `docker-compose.yml` too |

The master choice and auto-sync settings are stored in `settings.json` in the `kaon-data` Docker volume.

## How it talks to the APs
- **Login:**
  1. `GET /api/auth/token` returns a challenge.
  2. `POST /api/auth/token` with `md5(user_pass_challenge)` returns a token, sent as `X-Auth-Token`, plus session cookies.
- **Extra SSIDs (this app):** `PUT /api/extra/<radio>/<slot>` and `POST /api/extra/<radio>/<slot>/disable` start a job; follow it with `GET /api/jobs/<id>`.
- **Extra SSIDs (AP):** `GET`/`PUT /api/wlans/<radio>/guests/<slot>`. Radio 0 is 5 GHz, radio 1 is 2.4 GHz; slot 1 is `wlX.2`, slot 2 is `wlX.3`.
- **Refusals:** a refused change comes back as **HTTP 201** with `{"text": "..."}`, the same way the stock UI shows its alerts. "System setting is not applied during the mesh grouping" means a previous change is still spreading; the app waits and retries.
- **Main SSID:** `GET`/`PUT /api/wireless`, the same request body the stock page sends. Radio settings are passed through unchanged.
- **Names and roles:** `GET /api/mesh` (`friendly`, `mode`).
- **Clients:** `GET /api/wlans/<radio>/clients`, plus `wlctl assoclist` / `sta_info` over SSH.
- **Restart:** `POST /api/operation/reboot`.
- **SSH:** SSH on these units lands in the Broadcom CMS CLI. The app opens an interactive session, sends `SSH_SHELL_ESCAPE`, then runs only read-only commands between markers.

## Link aggregation – how it works
The firmware has `bonding.ko`, but its own LAG code only supports the WAN side. So the app builds the bond the Linux way:
1. Remove the CMS VLAN interfaces `eth0.0` / `eth1.1` from `br0` and delete them.
2. Enslave `eth0` + `eth1` to `bond0`, and add `bond0` to `br0`.

The script the app installs is generated in `app/lag.py`.

Before **Test**:
- Create an LACP (802.3ad, active) group with both switch ports, untagged in the LAN VLAN.
- Plug in both cables.

If anything goes wrong, the AP restarts itself and comes back without the bond. A plain restart also undoes an unconfirmed or non-permanent bond.

## VLAN per extra SSID – how it works
The stock firmware bridges every SSID into `br0`. For an SSID with a VLAN ID, a small agent on each AP (`app/vlan.py`):
1. Creates a bridge `brv<VID>` and moves the SSID's interface (e.g. `wl0.2`) into it.
2. Creates an 802.1Q sub-interface `v<VID>-<trunk>` on each *trunk* member of `br0`, and adds it to `brv<VID>`. Trunks are the wired uplink (`eth*` / `bond0`), the mesh backhaul (`wds*`) and, on a wireless slave, its uplink STA interface (`wl0` / `wl1`).
3. Checks every 5 s and repairs the layout. The stock software puts the SSID back into `br0` whenever Wi-Fi restarts, and new mesh backhaul links appear dynamically.

Requirements and limits:
- **SSH on every AP.** The app refuses otherwise, because on an AP without the agent, that SSID's clients would land in the main LAN.
- **Your network must carry the VLAN tagged** to the AP that's wired to the router (switch port in trunk mode). Something must serve the VLAN, e.g. a router VLAN interface with DHCP.
- **Short window after a Wi-Fi restart.** For up to ~5 s after a Wi-Fi restart (for example after saving an SSID), the stock software has the SSID back in `br0` until the agent moves it again.
- **Untested combinations.** Tagged traffic over the Kaon wireless mesh backhaul and with the Broadcom flow cache hasn't been verified on every firmware. Check with **VLAN status**, and test with a client before relying on it for isolation.
- **Undoing:** **Remove all VLANs** puts the SSIDs back into `br0` and removes the boot hook. A VLAN setup that isn't kept after reboot also disappears on restart.

## Notes and limits
- **Main SSID:** changing it on the master makes all clients reconnect. The slaves must follow through the mesh. If one stays offline, restart it or re-pair it with WPS.
- **Extra slots and `br0`:** in the stock config only slot 2 (`wl0.3`) is attached to the LAN bridge `br0`. After enabling a slot, check with **Status (SSH)** that its interface is in `br0`.
- **AP web server:** it's single-threaded. The app sends one request per AP at a time. Using the stock web UI at the same time may log you out there.
- **HTTP:** the app serves plain HTTP. Use a reverse proxy for HTTPS, and keep `.env` private.

## Development
```sh
python -m unittest discover -s tests -v
```
The tests start fake APs (`tests/mock_ap.py`) and the server locally, so no hardware is needed. You can also run the UI against the fakes:
```sh
MOCK_MASTER=1 python tests/mock_ap.py 18017 &      # login admin / secret
python tests/mock_ap.py 18018 &
AP_HOSTS=127.0.0.1:18017,127.0.0.1:18018 AP_PASSWORD=secret UI_PASSWORD=ui DATA_DIR=/tmp/km SSH_ENABLED=0 python app/server.py
```
The app needs only the Python standard library. `paramiko` is used for SSH, and is installed in the Docker image.

## Disclaimer
This is an unofficial hobby project. It is not affiliated with or endorsed by Kaon Broadband or Deutsche Telekom / Magyar Telekom. It was tested against firmware `5027p1AR13441481951`; other firmware may behave differently. Use it at your own risk: wrong Wi-Fi settings can disconnect mesh nodes and clients.

## License
MIT – see [LICENSE](LICENSE).
