"""Kaon AP manager – small web app to read and configure the extra SSIDs of several Kaon AR1344E APs.

The settings (AP addresses or automatic discovery, AP and SSH login, the app's own login, timings) are
made on the Settings page and kept in DATA_DIR/config.json – see appconfig.py. An old .env is imported
once on the first start. Only these environment variables are still read:
  PORT          listen port (default 8080)
  DATA_DIR      where config.json and settings.json are kept (default /data)
"""
import hmac
import json
import secrets
import threading
import time
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kaon import BANDS, GUEST_SLOTS, MAIN_METHODS, METHODS, APError, KaonAP, iface_name  # noqa: E402
import ssh_shell  # noqa: E402
import lag  # noqa: E402
import vlan  # noqa: E402
import discovery  # noqa: E402

import appconfig  # noqa: E402

# The configuration (see appconfig.py). These module values are replaced by apply_config() whenever the
# settings are loaded or saved; everything reads them at the moment it needs them.
_D = appconfig.DEFAULTS
CONFIG = dict(_D)
AUTO_HOSTS = True               # find the APs on the network
HOSTS = []                      # the managed APs (changed in place: everything refers to this list)
DISCOVERY_MINUTES = _D["discovery_minutes"]
AP_USER = _D["ap_user"]
AP_PASSWORD = ""
SSH_USER = AP_USER
SSH_PASSWORD = ""
SSH_ENABLED = ssh_shell.paramiko is not None
SSH_HOSTS = []                  # APs that have SSH enabled (empty: all)
MASTER_HOST = ""                # optional override of mesh master detection
UI_USER = _D["ui_user"]
UI_PASSWORD_HASH = ""           # empty: not set up yet
SESSION_HOURS = _D["session_hours"]
COOKIE_SECURE = False
GROUPING_WAIT = _D["grouping_wait"]   # s to keep retrying while the mesh is grouping
SYNC_WAIT = _D["sync_wait"]           # s to wait for the slaves to follow the master
POLL = float(_D["poll_seconds"])
MAIN_SETTLE = float(os.environ.get("MAIN_SETTLE", "25"))      # s the master needs to restart Wi-Fi after a main change
PORT = int(os.environ.get("PORT", "8080"))
PLATFORM = "server"             # "android": run inside the app (android_main.py)
EMBEDDED = False                # Android: no password login; the app hands its WebView a session
VERSION = "2.0"
COOKIE = "km_session"
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

APS = {}     # host -> KaonAP
ROLES = {}   # host -> "master" | "slave" | None, from the last summary
DATA_DIR = os.environ.get("DATA_DIR", "/data")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
SETTINGS = {"master": "", "enforce": False, "interval_min": 10, "lag": {}, "vlans": {}, "discovered": []}
ENFORCE_STATE = {"last_run": None, "last_result": None, "next_run": None}
POOL = ThreadPoolExecutor(max_workers=8)


# ------------------------------------------------------------------ helpers
def validate(ch, methods=METHODS):
    errs = []
    if ch.get("ssid") is not None:
        s = ch["ssid"]
        if not (1 <= len(s.encode()) <= 32) or re.search(r"[%&\\/]", s):
            errs.append("SSID: 1–32 bytes, no % & \\ /")
    if ch.get("key"):
        k = ch["key"]
        if not (8 <= len(k) <= 63) or re.search(r"\s|[%&\\/]", k):
            errs.append("Key: 8–63 chars, no spaces, no % & \\ /")
    if ch.get("method") and ch["method"] not in methods:
        errs.append("Unknown security method")
    for f in ("status", "hidden", "isolate"):
        if ch.get(f) is not None and ch[f] not in ("enable", "disable"):
            errs.append(f"{f} must be enable/disable")
    return errs


def clean_changes(body):
    keep = ("status", "ssid", "key", "method", "hidden", "isolate")
    return {k: (str(body[k]) if body.get(k) is not None else None) for k in keep if k in body}


MASTER_WORDS = ("master", "controller", "router", "gateway", "root", "main")
SLAVE_WORDS = ("slave", "repeater", "extender", "agent", "satellite", "node", "client", "bridge")


def mesh_field(mesh, *keys):
    """First value of any of `keys` (case-insensitive) anywhere in the api/mesh answer."""
    want = {k.lower() for k in keys}
    stack = [mesh]
    while stack:
        o = stack.pop(0)
        if isinstance(o, dict):
            for k, v in o.items():
                if k.lower() in want and not isinstance(v, (dict, list)) and v not in (None, ""):
                    return v
            stack.extend(v for v in o.values() if isinstance(v, (dict, list)))
        elif isinstance(o, list):
            stack.extend(o)
    return None


def role_from_mode(mode):
    """api/mesh "mode" -> 'master' | 'slave' | None (unknown value)."""
    if mode is None:
        return None
    v = str(mode).strip().lower()
    if any(w in v for w in SLAVE_WORDS):
        return "slave"
    if any(w in v for w in MASTER_WORDS):
        return "master"
    return None


def detect_role(mesh):
    role = role_from_mode(mesh_field(mesh, "mode"))
    if role:
        return role
    flag = mesh_field(mesh, "master", "is-master", "is_master")     # fallback: boolean-ish master flag
    if flag is not None:
        val = str(flag).strip().lower()
        if val in ("true", "enable", "enabled", "1", "yes"):
            return "master"
        if val in ("false", "disable", "disabled", "0", "no"):
            return "slave"
    return None


def summary(host):
    ap = APS[host]
    res = {"host": host, "ok": True, "error": None, "slots": [], "extra": {}, "name": None, "mesh_mode": None}
    try:
        for r, s in GUEST_SLOTS:
            w = ap.get_guest(r, s)
            res["slots"].append({"radio": r, "slot": s, "band": BANDS[r], "iface": iface_name(r, s), "wlan": w})
    except APError as e:
        res["ok"] = False
        res["error"] = str(e)
        return res
    for name, path in (("mesh", "api/mesh"), ("device", "api/device"), ("guest_schedule", "api/schedule/guest"),
                       ("topology", "api/mesh/topology")):
        try:
            st, data = ap.request("GET", path)
            res["extra"][name] = data if st == 200 else {"_http": st, "_body": data}
        except APError as e:
            res["extra"][name] = {"_error": str(e)}
    mesh = res["extra"].get("mesh")
    res["name"] = mesh_field(mesh, "friendly", "friendly-name", "friendly_name", "friendlyname")
    res["mesh_mode"] = mesh_field(mesh, "mode")
    res["role"] = "master" if MASTER_HOST and host == MASTER_HOST else \
        ("slave" if MASTER_HOST else detect_role(mesh) or DISCOVERED["roles"].get(host))
    ROLES[host] = res["role"]
    try:
        res["main"] = ap.main_view(ap.get_wireless())
    except APError as e:
        res["main"] = None
        res["main_error"] = str(e)
    return res


def ssh_ok(host):
    return SSH_ENABLED and (not SSH_HOSTS or host in SSH_HOSTS)


MAC_RX = re.compile(r"^[0-9a-f]{2}([:-][0-9a-f]{2}){5}$", re.I)


def _api_records(obj, depth=0):
    """Find dicts that look like client/host records (have a MAC) anywhere in an API answer."""
    out = []
    if depth > 6:
        return out
    if isinstance(obj, dict):
        if any(isinstance(v, str) and MAC_RX.match(v) for v in obj.values()):
            out.append(obj)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                out += _api_records(v, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            out += _api_records(v, depth + 1)
    return out


def _norm(rec):
    def pick(*keys):
        for k, v in rec.items():
            if any(x in k.lower() for x in keys) and v not in (None, ""):
                return v
        return None
    mac = next((v for v in rec.values() if isinstance(v, str) and MAC_RX.match(v)), "")
    return {"mac": mac.lower().replace("-", ":"), "ip": pick("ip"), "name": pick("hostname", "name", "alias"),
            "rssi": pick("rssi"), "raw": rec}


def clients(host):
    ap = APS[host]
    res = {"host": host, "ok": False, "source": None, "clients": [], "errors": [], "api": {}}
    # 1) AP web API: client lists + ARP table (for IPs / names)
    api_recs = []
    paths = [f"api/wlans/{r}/clients" for r in (0, 1)] + \
            [f"api/wlans/{r}/guests/{s}/clients" for r, s in GUEST_SLOTS] + ["api/device/info/arptable"]
    for path in paths:
        try:
            st, data = ap.request("GET", path)
        except APError as e:
            res["errors"].append(str(e))
            if re.search(r"refused|timed out|No route|unreachable", str(e)):
                break          # AP is down – don't wait for every endpoint
            continue
        res["api"][path] = data if st == 200 else {"_http": st, "_body": str(data)[:300]}
        if st == 200:
            for rec in _api_records(data):
                n = _norm(rec)
                n["path"] = path
                api_recs.append(n)
    by_mac = {}
    for n in api_recs:
        cur = by_mac.setdefault(n["mac"], {})
        for k in ("ip", "name", "rssi"):
            if n.get(k) and not cur.get(k):
                cur[k] = n[k]
    # 2) SSH (wlctl) – most detailed
    if ssh_ok(host):
        ok, out = ssh_shell.run_script(host, SSH_USER, SSH_PASSWORD, ssh_shell.CLIENTS_SCRIPT)
        if ok:
            res["source"] = "ssh"
            res["clients"] = ssh_shell.parse_clients(out)
            for c in res["clients"]:
                extra = by_mac.get(c["mac"], {})
                c["ip"] = c.get("ip") or extra.get("ip")
                c["name"] = extra.get("name")
        else:
            res["errors"].append(out)
    # 3) fall back to API client lists
    if res["source"] is None:
        wl = [n for n in api_recs if "/clients" in n["path"]]
        if wl:
            res["source"] = "api"
            for n in wl:
                band = "5 GHz" if n["path"].startswith("api/wlans/0") else "2.4 GHz"
                extra = by_mac.get(n["mac"], {})
                m = re.match(r"api/wlans/(\d)(?:/guests/(\d))?/clients", n["path"])
                iface = f"wl{m.group(1)}.{int(m.group(2)) + 1 if m.group(2) else 1}" if m else n["path"]
                res["clients"].append({"iface": iface,
                                       "band": band, "ssid": None, "role": "client", "mac": n["mac"],
                                       "ip": n["ip"] or extra.get("ip"), "name": n["name"] or extra.get("name"),
                                       "rssi": n["rssi"], "raw": n["raw"]})
    res["ok"] = res["source"] is not None or not res["errors"]
    return res


# ------------------------------------------------------------------ mesh topology
TOPO_FIELDS = ("index", "parent", "ip", "name", "uptype", "rssi", "bssid2", "bssid5", "sn")


def parse_topology(data):
    """api/mesh/topology -> list of nodes. The firmware answers {"out-body": [{index, parent, ip, bssid2, bssid5,
    uptype, name, rssi}, ...]} (uptype: "master", "WWan802.11" = wireless, "Ethernet" = wired); the -cvs variant
    sends the same as CSV with a header line. Anything else gives [].

    The first entry is always the answering AP itself, with uptype "master" – also on a slave, whose table
    lists only itself. Only the mesh master lists the other APs. "join-list" gives each entry's relation to
    every entry of the table: m = itself, p = its parent, c = a child, n = none."""
    rows = []
    if isinstance(data, str) and data.lstrip().startswith("index,"):
        lines = [ln for ln in data.strip().splitlines() if ln.strip()]
        head = [h.strip() for h in lines[0].split(",")]
        rows = [dict(zip(head, [v.strip() for v in ln.split(",")])) for ln in lines[1:]]
    else:
        stack = [data]
        while stack and not rows:
            o = stack.pop(0)
            if isinstance(o, list) and o and all(isinstance(x, dict) and "index" in x for x in o):
                rows = o
            elif isinstance(o, dict):
                stack.extend(o.values())
            elif isinstance(o, list):
                stack.extend(o)
    nodes = []
    for r in rows:
        n = {k: (str(r.get(k)).strip() if r.get(k) is not None else "") for k in TOPO_FIELDS}
        rssi = n["rssi"]
        n["rssi"] = int(rssi) if re.fullmatch(r"-?\d+", rssi) else None
        up = n["uptype"].lower()
        n["link"] = "root" if up == "master" else "wired" if up.startswith("eth") else \
            "wireless" if ("802.11" in up or "wl" in up or "wireless" in up) else "unknown"
        jl = r.get("join-list")
        n["join"] = [str(x).strip() for x in jl] if isinstance(jl, list) else []
        nodes.append(n)
    idx = [n["index"] for n in nodes]
    for n in nodes:              # parent missing: take it from join-list ("p")
        if n["link"] != "root" and n["parent"] not in idx and "p" in n["join"]:
            j = n["join"].index("p")
            if j < len(nodes):
                n["parent"] = nodes[j]["index"]
    return nodes


def _mac_tail(mac):
    return (mac or "").lower().replace("-", ":")[-8:]       # last 3 bytes: the device part


def is_mesh_mac(mac, ap_macs):
    """Is this "client" really a mesh AP's backhaul link? Kaon APs use locally administered variants of
    their 74:3a:ef MAC (e.g. ba:3a:ef:…, 02:3a:ef:…) for the backhaul, and their BSSIDs end like the AP MAC."""
    m = (mac or "").lower().replace("-", ":")
    if not MAC_RX.match(m):
        return False
    if m in ap_macs:
        return True
    first = int(m[:2], 16)
    return bool(first & 2) and m[3:8] == "3a:ef"


def _read_topology(host):
    """(nodes, raw answers) of one AP's mesh table; nodes is [] if it has none."""
    raw = {}
    for path in ("api/mesh/topology", "api/mesh/topology-cvs"):
        try:
            st, data = APS[host].request("GET", path)
        except APError as e:
            raw[path] = {"_error": str(e)}
            break
        raw[path] = {"status": st, "data": data}
        nodes = parse_topology(data) if st == 200 else []
        if nodes:
            return nodes, raw
    return [], raw


def topology(with_clients=False, with_raw=False):
    """The mesh tree. Every AP's table is read. A table that lists other APs comes from the mesh master and
    is the authority (the largest one, if several); a table with only the answering AP itself adds just its
    details. Managed or discovered APs that no table places are put under the master with an unknown link.
    Nodes are identified by their address: "id" = ip, "parent" = the parent's ip ("" for the root)."""
    m = master()
    order = ([m] if m in APS else []) + [h for h in HOSTS if h != m]
    tables = dict(zip(order, POOL.map(_read_topology, order)))
    disc = {a["ip"]: a for a in DISCOVERED["aps"]}
    by_size = sorted(order, key=lambda h: (-len(tables[h][0]), h != m))
    nodes, source, mesh_root = {}, None, None
    for h in by_size:
        rows = tables[h][0]
        if len(rows) < 2:
            continue                                     # only the AP itself: no links in it
        ip_of = {}
        for r in rows:                                   # the firmware's index -> address, within this table
            ip_of.setdefault(r["index"], r["ip"])
        for r in rows:
            if not r["ip"]:
                continue
            is_root = r["link"] == "root"
            parent = "" if is_root else ip_of.get(r["parent"], "")
            if parent == r["ip"]:
                parent = ""
            cur = nodes.get(r["ip"])
            if cur is None:
                if is_root and mesh_root is None:
                    mesh_root = r["ip"]
                elif is_root:                            # the root of a second, smaller mesh table
                    r = dict(r, link="unknown")
                nodes[r["ip"]] = dict(r, parent=parent, listed_by=h)
            elif not cur["parent"] and parent and cur["ip"] != mesh_root:
                cur.update(parent=parent, link=r["link"], rssi=r["rssi"], uptype=r["uptype"])
        source = source or h
    for h in order:                                      # tables with only the AP itself: its details
        for r in tables[h][0][:1] if len(tables[h][0]) == 1 else []:
            cur = nodes.get(r["ip"])
            if cur is None:
                nodes[r["ip"]] = dict(r, parent="", link="unknown", rssi=None, uptype="", listed_by=None)
            else:
                for k in ("name", "bssid2", "bssid5", "sn"):
                    cur[k] = cur[k] or r[k]
    in_tables = {ip for ip, n in nodes.items() if n.get("listed_by")}
    root = mesh_root or (m if m else None)
    mesh = (disc.get(root) or {}).get("mesh")
    extra = list(HOSTS) + [ip for ip, a in disc.items() if not mesh or a.get("mesh") in (None, "", mesh)]
    for ip in extra:
        if ip not in nodes:
            nodes[ip] = {"index": "", "parent": "", "ip": ip, "name": "", "uptype": "", "rssi": None, "bssid2": "",
                         "bssid5": "", "sn": "", "join": [], "link": "unknown", "listed_by": None}
    if root in nodes and not mesh_root:
        nodes[root]["link"] = "root"
    for ip, n in nodes.items():
        n["id"] = ip
        if ip == root:
            n["parent"] = ""
        elif not n["parent"] or n["parent"] not in nodes:
            n["parent"] = root if root in nodes else ""
        n["managed"] = ip in APS
        if mesh_root:
            n["role"] = "master" if ip == mesh_root else "slave"
        else:
            n["role"] = ROLES.get(ip) or (disc.get(ip) or {}).get("role") or ("master" if ip == root else "slave")
        n["mac"] = (disc.get(ip) or {}).get("mac") or ""
        n["clients"] = []
    res = {"source": source or ("discovery" if disc else "roles"), "master": m, "mesh_master": mesh_root,
           "nodes": list(nodes.values()),
           "unlisted": [ip for ip in nodes if ip not in in_tables and ip != root] if any(t[0] for t in tables.values()) else [],
           "clients": with_clients, "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    if with_raw:
        res["raw"] = {h: t[1] for h, t in tables.items()}
    if with_clients:
        ap_macs = {x for n in nodes.values() for x in (n["bssid2"].lower(), n["bssid5"].lower(), n["mac"].lower()) if x}
        tails = {_mac_tail(x) for x in ap_macs}
        for c in POOL.map(clients, [h for h in HOSTS if h in nodes]):
            node = nodes[c["host"]]
            node["clients_ok"] = c["ok"]
            node["clients_source"] = c["source"]
            for x in c["clients"]:
                if x.get("role") == "uplink" or is_mesh_mac(x["mac"], ap_macs) or _mac_tail(x["mac"]) in tails:
                    continue
                node["clients"].append({k: x.get(k) for k in ("mac", "ip", "name", "band", "ssid", "rssi", "iface",
                                                               "tx_rate_mbps", "rx_rate_mbps", "connected_s")})
    return res


# ------------------------------------------------------------------ settings (persisted)
def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            SETTINGS.update({k: v for k, v in json.load(f).items() if k in SETTINGS})
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"settings: {e}", file=sys.stderr)


def save_settings():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(SETTINGS, f, indent=1)
        os.replace(tmp, SETTINGS_FILE)
        return None
    except Exception as e:
        return f"could not save settings to {SETTINGS_FILE}: {e}"


def master():
    if MASTER_HOST:
        return MASTER_HOST
    if SETTINGS.get("master") in APS:
        return SETTINGS["master"]
    return next((h for h in HOSTS if ROLES.get(h) == "master"), None) or \
        next((h for h in HOSTS if DISCOVERED["roles"].get(h) == "master"), None)


# ------------------------------------------------------------------ AP discovery (multicast, see discovery.py)
DISCOVERED = {"aps": [], "time": None, "error": None, "roles": {}}
HOSTS_LOCK = threading.Lock()


def add_hosts(new):
    """Add APs at runtime (automatic discovery). HOSTS and APS are changed in place, as everything refers to them."""
    with HOSTS_LOCK:
        if not AUTO_HOSTS:
            return []
        added = [h for h in new if h not in APS]
        for h in added:
            APS[h] = KaonAP(h, AP_USER, AP_PASSWORD)
        if added:
            HOSTS[:] = sorted(set(HOSTS) | set(added), key=_host_key)
        return added


def _host_key(h):
    parts = h.split(":")[0].split(".")
    return [int(p) if p.isdigit() else 0 for p in parts] if len(parts) == 4 else [999], h


def run_discovery(seconds=discovery.DEFAULT_SECONDS):
    """Search the network for Kaon APs. With automatic discovery on, the APs found are added to the list."""
    try:
        aps = discovery.discover(seconds)
        err = None
    except OSError as e:
        aps, err = [], f"discovery failed: {e} (multicast on UDP {discovery.PORT} must reach this host; " \
                       "in Docker use host networking, as in docker-compose.yml)"
    added = []
    if aps:
        DISCOVERED["roles"] = {a["ip"]: a["role"] for a in aps}
        if AUTO_HOSTS:
            added = add_hosts([a["ip"] for a in aps])
            if [a["ip"] for a in aps] != SETTINGS.get("discovered"):
                SETTINGS["discovered"] = [a["ip"] for a in aps]     # used at the next start until a scan answers
                save_settings()
    DISCOVERED.update(aps=aps, time=time.strftime("%Y-%m-%d %H:%M:%S"), error=err)
    if added:
        print(f"discovery: added {', '.join(added)}", file=sys.stderr)
    return discovery_view(added)


def discovery_view(added=()):
    seen = {a["ip"] for a in DISCOVERED["aps"]}
    return {"auto": AUTO_HOSTS, "time": DISCOVERED["time"], "error": DISCOVERED["error"], "added": list(added),
            "aps": [dict(a, configured=a["ip"] in APS) for a in DISCOVERED["aps"]],
            "missing": [h for h in HOSTS if DISCOVERED["time"] and h not in seen],
            "meshes": sorted({a["mesh"] for a in DISCOVERED["aps"] if a.get("mesh")})}


DISCOVERY_WAKE = threading.Event()       # set when the settings change: the loop looks at them again
DISCOVERY_THREAD = {"t": None}


def discovery_loop():
    """Automatic discovery: search at start (again every 30 s until something answers), then every
    DISCOVERY_MINUTES. Ends when automatic discovery is turned off."""
    while AUTO_HOSTS:
        DISCOVERY_WAKE.clear()
        run_discovery()
        if not DISCOVERED["aps"] and AUTO_HOSTS:
            run_discovery(discovery.PASSIVE_SECONDS)
        if not AUTO_HOSTS:
            break
        if not DISCOVERED["aps"]:
            DISCOVERY_WAKE.wait(30)
        elif DISCOVERY_MINUTES > 0:
            DISCOVERY_WAKE.wait(DISCOVERY_MINUTES * 60)
        else:
            DISCOVERY_WAKE.wait()            # only at start: wait for a change of the settings
    DISCOVERY_THREAD["t"] = None


def start_discovery():
    if AUTO_HOSTS and not (DISCOVERY_THREAD["t"] and DISCOVERY_THREAD["t"].is_alive()):
        DISCOVERY_THREAD["t"] = threading.Thread(target=discovery_loop, daemon=True, name="discovery")
        DISCOVERY_THREAD["t"].start()


# ------------------------------------------------------------------ configuration (Settings page, appconfig.py)
CONFIG_LOCK = threading.Lock()


def apply_config(cfg):
    """Make a configuration take effect at once: the module values, the AP list and their logins."""
    global AUTO_HOSTS, DISCOVERY_MINUTES, AP_USER, AP_PASSWORD, SSH_USER, SSH_PASSWORD, SSH_ENABLED, SSH_HOSTS, \
        MASTER_HOST, UI_USER, UI_PASSWORD_HASH, SESSION_HOURS, COOKIE_SECURE, GROUPING_WAIT, SYNC_WAIT, POLL
    old = dict(CONFIG)
    CONFIG.clear()
    CONFIG.update(cfg)
    AUTO_HOSTS = cfg["auto_hosts"]
    DISCOVERY_MINUTES = float(cfg["discovery_minutes"])
    AP_USER, AP_PASSWORD = cfg["ap_user"], cfg["ap_password"]
    SSH_USER = cfg["ssh_user"] or AP_USER
    SSH_PASSWORD = cfg["ssh_password"] or AP_PASSWORD
    SSH_ENABLED = cfg["ssh_enabled"] and ssh_shell.paramiko is not None
    SSH_HOSTS = list(cfg["ssh_hosts"])
    ssh_shell.ESCAPE = cfg["ssh_escape"]
    MASTER_HOST = cfg["master_host"]
    UI_USER, UI_PASSWORD_HASH = cfg["ui_user"], cfg["ui_password_hash"]
    SESSION_HOURS, COOKIE_SECURE = float(cfg["session_hours"]), cfg["cookie_secure"]
    GROUPING_WAIT, SYNC_WAIT, POLL = int(cfg["grouping_wait"]), int(cfg["sync_wait"]), float(cfg["poll_seconds"])

    if AUTO_HOSTS:
        found = [a["ip"] for a in DISCOVERED["aps"]] or [h for h in SETTINGS.get("discovered", []) if isinstance(h, str)]
        want = found if not old.get("auto_hosts") or not HOSTS else list(HOSTS)
    else:
        want = list(cfg["hosts"])
    relogin = (old.get("ap_user"), old.get("ap_password")) != (AP_USER, AP_PASSWORD)
    with HOSTS_LOCK:
        for h in [h for h in APS if h not in want]:
            APS.pop(h, None)
            ROLES.pop(h, None)
        for h in want:
            if relogin or h not in APS:
                APS[h] = KaonAP(h, AP_USER, AP_PASSWORD)
        HOSTS[:] = sorted(set(want), key=_host_key) if AUTO_HOSTS else want
    if SETTINGS.get("master") and SETTINGS["master"] not in APS:
        SETTINGS["master"] = ""
    DISCOVERY_WAKE.set()
    start_discovery()


def init_config():
    """Load config.json (importing an old .env the first time) and apply it."""
    cfg, note = appconfig.load(CONFIG_FILE)
    if note:
        print(f"settings: {note}", file=sys.stderr)
    apply_config(cfg)


def save_config(cfg):
    """Store and apply a changed configuration. Returns an error message or None."""
    with CONFIG_LOCK:
        err = appconfig.save(CONFIG_FILE, cfg)
        if err:
            return err
        apply_config(cfg)
    return None


def job_running():
    cur = JOBS.get(CURRENT_JOB["id"])
    return bool(cur and not cur.done)


def needs_setup():
    return not EMBEDDED and not UI_PASSWORD_HASH


# ------------------------------------------------------------------ extra SSIDs: identical on every AP
SYNC_KEYS = ("status", "ssid", "isolate", "hidden")


def same_wlan(a, b):
    return all(a.get(k) == b.get(k) for k in SYNC_KEYS) and \
        (a.get("encryption") or {}).get("method") == (b.get("encryption") or {}).get("method") and \
        (a.get("encryption") or {}).get("key") == (b.get("encryption") or {}).get("key")


def wlan_to_changes(w):
    e = w.get("encryption") or {}
    return {"status": w.get("status"), "ssid": w.get("ssid"), "isolate": w.get("isolate"), "hidden": w.get("hidden"),
            "method": e.get("method"), "key": e.get("key")}


def read_host_slots(host):
    out = {}
    for r, sl in GUEST_SLOTS:
        try:
            out[f"{r}/{sl}"] = APS[host].get_guest(r, sl)
        except APError as e:
            out[f"{r}/{sl}"] = {"_error": str(e)}
            if re.search(r"refused|timed out|No route|unreachable", str(e)):
                break
    return out


def extra_state():
    data = dict(zip(HOSTS, POOL.map(read_host_slots, HOSTS)))
    m = master()
    slots = []
    for r, sl in GUEST_SLOTS:
        k = f"{r}/{sl}"
        ref = data.get(m, {}).get(k) if m else None
        per = {}
        for h in HOSTS:
            w = data[h].get(k)
            if not w or "_error" in w:
                per[h] = "error"
            elif ref and "_error" not in ref:
                per[h] = "same" if same_wlan(w, ref) else "differs"
            else:
                per[h] = "unknown"
        slots.append({"radio": r, "slot": sl, "band": BANDS[r], "iface": iface_name(r, sl),
                      "master": ref if ref and "_error" not in ref else None, "hosts": per})
    return {"master": m, "slots": slots,
            "errors": {h: [v["_error"] for v in d.values() if "_error" in v][:1] for h, d in data.items()}}


# ------------------------------------------------------------------ jobs (one mesh change at a time)
JOBS = {}
JOB_LOCK = threading.Lock()
CURRENT_JOB = {"id": None}


class Job:
    def __init__(self, title):
        self.id = secrets.token_hex(6)
        self.title = title
        self.log = []
        self.done = False
        self.ok = None
        self.started = time.time()

    def add(self, msg, level="info"):
        self.log.append({"t": round(time.time() - self.started), "msg": msg, "level": level})
        print(f"[job {self.id}] {msg}", file=sys.stderr)

    def view(self):
        return {"id": self.id, "title": self.title, "log": self.log, "done": self.done, "ok": self.ok,
                "elapsed": round(time.time() - self.started)}


def start_job(title, fn):
    """Run fn(job) -> bool in a thread. Refuses if another job is running (returns None)."""
    with JOB_LOCK:
        cur = JOBS.get(CURRENT_JOB["id"])
        if cur and not cur.done:
            return None
        job = Job(title)
        JOBS[job.id] = job
        CURRENT_JOB["id"] = job.id
        for old in sorted(JOBS.values(), key=lambda j: j.started)[:-20]:
            JOBS.pop(old.id, None)

    def run():
        try:
            job.ok = bool(fn(job))
        except Exception as e:  # pragma: no cover
            job.add(f"internal error: {e}", "err")
            job.ok = False
        job.done = True
        job.add("finished – " + ("OK" if job.ok else "with problems"), "ok" if job.ok else "err")
    threading.Thread(target=run, daemon=True).start()
    return job


def master_write(job, label, write):
    """Call write() on the master; while the mesh is grouping (HTTP 201 'mesh grouping'), wait and retry."""
    end = time.time() + GROUPING_WAIT
    while True:
        try:
            res = write()
        except APError as e:
            job.add(f"{label}: {e}", "err")
            return None
        if res.get("ok"):
            job.add(f"{label}: accepted by the master", "ok")
            return res
        if res.get("busy") and time.time() < end:
            job.add(f"{label}: mesh is still grouping (previous change spreading) – retrying in {int(POLL)} s")
            time.sleep(POLL)
            continue
        job.add(f"{label}: refused – {res.get('error') or res}", "err")
        return None


def wait_slaves(job, m, expect, read, label):
    """Poll every slave until read(host) matches expect(host_value) for all, or SYNC_WAIT passes."""
    slaves = [h for h in HOSTS if h != m]
    pending = set(slaves)
    end = time.time() + SYNC_WAIT
    job.add(f"{label}: waiting for the mesh to update {len(slaves)} slave(s)…")
    while pending and time.time() < end:
        time.sleep(POLL)
        for h in sorted(pending):
            try:
                if expect(read(h)):
                    pending.discard(h)
                    job.add(f"{label}: {h} updated", "ok")
            except APError:
                pass        # a slave may be briefly unreachable while its Wi-Fi restarts
    for h in sorted(pending):
        job.add(f"{label}: {h} did NOT follow within {SYNC_WAIT} s", "err")
    return not pending


def extra_job(sl, base, bands):
    def fn(job):
        m = master()
        if not m:
            job.add("no mesh master known – choose it at the top of the page", "err")
            return False
        job.add(f"master is {m}; only the master is written, the mesh updates the slaves")
        targets = {}
        for r in sorted(int(k) for k in bands):
            ch = dict(base, status="enable" if bands.get(str(r)) else "disable")
            res = master_write(job, f"{BANDS[r]} {iface_name(r, sl)}", lambda r=r, ch=ch: APS[m].set_guest(r, sl, ch))
            if not res:
                return False
            targets[r] = res["after"]
        ok = True
        for r, want in targets.items():
            ok &= wait_slaves(job, m, lambda w, want=want: same_wlan(w, want),
                              lambda h, r=r: APS[h].get_guest(r, sl), f"{BANDS[r]} {iface_name(r, sl)}")
        return ok
    return fn


def disable_job(sl, radios=(0, 1)):
    def fn(job):
        m = master()
        if not m:
            job.add("no mesh master known – choose it at the top of the page", "err")
            return False
        job.add(f"master is {m}; only the master is written, the mesh updates the slaves")
        changed = []
        for r in radios:
            label = f"{BANDS[r]} {iface_name(r, sl)}"
            try:
                cur = APS[m].get_guest(r, sl)
            except APError as e:
                job.add(f"{label}: {e}", "err")
                return False
            if cur.get("status") != "enable":
                job.add(f"{label}: already off on the master")
                continue
            if not master_write(job, f"{label} disable", lambda r=r: APS[m].set_guest(r, sl, {"status": "disable"})):
                return False
            changed.append(r)
        ok = True
        for r in radios:     # check the slaves, also for bands that were already off on the master
            ok &= wait_slaves(job, m, lambda w: w.get("status") != "enable",
                              lambda h, r=r: APS[h].get_guest(r, sl), f"{BANDS[r]} {iface_name(r, sl)} off")
        return ok
    return fn


def resync_job(job):
    """Compare every slave with the master; for differing slots, re-send the master's values to the master."""
    m = master()
    if not m:
        job.add("no mesh master known", "err")
        return False
    try:
        ref = {(r, sl): APS[m].get_guest(r, sl) for r, sl in GUEST_SLOTS}
    except APError as e:
        job.add(f"master unreadable: {e}", "err")
        return False
    differing = set()
    for h in HOSTS:
        if h == m:
            continue
        for key, w in ref.items():
            try:
                if not same_wlan(APS[h].get_guest(*key), w):
                    differing.add(key)
                    job.add(f"{h} {iface_name(*key)} differs from the master")
            except APError as e:
                job.add(f"{h}: unreachable ({e})", "err")
                break
    if not differing:
        job.add("all slaves are identical to the master", "ok")
        return True
    ok = True
    for r, sl in sorted(differing):
        res = master_write(job, f"re-send {iface_name(r, sl)}", lambda r=r, sl=sl: APS[m].set_guest(r, sl, wlan_to_changes(ref[(r, sl)])))
        if not res:
            ok = False
            continue
        ok &= wait_slaves(job, m, lambda w, want=res["after"]: same_wlan(w, want),
                          lambda h, r=r, sl=sl: APS[h].get_guest(r, sl), iface_name(r, sl))
    return ok


def main_job(changes):
    def fn(job):
        m = master()
        if not m:
            job.add("no mesh master known", "err")
            return False

        def write():
            res = APS[m].set_main(changes)
            return {"ok": 200 <= res["status"] < 300 and not res["refused"], "busy": res["busy"],
                    "error": res["error"] or f"HTTP {res['status']}"}
        if not master_write(job, "main Wi-Fi", write):
            return False
        job.add(f"the master restarts its Wi-Fi – waiting {int(MAIN_SETTLE)} s")
        time.sleep(MAIN_SETTLE)
        want = {}
        try:
            cur = APS[m].main_view(APS[m].get_wireless())
            want = {r: (cur[r]["ssid"], cur[r]["encryption"]["method"], cur[r]["encryption"]["key"]) for r in (0, 1)}
        except APError as e:
            job.add(f"master not readable yet ({e}) – comparing with the requested values")
        for r, ch in changes.items():
            if r not in want or ch.get("ssid") and want[r][0] != ch["ssid"]:
                job.add(f"{BANDS[r]}: master reports {want.get(r, ('?',))[0]!r}, expected {ch.get('ssid')!r}", "err")

        def read(h):
            v = APS[h].main_view(APS[h].get_wireless())
            return {r: (v[r]["ssid"], v[r]["encryption"]["method"], v[r]["encryption"]["key"]) for r in (0, 1)}
        return wait_slaves(job, m, lambda v: all(v[r] == want[r] for r in want), read, "main Wi-Fi") if want else False
    return fn


# ------------------------------------------------------------------ link aggregation (per AP, over SSH)
def lag_cfg(host):
    return lag.clean_cfg(SETTINGS.get("lag", {}).get(host))


def lag_status(host):
    ok, out = ssh_shell.run_script(host, SSH_USER, SSH_PASSWORD, lag.STATUS_SCRIPT)
    if not ok:
        raise APError(out.splitlines()[0] if out else "SSH failed")
    return lag.parse_status(out)


def wait_web(job, host, secs=300):
    """Wait until the AP answers its web API again (after a reboot)."""
    end = time.time() + secs
    time.sleep(40)
    while time.time() < end:
        try:
            APS[host].get_guest(0, 1)
            job.add(f"{host} is back online", "ok")
            return True
        except APError:
            time.sleep(10)
    job.add(f"{host} did not come back within {secs} s", "err")
    return False


def lag_test_job(host, cfg, force=False):
    def fn(job):
        job.add(f"checking {host} over SSH…")
        try:
            st = lag_status(host)
        except APError as e:
            job.add(f"SSH status failed: {e}", "err")
            return False
        if st["bond"]:
            job.add("a bond is already active on this AP – remove it first (or reboot if it is only a test)", "err")
            return False
        if st["wireless_uplink"] and not force:
            job.add("refused: this AP uses a WIRELESS mesh uplink – bonding its Ethernet ports to a switch can create a "
                    "loop. Use it on the AP that is wired to the router.", "err")
            return False
        job.add(f"settings: {cfg['mode']}, hash {cfg['hash']}, LACP {cfg['lacp']}, miimon {cfg['miimon']} ms, "
                f"flow cache {'off' if cfg['fcoff'] else 'on'}")
        ok, out = ssh_shell.run_script(host, SSH_USER, SSH_PASSWORD, lag.upload_and_apply_cmd(cfg))
        if not ok or "started" not in out:
            job.add(f"could not start the bond script: {out[-300:]}", "err")
            return False
        job.add(f"bond is being built – the AP is unreachable for a moment. It reboots itself after "
                f"{lag.CONFIRM_SECS} s unless the app reaches it again and confirms.")
        time.sleep(20)
        end = time.time() + lag.CONFIRM_SECS - 40
        while time.time() < end:
            try:
                st = lag_status(host)
            except APError:
                job.add("not reachable yet – retrying")
                time.sleep(10)
                continue
            if not st["bond"]:
                job.add("reachable, but no bond0 yet – waiting")
                time.sleep(10)
                continue
            ok, out = ssh_shell.run_script(host, SSH_USER, SSH_PASSWORD, lag.CONFIRM_CMD)
            if not ok or "confirmed" not in out:
                job.add("confirm failed – retrying")
                time.sleep(5)
                continue
            b = st["bond"]
            job.add(f"reachable over the bond – CONFIRMED (kept until reboot). Mode: {b['mode']}", "ok")
            for sl in b["slaves"]:
                job.add(f"  {sl['name']}: link {sl['mii']}, {sl['speed'] or '?'}, aggregator {sl['aggregator'] or '-'}",
                        "ok" if (sl["mii"] or "").lower() == "up" else "err")
            for w in st["warnings"]:
                job.add("warning: " + w, "err")
            job.add("if everything works, press 'Make permanent'; otherwise just restart the AP to undo it")
            return True
        job.add(f"the AP did not answer over the bond – it rolls back by rebooting at {lag.CONFIRM_SECS} s", "err")
        wait_web(job, host)
        return False
    return fn


def lag_persist_job(host):
    def fn(job):
        try:
            st = lag_status(host)
        except APError as e:
            job.add(f"SSH status failed: {e}", "err")
            return False
        if not st["bond"] or not st["confirmed"]:
            job.add("no confirmed test bond on this AP – run 'Test' first", "err")
            return False
        ok, out = ssh_shell.run_script(host, SSH_USER, SSH_PASSWORD, lag.PERSIST_CMD)
        if ok and "persisted" in out:
            job.add(f"installed {lag.RC_LINK} – the bond is now built at every boot", "ok")
            job.add("a firmware update (or factory reset) removes it again")
            return True
        job.add(f"could not install the boot script: {out[-300:]}", "err")
        return False
    return fn


def lag_remove_job(host):
    def fn(job):
        ok, out = ssh_shell.run_script(host, SSH_USER, SSH_PASSWORD, lag.REMOVE_CMD)
        if not ok or "removed" not in out:
            job.add(f"could not remove the boot script: {out[-300:]}", "err")
            return False
        job.add("boot script removed – restarting the AP to return to normal Ethernet", "ok")
        try:
            APS[host].reboot()
        except APError:
            pass
        if not wait_web(job, host):
            return False
        try:
            st = lag_status(host)
            job.add("no bond any more" if not st["bond"] else "bond still active?!", "ok" if not st["bond"] else "err")
            return not st["bond"]
        except APError as e:
            job.add(f"SSH status after reboot failed: {e}", "err")
            return False
    return fn


# ------------------------------------------------------------------ VLAN per extra SSID (all APs, over SSH)
def vlan_ifmap():
    return vlan.clean_map(SETTINGS.get("vlans"))


def vlan_status(host, ifmap=None):
    if not ssh_ok(host):
        return {"host": host, "ok": False, "error": "SSH not enabled for this AP"}
    ok, out = ssh_shell.run_script(host, SSH_USER, SSH_PASSWORD, vlan.STATUS_SCRIPT)
    if not ok:
        return {"host": host, "ok": False, "error": out.splitlines()[0] if out else "SSH failed"}
    return {"host": host, "ok": True, **vlan.parse_status(out, vlan_ifmap() if ifmap is None else ifmap)}


def vlan_job(persist):
    def fn(job):
        ifmap = vlan_ifmap()
        missing = [h for h in HOSTS if not ssh_ok(h)]
        if missing:
            job.add("refused: VLANs must be set on EVERY AP, otherwise clients of that SSID on an AP without "
                    f"SSH land in the main LAN. No SSH for: {', '.join(missing)} (Settings → SSH)", "err")
            return False
        job.add("VLANs: " + (", ".join(f"{i} → VLAN {v}" for i, v in sorted(ifmap.items())) or "none (removing all)"))
        pre = list(POOL.map(lambda h: vlan_status(h, ifmap), HOSTS))
        bad = [p for p in pre if not p["ok"] or (ifmap and not p["supported"])]
        for p in bad:
            job.add(f"{p['host']}: " + (p.get("error") or "no 802.1Q VLAN support (/proc/net/vlan missing)"), "err")
        if bad:
            job.add("nothing was changed", "err")
            return False
        ok_all = True
        for h in HOSTS:
            ok, out = ssh_shell.run_script(h, SSH_USER, SSH_PASSWORD, vlan.apply_cmd(ifmap))
            if not ok or "applied" not in out:
                job.add(f"{h}: apply failed – {out[-200:]}", "err")
                ok_all = False
                continue
            job.add(f"{h}: applied", "ok")
            if persist:
                ok, out = ssh_shell.run_script(h, SSH_USER, SSH_PASSWORD, vlan.persist_cmd(ifmap))
                if ok and "persisted" in out:
                    job.add(f"{h}: {'kept after reboot' if ifmap else 'boot hook removed'}", "ok")
                else:
                    job.add(f"{h}: could not make it permanent – {out[-200:]}", "err")
                    ok_all = False
        if not ifmap:
            return ok_all
        job.add("checking the bridges on every AP…")
        time.sleep(8)
        for h in HOSTS:
            st = vlan_status(h, ifmap)
            if not st["ok"]:
                job.add(f"{h}: status failed – {st['error']}", "err")
                ok_all = False
                continue
            for c in st["checks"]:
                if c["ok"]:
                    job.add(f"{h}: {c['iface']} in VLAN {c['vid']} via {', '.join(c['trunks'])}", "ok")
                elif c["in_bridge"]:
                    job.add(f"{h}: {c['iface']} is in brv{c['vid']} but has no tagged uplink yet", "err")
                    ok_all = False
            for leak in st["leaks"]:
                job.add(f"{h}: {leak} is still in br0 (main LAN)", "err")
                ok_all = False
        return ok_all
    return fn


def enforcer():
    while True:
        time.sleep(30)
        if not SETTINGS.get("enforce"):
            ENFORCE_STATE["next_run"] = None
            continue
        now = time.time()
        interval = max(1, int(SETTINGS.get("interval_min") or 10)) * 60
        if ENFORCE_STATE["next_run"] is None:
            ENFORCE_STATE["next_run"] = now + 60
        if now >= ENFORCE_STATE["next_run"]:
            job = start_job("auto-sync check", resync_job)
            ENFORCE_STATE["next_run"] = now + (interval if job else 60)   # busy with another change: try again soon
            if job:
                while not job.done:
                    time.sleep(2)
                ENFORCE_STATE.update(last_run=time.strftime("%Y-%m-%d %H:%M:%S"),
                                     last_result={"ok": job.ok, "summary": job.log[-2]["msg"] if len(job.log) > 1 else ""})


def set_one(host, r, s, changes):
    try:
        return {"host": host, **APS[host].set_guest(r, s, changes)}
    except APError as e:
        return {"host": host, "ok": False, "error": str(e)}


# ------------------------------------------------------------------ login sessions
SESSIONS = {}          # token -> (user, expiry)
FAILS = {}             # ip -> [timestamps of failed logins]
SESS_LOCK = threading.Lock()


def new_session(user, remember):
    tok = secrets.token_urlsafe(32)
    ttl = 30 * 86400 if remember else SESSION_HOURS * 3600
    with SESS_LOCK:
        now = time.time()
        for t in [t for t, (_, exp) in SESSIONS.items() if exp < now]:
            del SESSIONS[t]
        SESSIONS[tok] = (user, now + ttl)
    return tok, int(ttl)


def session_user(tok):
    with SESS_LOCK:
        v = SESSIONS.get(tok or "")
        if v and v[1] > time.time():
            return v[0]
        SESSIONS.pop(tok or "", None)
    return None


def too_many_fails(ip):
    with SESS_LOCK:
        lst = [t for t in FAILS.get(ip, []) if t > time.time() - 300]
        FAILS[ip] = lst
        return len(lst) >= 5


def add_fail(ip):
    with SESS_LOCK:
        FAILS.setdefault(ip, []).append(time.time())


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "KaonManager/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def _user(self):
        if needs_setup():
            return None          # no login created yet: only the setup form is served
        return session_user(self._cookie(COOKIE))

    def _set_cookie(self, value, max_age):
        c = f"{COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
        return c + ("; Secure" if COOKIE_SECURE else "")

    def _redirect(self, where):
        self.send_response(302)
        self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _static(self, name):
        with open(os.path.join(STATIC, name), "rb") as f:
            return self._send(200, raw=f.read(), ctype="text/html; charset=utf-8")

    def _send(self, code, obj=None, ctype="application/json", raw=None, headers=()):
        body = raw if raw is not None else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n).decode() or "{}")

    def _route(self, method):
        u = urlparse(self.path)
        p = [x for x in u.path.split("/") if x]
        ip = self.client_address[0]
        if method in ("PUT", "POST") and "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._send(415, {"error": "JSON body required"})
        # --- public routes
        if method == "GET" and p == ["login"]:
            return self._redirect("/") if self._user() else self._static("login.html")
        if method == "GET" and p == ["api", "setup"]:
            return self._send(200, {"setup": needs_setup(), "version": VERSION})
        if method == "POST" and p == ["api", "setup"]:
            # first start: whoever opens the page first creates the app's login
            b = self._body()
            errs = appconfig.check_new_login(b.get("user"), b.get("password"))
            if errs:
                return self._send(400, {"ok": False, "errors": errs, "error": "; ".join(errs.values())})
            with CONFIG_LOCK:
                if not needs_setup():
                    return self._send(409, {"ok": False, "error": "The login has already been created – sign in."})
                cfg = dict(CONFIG, ui_user=str(b["user"]).strip(), ui_password_hash=appconfig.hash_password(str(b["password"])))
                err = appconfig.save(CONFIG_FILE, cfg)
                if err:
                    return self._send(500, {"ok": False, "error": err})
                apply_config(cfg)
            print(f"settings: login created for {UI_USER!r} from {ip}", file=sys.stderr)
            tok, ttl = new_session(UI_USER, bool(b.get("remember")))
            return self._send(200, {"ok": True}, headers=[("Set-Cookie", self._set_cookie(tok, ttl))])
        if method == "POST" and p == ["api", "login"]:
            if needs_setup():
                return self._send(409, {"error": "No login has been created yet.", "setup": True})
            if too_many_fails(ip):
                return self._send(429, {"error": "Too many failed logins – wait 5 minutes."})
            b = self._body()
            u_ok = hmac.compare_digest(str(b.get("user", "")).encode(), UI_USER.encode())
            p_ok = appconfig.check_password(str(b.get("password", "")), UI_PASSWORD_HASH)
            if EMBEDDED or not (u_ok and p_ok):
                add_fail(ip)
                time.sleep(1)
                return self._send(401, {"error": "Wrong user name or password"})
            tok, ttl = new_session(UI_USER, bool(b.get("remember")))
            return self._send(200, {"ok": True}, headers=[("Set-Cookie", self._set_cookie(tok, ttl))])
        if method == "POST" and p == ["api", "logout"]:
            with SESS_LOCK:
                SESSIONS.pop(self._cookie(COOKIE) or "", None)
            return self._send(200, {"ok": True}, headers=[("Set-Cookie", self._set_cookie("", 0))])
        # --- everything else needs a session
        user = self._user()
        if not user:
            return self._redirect("/login") if (method == "GET" and p[:1] != ["api"]) else self._send(401, {"error": "login required"})
        try:
            if method == "GET" and not p:
                return self._static("index.html")
            if method == "GET" and p == ["api", "me"]:
                return self._send(200, {"user": user, "login": not EMBEDDED, "version": VERSION})
            if p[:1] != ["api"]:
                return self._send(404, {"error": "not found"})
            if method == "GET" and p == ["api", "config"]:
                return self._send(200, {"hosts": HOSTS, "bands": BANDS, "methods": METHODS,
                                        "main_methods": MAIN_METHODS,
                                        "lag": {"modes": lag.MODES, "hashes": lag.HASHES, "lacp_rates": lag.LACP_RATES,
                                                "confirm_secs": lag.CONFIRM_SECS},
                                        "slots": [{"radio": r, "slot": s, "band": BANDS[r], "iface": iface_name(r, s)}
                                                  for r, s in GUEST_SLOTS],
                                        "ssh": SSH_ENABLED, "ssh_hosts": [h for h in HOSTS if ssh_ok(h)],
                                        "password_set": bool(AP_PASSWORD), "master_host": MASTER_HOST or None, "version": VERSION, "user": user,
                                        "login": not EMBEDDED, "auto_hosts": AUTO_HOSTS, "platform": PLATFORM})
            # the Settings page (config.json)
            if method == "GET" and p == ["api", "configuration"]:
                return self._send(200, self._config_view())
            if method == "PUT" and p == ["api", "configuration"]:
                if job_running():
                    return self._send(409, {"ok": False, "error": "A change on the APs is still running – save the settings when it has finished."})
                b = self._body()
                with CONFIG_LOCK:
                    new, errs = appconfig.update(CONFIG, b, embedded=EMBEDDED)
                    if errs:
                        return self._send(400, {"ok": False, "errors": errs, "error": "; ".join(f"{k}: {v}" for k, v in errs.items())})
                    login_changed = (new["ui_user"], new["ui_password_hash"]) != (CONFIG["ui_user"], CONFIG["ui_password_hash"])
                    err = appconfig.save(CONFIG_FILE, new)
                    if err:
                        return self._send(500, {"ok": False, "error": err})
                    apply_config(new)
                headers = []
                if login_changed:            # sign out everywhere else; this browser gets a new session
                    with SESS_LOCK:
                        SESSIONS.clear()
                    tok, ttl = new_session(UI_USER, True)
                    headers.append(("Set-Cookie", self._set_cookie(tok, ttl)))
                return self._send(200, {"ok": True, **self._config_view()}, headers=headers)
            # mesh topology (?clients=1: with the Wi-Fi clients of every AP)
            if method == "GET" and p == ["api", "topology"]:
                q = parse_qs(u.query)
                return self._send(200, topology((q.get("clients") or ["0"])[0] == "1", (q.get("raw") or ["0"])[0] == "1"))
            # /api/ap/<host>/...
            if len(p) >= 4 and p[1] == "ap":
                host = p[2]
                if host not in APS:
                    return self._send(404, {"error": "unknown AP"})
                if method == "GET" and p[3] == "summary":
                    return self._send(200, summary(host))
                if method == "GET" and p[3] == "diag":
                    if not ssh_ok(host):
                        return self._send(200, {"ok": False, "output": "SSH not enabled for this AP (Settings → SSH)"})
                    ok, out = ssh_shell.run_script(host, SSH_USER, SSH_PASSWORD, ssh_shell.DIAG_SCRIPT)
                    return self._send(200, {"ok": ok, "output": out})
                if method == "GET" and p[3] == "clients":
                    return self._send(200, clients(host))
                if method == "GET" and p[3] == "raw":
                    path = (parse_qs(u.query).get("path") or [""])[0].lstrip("/")
                    if not re.fullmatch(r"api/[A-Za-z0-9_\-/*.]+", path):
                        return self._send(400, {"error": "path must look like api/..."})
                    st, data = APS[host].request("GET", path)
                    return self._send(200, {"status": st, "data": data})
                if method == "GET" and p[3] == "main":
                    try:
                        return self._send(200, {"host": host, "ok": True, "main": APS[host].main_view(APS[host].get_wireless())})
                    except APError as e:
                        return self._send(200, {"host": host, "ok": False, "error": str(e)})
                if method == "PUT" and p[3] == "main":
                    b = self._body()
                    if host != master() and ROLES.get(host) == "slave" and not b.get("force"):
                        return self._send(409, {"ok": False, "error": "This AP is a mesh slave. Change the main SSID on the master; "
                                                                     "the mesh copies it to the slaves."})
                    changes, errs = {}, []
                    for r in (0, 1):
                        ch = b.get(str(r))
                        if ch:
                            ch = clean_changes(ch)
                            errs += [f"{BANDS[r]}: {e}" for e in validate(ch, MAIN_METHODS)]
                            changes[r] = ch
                    if errs or not changes:
                        return self._send(400, {"ok": False, "error": "; ".join(errs) or "nothing to change"})
                    try:
                        res = APS[host].set_main(changes)
                    except APError as e:
                        return self._send(200, {"host": host, "ok": False, "error": str(e)})
                    return self._send(200, {"host": host, "ok": 200 <= res["status"] < 300, **res})
                if method == "POST" and p[3] == "reboot":
                    try:
                        return self._send(200, {"host": host, **APS[host].reboot()})
                    except APError as e:   # the AP often drops the connection while going down
                        return self._send(200, {"host": host, "ok": True, "status": None, "response": f"no answer ({e}) – probably rebooting"})
                if method == "GET" and p[3] == "guest" and len(p) == 6:
                    r, sl = int(p[4]), int(p[5])
                    if (r, sl) not in GUEST_SLOTS:
                        return self._send(400, {"error": "bad slot"})
                    try:
                        return self._send(200, {"host": host, "ok": True, "wlan": APS[host].get_guest(r, sl)})
                    except APError as e:
                        return self._send(200, {"host": host, "ok": False, "error": str(e)})
                if method == "PUT" and p[3] == "guest" and len(p) == 6:
                    r, s = int(p[4]), int(p[5])
                    if (r, s) not in GUEST_SLOTS:
                        return self._send(400, {"error": "bad slot"})
                    ch = clean_changes(self._body())
                    errs = validate(ch)
                    if errs:
                        return self._send(400, {"ok": False, "error": "; ".join(errs)})
                    return self._send(200, set_one(host, r, s, ch))
            # AP discovery
            if method == "GET" and p == ["api", "discover"]:
                return self._send(200, discovery_view())
            if method == "POST" and p == ["api", "discover"]:
                secs = float(self._body().get("seconds") or discovery.DEFAULT_SECONDS)
                return self._send(200, run_discovery(max(1.0, min(60.0, secs))))
            # VLAN per extra SSID
            if method == "GET" and p == ["api", "vlan"]:
                return self._send(200, {"config": SETTINGS.get("vlans", {}), "ssh_hosts": [h for h in HOSTS if ssh_ok(h)],
                                        "all_ssh": all(ssh_ok(h) for h in HOSTS)})
            if method == "PUT" and p == ["api", "vlan"]:
                b = self._body()
                try:
                    vlan.clean_map(b)
                except (ValueError, TypeError) as e:
                    return self._send(400, {"ok": False, "error": str(e)})
                SETTINGS["vlans"] = {k: (int(v) if v not in (None, "", 0, "0") else None) for k, v in b.items()}
                return self._send(200, {"ok": True, "config": SETTINGS["vlans"], "warning": save_settings()})
            if method == "GET" and p == ["api", "vlan", "status"]:
                return self._send(200, {"aps": list(POOL.map(vlan_status, HOSTS))})
            if method == "POST" and p == ["api", "vlan", "apply"]:
                persist = bool(self._body().get("persist"))
                job = start_job("VLAN apply", vlan_job(persist))
                return self._send(200, {"job": job.id}) if job else self._send(409, {"error": "another change is still running"})
            # /api/lag/<host>/(status|config|test|persist|remove)
            if len(p) == 4 and p[:2] == ["api", "lag"]:
                host, action = p[2], p[3]
                if host not in APS:
                    return self._send(404, {"error": "unknown AP"})
                if not ssh_ok(host):
                    return self._send(400, {"ok": False, "error": "SSH is not enabled for this AP (Settings → SSH)"})
                if method == "GET" and action == "status":
                    try:
                        return self._send(200, {"ok": True, "config": lag_cfg(host), **lag_status(host)})
                    except APError as e:
                        return self._send(200, {"ok": False, "error": str(e), "config": lag_cfg(host)})
                if method == "PUT" and action == "config":
                    try:
                        cfg = lag.clean_cfg(self._body())
                    except (ValueError, TypeError) as e:
                        return self._send(400, {"ok": False, "error": str(e)})
                    SETTINGS.setdefault("lag", {})[host] = cfg
                    return self._send(200, {"ok": True, "config": cfg, "warning": save_settings()})
                jobs = {"test": lambda: lag_test_job(host, lag_cfg(host), bool(self._body().get("force"))),
                        "persist": lambda: lag_persist_job(host), "remove": lambda: lag_remove_job(host)}
                if method == "POST" and action in jobs:
                    job = start_job(f"link aggregation {action} on {host}", jobs[action]())
                    return self._send(200, {"job": job.id}) if job else self._send(409, {"error": "another change is still running"})
            if method == "GET" and p == ["api", "settings"]:
                return self._send(200, {**SETTINGS, "master_effective": master(), "master_fixed": bool(MASTER_HOST),
                                        "enforce_state": ENFORCE_STATE})
            if method == "PUT" and p == ["api", "settings"]:
                b = self._body()
                if "master" in b and (b["master"] in APS or b["master"] == ""):
                    SETTINGS["master"] = b["master"]
                if "enforce" in b:
                    SETTINGS["enforce"] = bool(b["enforce"])
                    ENFORCE_STATE["next_run"] = None
                if "interval_min" in b:
                    SETTINGS["interval_min"] = max(1, min(1440, int(b["interval_min"])))
                err = save_settings()
                return self._send(200, {**SETTINGS, "master_effective": master(), "warning": err})
            if method == "GET" and p == ["api", "extra"]:
                return self._send(200, extra_state())
            if method == "POST" and p == ["api", "extra", "sync"]:
                job = start_job("make all APs match master", resync_job)
                return self._send(200, {"job": job.id}) if job else self._send(409, {"error": "another change is still running"})
            if method == "GET" and len(p) == 3 and p[:2] == ["api", "jobs"]:
                job = JOBS.get(CURRENT_JOB["id"]) if p[2] == "current" else JOBS.get(p[2])
                return self._send(200, job.view()) if job else self._send(404, {"error": "no such job"})
            # /api/extra/<radio>/<slot>           PUT  body: status, ssid, key, method, isolate, hidden  (one band)
            # /api/extra/<radio>/<slot>/disable  POST                                                 (one band)
            if len(p) in (4, 5) and p[:2] == ["api", "extra"] and p[2].isdigit() and p[3].isdigit():
                r, sl = int(p[2]), int(p[3])
                if (r, sl) not in GUEST_SLOTS:
                    return self._send(400, {"error": "bad slot"})
                if method == "POST" and len(p) == 5 and p[4] == "disable":
                    job = start_job(f"disable {BANDS[r]} {iface_name(r, sl)}", disable_job(sl, (r,)))
                    return self._send(200, {"job": job.id}) if job else self._send(409, {"error": "another change is still running"})
                if method == "PUT" and len(p) == 4:
                    b = self._body()
                    base = clean_changes(b)
                    enabled = base.pop("status", "enable") == "enable"
                    if not base.get("key"):
                        base.pop("key", None)    # keep the master's current password
                    errs = validate(base)
                    if errs:
                        return self._send(400, {"ok": False, "error": "; ".join(errs)})
                    job = start_job(f"{BANDS[r]} {iface_name(r, sl)}", extra_job(sl, base, {str(r): enabled}))
                    return self._send(200, {"job": job.id}) if job else self._send(409, {"error": "another change is still running"})
            # /api/extra/<slot>/disable  -> switch the slot off on both bands (master only)
            if method == "POST" and len(p) == 4 and p[:2] == ["api", "extra"] and p[3] == "disable":
                sl = int(p[2])
                if sl not in (1, 2):
                    return self._send(400, {"error": "bad slot"})
                job = start_job(f"disable extra SSID slot {sl}", disable_job(sl))
                return self._send(200, {"job": job.id}) if job else self._send(409, {"error": "another change is still running"})
            # /api/extra/<slot>   body: ssid, key, method, isolate, hidden, bands: {"0": bool, "1": bool}
            if method == "PUT" and len(p) == 3 and p[:2] == ["api", "extra"]:
                sl = int(p[2])
                if sl not in (1, 2):
                    return self._send(400, {"error": "bad slot"})
                b = self._body()
                base = clean_changes(b)
                base.pop("status", None)
                if not base.get("key"):
                    base.pop("key", None)        # keep the master's current password
                errs = validate(base)
                if errs:
                    return self._send(400, {"ok": False, "error": "; ".join(errs)})
                job = start_job(f"extra SSID slot {sl}", extra_job(sl, base, b.get("bands") or {}))
                return self._send(200, {"job": job.id}) if job else self._send(409, {"error": "another change is still running"})
            # /api/main   body: {"0": {...}, "1": {...}}  -> written to the master only
            if method == "PUT" and p == ["api", "main"]:
                b = self._body()
                changes, errs = {}, []
                for r in (0, 1):
                    ch = b.get(str(r))
                    if ch:
                        ch = clean_changes(ch)
                        errs += [f"{BANDS[r]}: {e}" for e in validate(ch, MAIN_METHODS)]
                        changes[r] = ch
                if errs or not changes:
                    return self._send(400, {"ok": False, "error": "; ".join(errs) or "nothing to change"})
                job = start_job("main Wi-Fi", main_job(changes))
                return self._send(200, {"job": job.id}) if job else self._send(409, {"error": "another change is still running"})
            return self._send(404, {"error": "not found"})
        except APError as e:
            return self._send(502, {"ok": False, "error": str(e)})
        except (ValueError, json.JSONDecodeError) as e:
            return self._send(400, {"ok": False, "error": str(e)})

    def _config_view(self):
        return {"config": appconfig.public_view(CONFIG), "platform": PLATFORM, "embedded": EMBEDDED,
                "ssh_available": ssh_shell.paramiko is not None, "hosts": HOSTS, "port": PORT,
                "file": CONFIG_FILE, "job_running": job_running()}

    def do_GET(self):
        self._route("GET")

    def do_PUT(self):
        self._route("PUT")

    def do_POST(self):
        self._route("POST")


def start_background():
    """Load the settings and start the background threads (also used by the Android app)."""
    load_settings()
    init_config()
    threading.Thread(target=enforcer, daemon=True, name="enforcer").start()


def main():
    start_background()
    if needs_setup():
        print("No login yet: open the page and create one (the first visitor does it)", file=sys.stderr)
    if AUTO_HOSTS:
        print("finding the APs on the network (multicast UDP 1933)", file=sys.stderr)
    elif not AP_PASSWORD:
        print("WARNING: no AP password set – enter it on the Settings page", file=sys.stderr)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Kaon manager v{VERSION} on :{PORT} for {', '.join(HOSTS) or 'APs found on the network'} "
          f"(ssh={'on' if SSH_ENABLED else 'off'})", file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    main()
