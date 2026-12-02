"""Client for the Kaon AR1344E web API (the API behind the web UI / Kaon app).

Login:  GET  /api/auth/token            -> {"auth": {"challenge": "..."}}
        POST /api/auth/token            {"auth": {"username": b64(user), "authHash": md5(user_pass_challenge)}}
                                        -> {"token": {"id": "..."}} + cookies (id=, XSRF-TOKEN)
Then every request carries  X-Auth-Token: <id>  (+ cookies, + X-XSRF-TOKEN if present).
An expired / missing session answers with a meta-refresh to /login.html (or 401).
"""
import base64
import hashlib
import http.cookiejar
import json
import threading
import urllib.error
import urllib.request

TIMEOUT = 8

# radio 0 = 5 GHz, radio 1 = 2.4 GHz ; slot 1 = wlX.2, slot 2 = wlX.3
GUEST_SLOTS = [(0, 1), (0, 2), (1, 1), (1, 2)]
BANDS = {0: "5 GHz", 1: "2.4 GHz"}
METHODS = ["WPA2", "WPA2 Mixed", "WPA3", "WPA3 Mixed"]
MAIN_METHODS = ["WPA2 Mixed", "WPA3 Mixed"]   # what the stock Telekom page offers for the main SSID
BAND_KEYS = {0: "5g", 1: "2g"}


def _flag(v):
    """Stock UI: checkEqualTrue (true) / checkEqualTrueNum ("1")."""
    return v is True or str(v).strip().lower() in ("1", "true", "enable", "on")


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def iface_name(radio, slot):
    return f"wl{radio}.{slot + 1}"


class APError(Exception):
    pass


GROUPING_RX = ("mesh grouping", "wps leds")


def ap_refusal(status, resp):
    """The stock API answers HTTP 201 + {"text": "..."} when it refuses a change (the stock UI alerts the text).
    Returns (refused: bool, busy_grouping: bool, text)."""
    text = resp.get("text") if isinstance(resp, dict) else None
    if status == 201 or text:
        t = str(text or resp)
        return True, any(k in t.lower() for k in GROUPING_RX), t.replace("\r", " ").strip()
    return False, False, ""


class KaonAP:
    def __init__(self, host, user, password):
        self.host = host
        self.base = f"http://{host}"
        self.user = user
        self.password = password
        self.token = None
        self.lock = threading.Lock()  # the AP's micro_httpd is single-threaded: one request at a time
        self._new_session()

    def _new_session(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.token = None

    # ---------------------------------------------------------------- low level
    def _raw(self, method, path, body=None, auth=True):
        url = f"{self.base}/{path.lstrip('/')}"
        data = None
        headers = {"Accept": "application/json"}
        if body == "":                      # e.g. reboot: POST with an empty JSON body, like the stock UI
            data = b""
            headers["Content-Type"] = "application/json"
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if auth and self.token:
            headers["X-Auth-Token"] = self.token
            xsrf = next((c.value for c in self.jar if c.name == "XSRF-TOKEN"), None)
            if xsrf:
                headers["X-XSRF-TOKEN"] = xsrf
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=TIMEOUT) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except Exception as e:  # timeout, refused, ...
            raise APError(f"{self.host}: {e}") from e

    @staticmethod
    def _is_login_redirect(status, text):
        return status == 401 or ("login.html" in text[:300] and "refresh" in text[:300].lower())

    def login(self):
        self._new_session()
        st, txt = self._raw("GET", "api/auth/token", auth=False)
        try:
            challenge = json.loads(txt)["auth"]["challenge"]
        except Exception:
            raise APError(f"{self.host}: no login challenge (HTTP {st})")
        h = hashlib.md5(f"{self.user}_{self.password}_{challenge}".encode()).hexdigest()
        body = {"auth": {"username": base64.b64encode(self.user.encode()).decode(), "authHash": h}}
        st, txt = self._raw("POST", "api/auth/token", body, auth=False)
        try:
            self.token = json.loads(txt)["token"]["id"]
        except Exception:
            raise APError(f"{self.host}: login failed (HTTP {st}) – wrong password?")
        # The AP sets "id=..; HttpOnly" without Path, so it would default to /api/auth only.
        # Re-scope every session cookie to "/" so it is sent with all API calls.
        for c in list(self.jar):
            if c.path != "/":
                self.jar.clear(c.domain, c.path, c.name)
                c.path, c.path_specified = "/", True
                self.jar.set_cookie(c)

    def request(self, method, path, body=None):
        """Returns (status, parsed_json_or_text). Logs in / re-logs in as needed."""
        with self.lock:
            if not self.token:
                self.login()
            st, txt = self._raw(method, path, body)
            if self._is_login_redirect(st, txt):
                self.login()
                st, txt = self._raw(method, path, body)
                if self._is_login_redirect(st, txt):
                    return st, {"_error": "endpoint needs a web session the AP did not grant (redirect to login)"}
        try:
            return st, json.loads(txt)
        except Exception:
            return st, txt

    # ---------------------------------------------------------------- guest SSIDs
    def get_guest(self, radio, slot):
        st, data = self.request("GET", f"api/wlans/{radio}/guests/{slot}")
        if st != 200 or not isinstance(data, dict) or "wlan" not in data:
            raise APError(f"{self.host}: read {iface_name(radio, slot)} failed (HTTP {st}): {str(data)[:200]}")
        return data["wlan"]

    def set_guest(self, radio, slot, changes):
        """Read current object, apply changes, write it back. Tries PUT, then POST."""
        cur = self.get_guest(radio, slot)
        new = dict(cur)
        for k in ("status", "ssid", "hidden", "isolate", "max_clients"):
            if k in changes and changes[k] is not None:
                new[k] = changes[k]
        enc = dict(cur.get("encryption") or {})
        if changes.get("method"):
            enc["method"] = changes["method"]
        if changes.get("key"):
            enc["key"] = changes["key"]
        new["encryption"] = enc
        new["id"], new["ssid_id"] = radio, slot
        body = {"wlan": new}
        attempts = []
        refused, busy, text = False, False, ""
        for method in ("PUT", "POST"):
            st, resp = self.request(method, f"api/wlans/{radio}/guests/{slot}", body)
            attempts.append({"method": method, "status": st, "response": resp if isinstance(resp, dict) else str(resp)[:300]})
            refused, busy, text = ap_refusal(st, resp)
            if refused:
                return {"ok": False, "busy": busy, "error": text, "attempts": attempts}
            if 200 <= st < 300 or st not in (404, 405):
                break
        after = None
        try:
            after = self.get_guest(radio, slot)
        except APError as e:
            after = {"_error": str(e)}
        ok = isinstance(after, dict) and all(
            after.get(k) == new.get(k) for k in ("status", "ssid")
        ) and (after.get("encryption") or {}).get("method") == enc.get("method")
        return {"ok": ok, "busy": False, "attempts": attempts, "after": after}

    # ---------------------------------------------------------------- main SSID (wl0.1 / wl1.1)
    def get_wireless(self):
        st, data = self.request("GET", "api/wireless")
        if st != 200 or not isinstance(data, dict):
            raise APError(f"{self.host}: read api/wireless failed (HTTP {st}): {str(data)[:200]}")
        root = data.get("out-body", data.get("in-body", data))
        if not isinstance(root, dict) or "5g" not in root or "2g" not in root:
            raise APError(f"{self.host}: unexpected api/wireless format: {str(data)[:300]}")
        return root

    @staticmethod
    def main_view(root):
        """-> {0: {...}, 1: {...}} in the same shape as the guest slots, for the UI."""
        out = {}
        for r, k in BAND_KEYS.items():
            w = (root[k].get("wlans") or [{}])[0]
            out[r] = {"status": "enable" if _flag(w.get("status")) else "disable", "ssid": w.get("ssid"),
                      "encryption": {"method": w.get("enc-method"), "key": w.get("enc-key"),
                                     "algorithm": w.get("enc-algorithm")},
                      "hidden": "enable" if _flag(w.get("hidden")) else "disable",
                      "isolate": "enable" if _flag(w.get("isolate")) else "disable",
                      "bssid": w.get("bssid"), "channel": root[k].get("radio", {}).get("channel")}
        return out

    @staticmethod
    def _radio_form(r, radio):
        """Exactly the fields the stock page's radio form sends, values passed through unchanged."""
        f = {"id": r, "bandwidth": _int(radio.get("bandwidth")), "channel": _int(radio.get("channel"))}
        if r == 0:
            f["dfs-status"] = str(radio.get("dfs_status", radio.get("dfs-status", "")) or "")
        f["wps"] = _flag(radio.get("wps"))
        f["sideband"] = _int(radio.get("sideband")) if r == 0 else str(radio.get("sideband", ""))
        if r == 0:
            f["dfs"] = _flag(radio.get("dfs"))
        f["wmm"] = _flag(radio.get("wmm"))
        f["airtime-frame"] = _flag(radio.get("airtime-frame"))
        return f

    def set_main(self, changes):
        """changes: {0: {...}, 1: {...}} (either band optional) with keys status/ssid/key/method/hidden/isolate."""
        root = self.get_wireless()
        body = {"band-steering": _flag(root.get("band-steering"))}
        for r, k in BAND_KEYS.items():
            w = dict((root[k].get("wlans") or [{}])[0])
            ch = changes.get(r) or {}
            pr = {"id": r, "ssid_id": 0,
                  "status": _flag(w.get("status")) if ch.get("status") is None else ch["status"] == "enable",
                  "ssid": ch.get("ssid") or w.get("ssid", ""),
                  "enc-key": ch.get("key") or w.get("enc-key", ""),
                  "enc-method": ch.get("method") or w.get("enc-method", ""),
                  "enc-algorithm": w.get("enc-algorithm", "aes") or "aes",
                  "hidden": _flag(w.get("hidden")) if ch.get("hidden") is None else ch["hidden"] == "enable",
                  "isolate": _flag(w.get("isolate")) if ch.get("isolate") is None else ch["isolate"] == "enable",
                  "wmf": _flag(w.get("wmf", root[k].get("radio", {}).get("wmf")))}
            body[k] = {"radio": self._radio_form(r, root[k].get("radio") or {}), "wlans": [pr]}
        st, resp = self.request("PUT", "api/wireless", {"in-body": body})
        refused, busy, text = ap_refusal(st, resp)
        return {"status": st, "refused": refused, "busy": busy, "error": text or None,
                "response": resp if isinstance(resp, dict) else str(resp)[:300],
                "sent": {k: {kk: ("***" if kk == "enc-key" else vv) for kk, vv in body[k]["wlans"][0].items()}
                         for k in ("5g", "2g")}}

    # ---------------------------------------------------------------- restart
    def reboot(self):
        st, resp = self.request("POST", "api/operation/reboot", "")
        return {"ok": 200 <= st < 300, "status": st, "response": resp if isinstance(resp, dict) else str(resp)[:200]}
