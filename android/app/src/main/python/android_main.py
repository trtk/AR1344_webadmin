"""Entry point used by the Android app (Chaquopy).

Runs the unchanged web app from ../../../../app/server.py inside the app process:
  * the settings are made on the page's Settings tab and kept in the app's private storage (config.json);
    the settings of app versions up to 13 (native settings screen) are imported once,
  * the HTTP server listens on 127.0.0.1 only, so nothing on the network can reach it,
  * there is no password login: the app's WebView gets a session from new_session(), so other apps
    on the phone can't use the local server.
"""
import json
import os
import sys
import threading
from http.server import ThreadingHTTPServer

# the settings of the former native settings screen, imported once (see appconfig.from_env)
LEGACY_KEYS = ("AP_HOSTS", "AP_USER", "AP_PASSWORD", "SSH_ENABLED", "SSH_HOSTS", "SSH_USER", "SSH_PASSWORD",
               "SSH_SHELL_ESCAPE", "MASTER_HOST", "GROUPING_WAIT", "SYNC_WAIT", "POLL_SECONDS")

_lock = threading.Lock()
_state = {}


def _bind(preferred):
    """Listen on 127.0.0.1:preferred (keeps the WebView origin, and so its localStorage, stable);
    fall back to any free port."""
    import server
    for port in ((preferred, 0) if preferred else (0,)):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), server.Handler)
            srv.daemon_threads = True
            return srv
        except OSError:
            continue
    raise OSError("could not open a local port")


def start(legacy_json, data_dir, preferred_port=0):
    """Start the server once per process; returns the port."""
    with _lock:
        if "port" in _state:
            return _state["port"]
        os.environ["DATA_DIR"] = data_dir
        import server
        server.PLATFORM = "android"
        server.EMBEDDED = True
        legacy = json.loads(legacy_json or "{}")
        for k in LEGACY_KEYS:          # only read if there is no config.json yet
            v = legacy.get(k)
            if v not in (None, ""):
                os.environ[k] = str(v)
        try:
            server.start_background()     # settings, auto-sync and AP discovery
        finally:
            for k in LEGACY_KEYS:
                os.environ.pop(k, None)
        srv = _bind(int(preferred_port or 0))
        threading.Thread(target=srv.serve_forever, daemon=True, name="http").start()
        port = srv.server_address[1]
        _state.update(port=port, server=server, httpd=srv)
        print(f"Kaon manager v{server.VERSION} on 127.0.0.1:{port} for {', '.join(server.HOSTS) or 'APs found on the network'} "
              f"(ssh={'on' if server.SSH_ENABLED else 'off'})", file=sys.stderr)
        return port


def _install_multicast_lock():
    """Android drops multicast unless the app holds a Wi-Fi multicast lock during a scan."""
    try:
        from java import jclass
    except ImportError:          # not running on Android (tests)
        return
    import discovery
    lock = jclass("io.github.trtk.kaonmanager.MulticastLock")
    discovery.HOOKS.update(before=lock.acquire, after=lock.release)


_install_multicast_lock()


def new_session():
    """A fresh login session token for the WebView's cookie."""
    server = _state["server"]
    return server.new_session(server.UI_USER, True)[0]
