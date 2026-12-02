"""Kaon AP manager – small web app to read and configure the extra SSIDs of several Kaon AR1344E APs.

Environment:
  AP_HOSTS      comma separated, e.g. 192.168.1.11,192.168.1.12,192.168.1.13,192.168.1.14
  AP_USER       web/SSH user on the APs (default: admin)
  AP_PASSWORD   password (same on all APs)
  SSH_USER / SSH_PASSWORD   optional, default to AP_USER / AP_PASSWORD
  SSH_ENABLED   1/0 (default 1)
  SSH_HOSTS     optional: only these APs are contacted over SSH (default: all)
  SSH_SHELL_ESCAPE  command that leaves the CMS CLI (default: echo ; exec /bin/sh -i)
  MASTER_HOST   optional: the mesh master (otherwise chosen in the UI or detected from api/mesh)
  DATA_DIR      where settings.json is kept (default /data)
  UI_USER / UI_PASSWORD     login for this web app (strongly recommended; empty = no login)
  SESSION_HOURS             how long a login lasts (default 12; "remember me" = 30 days)
  COOKIE_SECURE             1 if the app is served over HTTPS (reverse proxy)
  PORT          default 8080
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

HOSTS = [h.strip() for h in os.environ.get("AP_HOSTS", "").split(",") if h.strip()]
AP_USER = os.environ.get("AP_USER", "admin")
AP_PASSWORD = os.environ.get("AP_PASSWORD", "")
SSH_USER = os.environ.get("SSH_USER", AP_USER)
SSH_PASSWORD = os.environ.get("SSH_PASSWORD", AP_PASSWORD)
SSH_ENABLED = os.environ.get("SSH_ENABLED", "1") == "1" and ssh_shell.paramiko is not None
# APs that have SSH enabled (default: all). e.g. SSH_HOSTS=192.168.1.13,192.168.1.14
SSH_HOSTS = [h.strip() for h in os.environ.get("SSH_HOSTS", "").split(",") if h.strip()]
MASTER_HOST = os.environ.get("MASTER_HOST", "").strip()  # optional override of mesh master detection
UI_USER = os.environ.get("UI_USER", "admin")
UI_PASSWORD = os.environ.get("UI_PASSWORD", "")
PORT = int(os.environ.get("PORT", "8080"))
SESSION_HOURS = float(os.environ.get("SESSION_HOURS", "12"))
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0") == "1"
VERSION = "7"
COOKIE = "km_session"
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

APS = {h: KaonAP(h, AP_USER, AP_PASSWORD) for h in HOSTS}
ROLES = {}   # host -> "master" | "slave" | None, from the last summary
DATA_DIR = os.environ.get("DATA_DIR", "/data")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
SETTINGS = {"master": "", "enforce": False, "interval_min": 10}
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
        ("slave" if MASTER_HOST else detect_role(mesh))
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
    return next((h for h in HOSTS if ROLES.get(h) == "master"), None)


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


def write_everywhere(r, sl, changes):
    """Master first, then every other AP in parallel, with exactly the same values."""
    m = master()
    order = ([m] if m else []) + [h for h in HOSTS if h != m]
    results = [set_one(order[0], r, sl, changes)] if order else []
    results += list(POOL.map(lambda h: set_one(h, r, sl, changes), order[1:]))
    return results


def sync_from_master():
    """Copy every extra slot from the master to every AP where it differs."""
    m = master()
    if not m:
        return {"ok": False, "error": "no master known – choose it in the page"}
    try:
        ref = {(r, sl): APS[m].get_guest(r, sl) for r, sl in GUEST_SLOTS}
    except APError as e:
        return {"ok": False, "error": f"master unreadable: {e}"}
    fixed, errors, checked = [], [], 0

    def fix_host(h):
        out = []
        for (r, sl), w in ref.items():
            try:
                cur = APS[h].get_guest(r, sl)
            except APError as e:
                return [("error", h, r, sl, str(e))]
            if not same_wlan(cur, w):
                res = set_one(h, r, sl, wlan_to_changes(w))
                out.append(("fixed" if res.get("ok") else "error", h, r, sl, res.get("error") or ""))
            else:
                out.append(("same", h, r, sl, ""))
        return out
    for lst in POOL.map(fix_host, [h for h in HOSTS if h != m]):
        for kind, h, r, sl, msg in lst:
            checked += 1
            if kind == "fixed":
                fixed.append(f"{h} {iface_name(r, sl)}")
            elif kind == "error":
                errors.append(f"{h} {iface_name(r, sl)}: {msg}")
    return {"ok": not errors, "master": m, "fixed": fixed, "errors": errors, "checked": checked,
            "time": time.strftime("%Y-%m-%d %H:%M:%S")}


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
            try:
                res = sync_from_master()
            except Exception as e:  # never let the thread die
                res = {"ok": False, "error": str(e)}
            ENFORCE_STATE.update(last_run=time.strftime("%Y-%m-%d %H:%M:%S"), last_result=res, next_run=now + interval)
            if res.get("fixed") or res.get("errors") or res.get("error"):
                print(f"auto-sync: {json.dumps(res)}", file=sys.stderr)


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
        if not UI_PASSWORD:
            return "anonymous"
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
        if method == "POST" and p == ["api", "login"]:
            if too_many_fails(ip):
                return self._send(429, {"error": "Too many failed logins – wait 5 minutes."})
            b = self._body()
            u_ok = hmac.compare_digest(str(b.get("user", "")).encode(), UI_USER.encode())
            p_ok = hmac.compare_digest(str(b.get("password", "")).encode(), UI_PASSWORD.encode())
            if not UI_PASSWORD or not (u_ok and p_ok):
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
                return self._send(200, {"user": user, "login": bool(UI_PASSWORD), "version": VERSION})
            if p[:1] != ["api"]:
                return self._send(404, {"error": "not found"})
            if method == "GET" and p == ["api", "config"]:
                return self._send(200, {"hosts": HOSTS, "bands": BANDS, "methods": METHODS,
                                        "main_methods": MAIN_METHODS,
                                        "slots": [{"radio": r, "slot": s, "band": BANDS[r], "iface": iface_name(r, s)}
                                                  for r, s in GUEST_SLOTS],
                                        "ssh": SSH_ENABLED, "ssh_hosts": [h for h in HOSTS if ssh_ok(h)],
                                        "password_set": bool(AP_PASSWORD), "master_host": MASTER_HOST or None, "version": VERSION, "user": user,
                                        "login": bool(UI_PASSWORD)})
            # /api/ap/<host>/...
            if len(p) >= 4 and p[1] == "ap":
                host = p[2]
                if host not in APS:
                    return self._send(404, {"error": "unknown AP"})
                if method == "GET" and p[3] == "summary":
                    return self._send(200, summary(host))
                if method == "GET" and p[3] == "diag":
                    if not ssh_ok(host):
                        return self._send(200, {"ok": False, "output": "SSH not enabled for this AP (SSH_ENABLED / SSH_HOSTS)"})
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
                return self._send(200, sync_from_master())
            # /api/extra/<slot>   body: ssid, key, method, isolate, hidden, bands: {"0": bool, "1": bool}
            if method == "PUT" and len(p) == 3 and p[:2] == ["api", "extra"]:
                sl = int(p[2])
                if sl not in (1, 2):
                    return self._send(400, {"error": "bad slot"})
                b = self._body()
                bands = b.get("bands") or {}
                base = clean_changes(b)
                base.pop("status", None)
                errs = validate(base)
                if errs:
                    return self._send(400, {"ok": False, "error": "; ".join(errs)})
                m = master()
                out = []
                for r in (0, 1):
                    ch = dict(base, status="enable" if bands.get(str(r)) else "disable")
                    if not ch.get("key"):            # keep ONE key everywhere: take the master's current one
                        try:
                            ch["key"] = (APS[m].get_guest(r, sl).get("encryption") or {}).get("key") if m else None
                        except APError:
                            ch["key"] = None
                        if not ch.get("key"):
                            ch.pop("key")
                    out.append({"radio": r, "band": BANDS[r], "iface": iface_name(r, sl), "results": write_everywhere(r, sl, ch)})
                return self._send(200, {"ok": all(x.get("ok") for o in out for x in o["results"]), "master": m, "bands": out})
            # /api/all/guest/<r>/<s>   body: changes (+ optional "hosts": [...])
            if method == "PUT" and len(p) == 5 and p[1] == "all" and p[2] == "guest":
                r, s = int(p[3]), int(p[4])
                if (r, s) not in GUEST_SLOTS:
                    return self._send(400, {"error": "bad slot"})
                b = self._body()
                hosts = [h for h in (b.get("hosts") or HOSTS) if h in APS]
                ch = clean_changes(b)
                errs = validate(ch)
                if errs:
                    return self._send(400, {"ok": False, "error": "; ".join(errs)})
                results = list(POOL.map(lambda h: set_one(h, r, s, ch), hosts))
                return self._send(200, {"results": results})
            return self._send(404, {"error": "not found"})
        except APError as e:
            return self._send(502, {"ok": False, "error": str(e)})
        except (ValueError, json.JSONDecodeError) as e:
            return self._send(400, {"ok": False, "error": str(e)})

    def do_GET(self):
        self._route("GET")

    def do_PUT(self):
        self._route("PUT")

    def do_POST(self):
        self._route("POST")


def main():
    if not HOSTS:
        sys.exit("AP_HOSTS is empty")
    if not AP_PASSWORD:
        print("WARNING: AP_PASSWORD not set", file=sys.stderr)
    if not UI_PASSWORD:
        print("WARNING: UI_PASSWORD not set – no login, the web UI is open to anyone on the network", file=sys.stderr)
    load_settings()
    threading.Thread(target=enforcer, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Kaon manager v{VERSION} on :{PORT} for {', '.join(HOSTS)} (ssh={'on' if SSH_ENABLED else 'off'})", file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    main()
