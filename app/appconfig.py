"""The app's configuration: kept in DATA_DIR/config.json and edited on the Settings page.

It replaces the former .env variables. On the first start without config.json, any of those
variables that are still set (an old .env, or the Android app's former settings screen) are
imported once; after that, the environment is not read for these settings any more.
"""
import hashlib
import hmac
import json
import os
import re
import secrets

DEFAULT_ESCAPE = "echo ; exec /bin/sh -i"

DEFAULTS = {
    "auto_hosts": True,          # find the APs on the network (multicast announcements)
    "hosts": [],                 # fixed AP addresses, used when auto_hosts is off
    "discovery_minutes": 10,     # auto_hosts: search again every N minutes (0 = only at start)
    "ap_user": "admin",
    "ap_password": "",           # the APs need it in clear text, so it is stored as is
    "master_host": "",           # force the mesh master instead of detecting it
    "ssh_enabled": True,
    "ssh_hosts": [],             # only these APs over SSH (empty = all)
    "ssh_user": "",              # empty = the AP login
    "ssh_password": "",          # empty = the AP password
    "ssh_escape": DEFAULT_ESCAPE,
    "ui_user": "admin",
    "ui_password_hash": "",      # empty = not set up yet: the first visitor creates the login
    "session_hours": 12,
    "cookie_secure": False,
    "grouping_wait": 300,
    "sync_wait": 300,
    "poll_seconds": 15,
}
SECRETS = ("ap_password", "ssh_password", "ui_password_hash")

# number fields: (minimum, maximum, type)
NUMBERS = {"discovery_minutes": (0, 1440, int), "session_hours": (1, 720, int), "grouping_wait": (10, 3600, int),
           "sync_wait": (10, 3600, int), "poll_seconds": (0.5, 300, float)}

HOST_RX = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?::\d{1,5})?$")

# former environment variable -> (key, conversion)
ENV_IMPORT = {
    "AP_HOSTS": ("hosts", None), "DISCOVERY_MINUTES": ("discovery_minutes", float),
    "AP_USER": ("ap_user", str), "AP_PASSWORD": ("ap_password", str), "MASTER_HOST": ("master_host", str),
    "SSH_ENABLED": ("ssh_enabled", lambda v: v == "1"), "SSH_HOSTS": ("ssh_hosts", None),
    "SSH_USER": ("ssh_user", str), "SSH_PASSWORD": ("ssh_password", str), "SSH_SHELL_ESCAPE": ("ssh_escape", str),
    "UI_USER": ("ui_user", str), "UI_PASSWORD": ("ui_password_hash", None),
    "SESSION_HOURS": ("session_hours", float), "COOKIE_SECURE": ("cookie_secure", lambda v: v == "1"),
    "GROUPING_WAIT": ("grouping_wait", float), "SYNC_WAIT": ("sync_wait", float), "POLL_SECONDS": ("poll_seconds", float),
}


def split_hosts(v):
    if isinstance(v, (list, tuple)):
        items = v
    else:
        items = re.split(r"[\s,;]+", str(v or ""))
    return [str(h).strip() for h in items if str(h).strip()]


def valid_host(h):
    if not HOST_RX.match(h):
        return False
    port = h.rpartition(":")[2] if ":" in h else None
    return port is None or 1 <= int(port) <= 65535


# ------------------------------------------------------------------ app login password
def hash_password(pw, iterations=200_000):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def check_password(pw, stored):
    try:
        algo, it, salt, want = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", str(pw).encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(dk.hex(), want)
    except (ValueError, AttributeError):
        return False


# ------------------------------------------------------------------ load / save / import
def normalize(cfg):
    """Fill in defaults and coerce types of a stored or imported configuration."""
    out = dict(DEFAULTS)
    for k, v in (cfg or {}).items():
        if k not in DEFAULTS or v is None:
            continue
        d = DEFAULTS[k]
        try:
            if isinstance(d, bool):
                out[k] = bool(v)
            elif k in NUMBERS:
                lo, hi, typ = NUMBERS[k]
                out[k] = typ(max(lo, min(hi, float(v))))
            elif isinstance(d, list):
                out[k] = split_hosts(v)
            else:
                out[k] = str(v)
        except (TypeError, ValueError):
            pass
    if not out["ssh_escape"].strip():
        out["ssh_escape"] = DEFAULT_ESCAPE
    return out


def from_env(env):
    """The former environment variables -> configuration, or None if none of them is set."""
    found = {k: str(env[k]) for k in ENV_IMPORT if env.get(k) not in (None, "")}
    if not found:
        return None
    cfg = {}
    for var, val in found.items():
        key, conv = ENV_IMPORT[var]
        if var == "AP_HOSTS":
            auto = val.strip().lower() == "auto"
            cfg["auto_hosts"] = auto
            cfg["hosts"] = [] if auto else split_hosts(val)
        elif var == "UI_PASSWORD":
            cfg["ui_password_hash"] = hash_password(val)
        elif conv is None:
            cfg[key] = split_hosts(val)
        else:
            try:
                cfg[key] = conv(val)
            except ValueError:
                pass
    # the former defaults: SSH login = AP login
    if cfg.get("ssh_user") == cfg.get("ap_user", DEFAULTS["ap_user"]):
        cfg.pop("ssh_user", None)
    if cfg.get("ssh_password") == cfg.get("ap_password"):
        cfg.pop("ssh_password", None)
    return normalize(cfg)


def load(path, env=None):
    """Returns (config, note). Without a config file, the former environment variables are imported once."""
    try:
        with open(path, encoding="utf-8") as f:
            return normalize(json.load(f)), None
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        return normalize({}), f"could not read {path}: {e} – starting with the default settings"
    imported = from_env(os.environ if env is None else env)
    if imported is None:
        return normalize({}), None
    err = save(path, imported)
    note = "imported the settings from the environment (.env) into " + path + \
           "; from now on they are changed on the Settings page and the variables are ignored"
    return imported, note + (f" (but saving failed: {err})" if err else "")


def save(path, cfg):
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)     # holds the AP password
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=1)
        os.replace(tmp, path)
        return None
    except OSError as e:
        return f"could not save the settings to {path}: {e}"


# ------------------------------------------------------------------ the Settings page
def public_view(cfg):
    """The configuration without its secrets (the page only learns whether they are set)."""
    v = {k: val for k, val in cfg.items() if k not in SECRETS}
    v.update(ap_password_set=bool(cfg["ap_password"]), ssh_password_set=bool(cfg["ssh_password"]),
             login_set=bool(cfg["ui_password_hash"]))
    return v


def update(cfg, body, embedded=False):
    """Apply the Settings page's changes to a copy of cfg. Returns (new_config, errors: {field: message}).

    Password fields: an empty or missing value keeps the stored one. ssh_password_clear / ap_password_clear
    remove a stored password. The app login (ui_user / ui_password) needs ui_password_current.
    """
    new, errs = dict(cfg), {}
    b = body or {}
    for k in ("auto_hosts", "ssh_enabled", "cookie_secure"):
        if k in b:
            new[k] = bool(b[k])
    for k in ("hosts", "ssh_hosts"):
        if k in b:
            new[k] = split_hosts(b[k])
    for k in ("ap_user", "master_host", "ssh_user", "ssh_escape"):
        if k in b:
            new[k] = str(b[k] or "").strip()
    for k in ("ap_password", "ssh_password"):
        if b.get(k):
            new[k] = str(b[k])           # passwords are not trimmed
        elif b.get(k + "_clear"):
            new[k] = ""
    for k, (lo, hi, typ) in NUMBERS.items():
        if k in b:
            try:
                n = typ(b[k])
                if not lo <= n <= hi:
                    raise ValueError
                new[k] = n
            except (TypeError, ValueError):
                errs[k] = f"a number from {lo:g} to {hi:g}"

    if not new["ap_user"]:
        new["ap_user"] = DEFAULTS["ap_user"]
    if not new["ssh_escape"]:
        new["ssh_escape"] = DEFAULT_ESCAPE
    hosts = new["hosts"]
    bad = next((h for h in hosts if not valid_host(h)), None)
    if bad:
        errs["hosts"] = f"not an address: {bad}"
    elif len(set(hosts)) != len(hosts):
        errs["hosts"] = "listed twice: " + next(h for h in hosts if hosts.count(h) > 1)
    elif not new["auto_hosts"] and not hosts:
        errs["hosts"] = "enter at least one AP address, or turn on automatic discovery"
    m = new["master_host"]
    if m and not valid_host(m):
        errs["master_host"] = f"not an address: {m}"
    elif m and not new["auto_hosts"] and m not in hosts:
        errs["master_host"] = "must be one of the AP addresses"
    bad = next((h for h in new["ssh_hosts"] if not valid_host(h)), None)
    if bad:
        errs["ssh_hosts"] = f"not an address: {bad}"
    elif not new["auto_hosts"] and new["ssh_enabled"]:
        unknown = [h for h in new["ssh_hosts"] if h not in hosts]
        if unknown:
            errs["ssh_hosts"] = f"not one of the AP addresses: {unknown[0]}"

    if not embedded and ("ui_user" in b or b.get("ui_password")):
        user = str(b.get("ui_user", new["ui_user"]) or "").strip()
        changed = user != cfg["ui_user"] or bool(b.get("ui_password"))
        if changed:
            if new["ui_password_hash"] and not check_password(b.get("ui_password_current", ""), new["ui_password_hash"]):
                errs["ui_password_current"] = "wrong current password"
            if not user:
                errs["ui_user"] = "enter a user name"
            pw = b.get("ui_password")
            if pw:
                if len(pw) < 8:
                    errs["ui_password"] = "at least 8 characters"
                elif "ui_password_current" not in errs:
                    new["ui_password_hash"] = hash_password(pw)
            new["ui_user"] = user
    return new, errs


def check_new_login(user, pw):
    errs = {}
    if not str(user or "").strip():
        errs["ui_user"] = "enter a user name"
    if len(str(pw or "")) < 8:
        errs["ui_password"] = "at least 8 characters"
    return errs
