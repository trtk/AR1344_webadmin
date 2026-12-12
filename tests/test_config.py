"""Tests for the Settings page configuration (app/appconfig.py), the first-start setup and the mesh topology.
Run:  python -m unittest discover -s tests -v      (no real AP is contacted; works on Windows too)
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
TESTS = os.path.join(ROOT, "tests")
sys.path.insert(0, APP)

import appconfig  # noqa: E402
import server  # noqa: E402

OLD_ENV = {"AP_HOSTS": "192.168.1.11, 192.168.1.12", "AP_USER": "admin", "AP_PASSWORD": "ap-secret",
           "SSH_USER": "admin", "SSH_PASSWORD": "ap-secret", "SSH_HOSTS": "192.168.1.12", "UI_USER": "boss",
           "UI_PASSWORD": "ui-secret", "POLL_SECONDS": "5", "COOKIE_SECURE": "1", "PORT": "9000"}


class TestAppConfig(unittest.TestCase):
    def test_password_hash(self):
        h = appconfig.hash_password("correct horse")
        self.assertTrue(h.startswith("pbkdf2_sha256$"))
        self.assertNotIn("correct", h)
        self.assertTrue(appconfig.check_password("correct horse", h))
        self.assertFalse(appconfig.check_password("wrong", h))
        self.assertFalse(appconfig.check_password("x", ""))
        self.assertFalse(appconfig.check_password("x", "garbage"))

    def test_import_from_old_env(self):
        c = appconfig.from_env(OLD_ENV)
        self.assertFalse(c["auto_hosts"])
        self.assertEqual(c["hosts"], ["192.168.1.11", "192.168.1.12"])
        self.assertEqual((c["ap_password"], c["ssh_hosts"], c["poll_seconds"], c["cookie_secure"]),
                         ("ap-secret", ["192.168.1.12"], 5.0, True))
        self.assertEqual((c["ssh_user"], c["ssh_password"]), ("", ""))     # same as the AP login: not copied
        self.assertTrue(appconfig.check_password("ui-secret", c["ui_password_hash"]))
        self.assertEqual(c["ui_user"], "boss")
        self.assertIsNone(appconfig.from_env({"PORT": "8080", "PATH": "/bin"}))
        self.assertTrue(appconfig.from_env({"AP_HOSTS": "auto", "AP_PASSWORD": "x"})["auto_hosts"])

    def test_load_imports_once(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "config.json")
        c, note = appconfig.load(path, OLD_ENV)
        self.assertIn("imported", note)
        self.assertEqual(c["hosts"], ["192.168.1.11", "192.168.1.12"])
        c2, note2 = appconfig.load(path, {"AP_HOSTS": "10.0.0.1"})        # the environment is ignored now
        self.assertIsNone(note2)
        self.assertEqual(c2["hosts"], c["hosts"])
        c3, _ = appconfig.load(os.path.join(d, "none.json"), {})
        self.assertEqual(c3, appconfig.normalize({}))
        self.assertTrue(c3["auto_hosts"])
        self.assertEqual(c3["ui_password_hash"], "")

    def test_public_view_hides_secrets(self):
        v = appconfig.public_view(appconfig.from_env(OLD_ENV))
        self.assertNotIn("ap_password", v)
        self.assertNotIn("ui_password_hash", v)
        self.assertTrue(v["ap_password_set"] and v["login_set"])
        self.assertNotIn("ap-secret", json.dumps(v))

    def test_update_validation(self):
        base = appconfig.from_env(OLD_ENV)
        _, e = appconfig.update(base, {"auto_hosts": False, "hosts": ["192.168.1.11", "bad_host!"]})
        self.assertIn("hosts", e)
        _, e = appconfig.update(base, {"hosts": ["192.168.1.11", "192.168.1.11"]})
        self.assertIn("twice", e["hosts"])
        _, e = appconfig.update(base, {"auto_hosts": False, "hosts": []})
        self.assertIn("hosts", e)
        _, e = appconfig.update(base, {"master_host": "192.168.1.99"})
        self.assertIn("master_host", e)
        _, e = appconfig.update(base, {"ssh_hosts": ["192.168.1.99"]})
        self.assertIn("ssh_hosts", e)
        _, e = appconfig.update(base, {"poll_seconds": 0, "grouping_wait": "x"})
        self.assertEqual(set(e), {"poll_seconds", "grouping_wait"})
        n, e = appconfig.update(base, {"auto_hosts": True, "hosts": [], "master_host": "192.168.1.99"})
        self.assertEqual(e, {})                         # automatic discovery: any valid master address
        self.assertTrue(n["auto_hosts"])

    def test_update_passwords(self):
        base = appconfig.from_env(OLD_ENV)
        n, e = appconfig.update(base, {"ap_password": "", "ssh_password": "own"})
        self.assertEqual((e, n["ap_password"], n["ssh_password"]), ({}, "ap-secret", "own"))
        n, _ = appconfig.update(n, {"ssh_password_clear": True})
        self.assertEqual(n["ssh_password"], "")
        # the app login needs the current password
        _, e = appconfig.update(base, {"ui_password": "newpass123"})
        self.assertIn("ui_password_current", e)
        _, e = appconfig.update(base, {"ui_password": "short", "ui_password_current": "ui-secret"})
        self.assertIn("ui_password", e)
        n, e = appconfig.update(base, {"ui_user": "boss", "ui_password": "newpass123", "ui_password_current": "ui-secret"})
        self.assertEqual(e, {})
        self.assertTrue(appconfig.check_password("newpass123", n["ui_password_hash"]))
        n, e = appconfig.update(base, {"ui_user": "boss"})          # unchanged user: no password needed
        self.assertEqual((e, n["ui_password_hash"]), ({}, base["ui_password_hash"]))
        n, e = appconfig.update(base, {"ui_password": "x"}, embedded=True)   # Android: no app login
        self.assertEqual((e, n["ui_password_hash"]), ({}, base["ui_password_hash"]))


class TestApplyConfig(unittest.TestCase):
    def setUp(self):
        self.saved = (dict(server.CONFIG), list(server.HOSTS), dict(server.APS), dict(server.DISCOVERED),
                      server.start_discovery)
        server.start_discovery = lambda: None

    def tearDown(self):
        cfg, hosts, aps, disc, sd = self.saved
        server.apply_config(cfg)            # before restoring start_discovery: no real scan in the tests
        server.start_discovery = sd
        server.HOSTS[:] = hosts
        server.APS.clear()
        server.APS.update(aps)
        server.DISCOVERED.clear()
        server.DISCOVERED.update(disc)

    def test_fixed_auto_and_relogin(self):
        c = appconfig.from_env(OLD_ENV)
        server.apply_config(c)
        self.assertEqual(server.HOSTS, ["192.168.1.11", "192.168.1.12"])
        self.assertEqual((server.AP_PASSWORD, server.SSH_PASSWORD, server.POLL, server.COOKIE_SECURE), ("ap-secret", "ap-secret", 5.0, True))
        ap = server.APS["192.168.1.11"]
        server.apply_config(dict(c, hosts=["192.168.1.11", "192.168.1.13"]))
        self.assertEqual(server.HOSTS, ["192.168.1.11", "192.168.1.13"])
        self.assertIs(server.APS["192.168.1.11"], ap)                         # same login: kept
        self.assertNotIn("192.168.1.12", server.APS)
        server.apply_config(dict(c, hosts=["192.168.1.11"], ap_password="other"))
        self.assertIsNot(server.APS["192.168.1.11"], ap)                      # new password: new session
        server.DISCOVERED["aps"] = [{"ip": "10.0.0.2"}, {"ip": "10.0.0.1"}]
        server.apply_config(dict(c, auto_hosts=True))
        self.assertEqual(server.HOSTS, ["10.0.0.1", "10.0.0.2"])              # switched to automatic: what was found
        self.assertEqual(server.add_hosts(["10.0.0.3"]), ["10.0.0.3"])
        server.apply_config(dict(c, auto_hosts=False, hosts=["192.168.1.11"]))
        self.assertEqual(server.add_hosts(["10.0.0.4"]), [])                  # fixed list: discovery adds nothing


FIRMWARE_TOPOLOGY = {"out-body": [
    {"index": "1", "parent": "0", "ip": "192.168.1.18", "bssid2": "74:3a:ef:00:00:01", "bssid5": "74:3a:ef:00:00:02",
     "uptype": "master", "name": "Living room", "rssi": " "},
    {"index": "2", "parent": "1", "ip": "192.168.1.17", "bssid2": "74:3a:ef:bb:fd:10", "bssid5": "74:3a:ef:bb:fd:11",
     "uptype": "WWan802.11", "name": "Bedroom", "rssi": "-67"},
    {"index": "3", "parent": "2", "ip": "192.168.1.19", "bssid2": "", "bssid5": "", "uptype": "Ethernet", "name": "Office", "rssi": " "},
]}


class TestTopology(unittest.TestCase):
    def test_parse_firmware_json(self):
        n = server.parse_topology(FIRMWARE_TOPOLOGY)
        self.assertEqual([(x["ip"], x["parent"], x["link"], x["rssi"]) for x in n],
                         [("192.168.1.18", "0", "root", None), ("192.168.1.17", "1", "wireless", -67),
                          ("192.168.1.19", "2", "wired", None)])

    def test_parse_csv(self):
        csv = "index,parent,ip,bssid2,bssid5,uptype,name,rssi\n1,0,192.168.1.18,a,b,master,Living room, \n2,1,192.168.1.17,c,d,WWan802.11,Bedroom,-80\n"
        n = server.parse_topology(csv)
        self.assertEqual([(x["ip"], x["link"], x["rssi"]) for x in n], [("192.168.1.18", "root", None), ("192.168.1.17", "wireless", -80)])
        self.assertEqual(server.parse_topology({"error": "x"}), [])
        self.assertEqual(server.parse_topology("<html>login</html>"), [])

    def _run(self, tables, hosts, master):
        """topology() with fake APs: tables = {host: api/mesh/topology answer}."""
        class FakeAP:
            def __init__(self, host):
                self.host = host

            def request(self, method, path):
                if path == "api/mesh/topology" and self.host in tables:
                    return 200, tables[self.host]
                return 404, "not found"
        saved = (dict(server.APS), list(server.HOSTS), dict(server.ROLES), dict(server.SETTINGS), dict(server.DISCOVERED),
                 server.clients, server.MASTER_HOST)
        try:
            server.APS.clear()
            server.APS.update({h: FakeAP(h) for h in hosts})
            server.HOSTS[:] = hosts
            server.ROLES.clear()
            server.DISCOVERED.update(aps=[], roles={})
            server.MASTER_HOST = master
            server.clients = lambda h: {"host": h, "ok": True, "source": "api",
                                        "clients": [{"mac": "aa:bb:cc:00:00:" + h[-2:], "role": "client", "rssi": -50},
                                                    {"mac": "02:3a:ef:00:00:49", "role": "client"}]}
            return server.topology(with_clients=True)
        finally:
            aps, hosts_, roles, settings, disc, server.clients, server.MASTER_HOST = saved
            server.APS.clear(); server.APS.update(aps)
            server.HOSTS[:] = hosts_
            server.ROLES.clear(); server.ROLES.update(roles)
            server.SETTINGS.clear(); server.SETTINGS.update(settings)
            server.DISCOVERED.clear(); server.DISCOVERED.update(disc)

    def test_master_table_without_slaves(self):
        """The reported case: the master's table lists only itself – the other APs must still be drawn."""
        hosts = ["192.168.1.17", "192.168.1.18", "192.168.1.19", "192.168.1.20"]
        only_master = {"out-body": [FIRMWARE_TOPOLOGY["out-body"][0]]}
        t = self._run({"192.168.1.18": only_master}, hosts, "192.168.1.18")
        by = {n["id"]: n for n in t["nodes"]}
        self.assertEqual(set(by), set(hosts))
        self.assertEqual(by["192.168.1.18"]["parent"], "")
        for h in ("192.168.1.17", "192.168.1.19", "192.168.1.20"):
            self.assertEqual((by[h]["parent"], by[h]["link"]), ("192.168.1.18", "unknown"), h)
            self.assertEqual([c["mac"] for c in by[h]["clients"]], ["aa:bb:cc:00:00:" + h[-2:]])
        self.assertEqual(sorted(t["unlisted"]), ["192.168.1.17", "192.168.1.19", "192.168.1.20"])

    def test_every_ap_answers_with_itself_as_master(self):
        """Real firmware behaviour: each AP's table starts with itself as uptype "master"; only the mesh master
        lists the others (join-list m/p/c/n). Here the app's saved master (.18) is a slave by now."""
        def me(ip, name, join):
            return {"index": "0", "parent": " ", "ip": ip, "bssid2": "", "bssid5": "", "uptype": "master",
                    "name": name, "rssi": " ", "sn": "SN-" + ip[-2:], "join-list": join}

        def child(i, ip, name, join):
            return {"index": str(i), "parent": "0", "ip": ip, "bssid2": "", "bssid5": "", "uptype": "Ethernet",
                    "name": name, "rssi": " ", "sn": "SN-" + ip[-2:], "join-list": join}
        hosts = ["192.168.1.17", "192.168.1.18", "192.168.1.19", "192.168.1.20"]
        tables = {
            "192.168.1.18": {"out-body": [me("192.168.1.18", "Room C", ["m"])]},
            "192.168.1.17": {"out-body": [me("192.168.1.17", "Room A", ["m"])]},
            "192.168.1.19": {"out-body": [me("192.168.1.19", "Hall", ["m", "c", "c", "c"]),
                                          child(1, "192.168.1.17", "Room A", ["p", "m", "n", "n"]),
                                          child(2, "192.168.1.20", "Room B", ["p", "n", "m", "n"]),
                                          child(3, "192.168.1.18", "Room C", ["p", "n", "n", "m"])]},
            "192.168.1.20": {"out-body": [me("192.168.1.20", "Room B", ["m"])]},
        }
        t = self._run(tables, hosts, "192.168.1.18")
        by = {n["id"]: n for n in t["nodes"]}
        self.assertEqual((t["mesh_master"], t["master"], t["source"]), ("192.168.1.19", "192.168.1.18", "192.168.1.19"))
        self.assertEqual([n["id"] for n in t["nodes"] if n["role"] == "master"], ["192.168.1.19"])
        self.assertEqual(by["192.168.1.19"]["parent"], "")
        for h in ("192.168.1.17", "192.168.1.18", "192.168.1.20"):
            self.assertEqual((by[h]["parent"], by[h]["link"], by[h]["role"]), ("192.168.1.19", "wired", "slave"), h)
        self.assertEqual(t["unlisted"], [])

    def test_parent_from_join_list(self):
        rows = server.parse_topology({"out-body": [
            {"index": "0", "parent": " ", "ip": "10.0.0.1", "uptype": "master", "join-list": ["m", "c"]},
            {"index": "5", "parent": "", "ip": "10.0.0.2", "uptype": "WWan802.11", "rssi": "-70", "join-list": ["p", "m"]}]})
        self.assertEqual(rows[1]["parent"], "0")

    def test_tables_merged_by_address(self):
        """Duplicate indexes don't lose APs, and a slave's own table fills in its uplink."""
        hosts = ["192.168.1.17", "192.168.1.18", "192.168.1.19"]
        master_tab = {"out-body": [dict(FIRMWARE_TOPOLOGY["out-body"][0], index="1", parent="0"),
                                   dict(FIRMWARE_TOPOLOGY["out-body"][1], index="1", parent="1")]}     # same index twice
        slave_tab = {"out-body": [dict(FIRMWARE_TOPOLOGY["out-body"][0], index="1", parent="0"),
                                  dict(FIRMWARE_TOPOLOGY["out-body"][2], index="2", parent="1", uptype="Ethernet")]}
        t = self._run({"192.168.1.18": master_tab, "192.168.1.19": slave_tab}, hosts, "192.168.1.18")
        by = {n["id"]: n for n in t["nodes"]}
        self.assertEqual(set(by), set(hosts))
        self.assertEqual(by["192.168.1.19"]["parent"], "192.168.1.18")
        self.assertEqual(by["192.168.1.19"]["link"], "wired")
        self.assertEqual(t["unlisted"], [])

    def test_mesh_macs(self):
        aps = {"74:3a:ef:00:00:02"}
        self.assertTrue(server.is_mesh_mac("ba:3a:ef:00:00:01", aps))     # locally administered Kaon variant
        self.assertTrue(server.is_mesh_mac("02:3a:ef:00:00:49", aps))
        self.assertTrue(server.is_mesh_mac("74:3A:EF:00:00:02", {"74:3a:ef:00:00:02"}))
        self.assertFalse(server.is_mesh_mac("74:3a:ef:12:34:56", aps))    # a Kaon-made client (set-top box)
        self.assertFalse(server.is_mesh_mac("aa:bb:cc:00:11:22", aps))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port, secs=15):
    end = time.time() + secs
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), 0.3).close()
            return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"port {port} did not open")


class TestFirstStart(unittest.TestCase):
    """A fresh installation without .env: setup page, then the Settings page, then the topology."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.procs = []
        cls.ap_ports = [free_port() for _ in range(3)]
        cls.hosts = [f"127.0.0.1:{p}" for p in cls.ap_ports]
        for i, port in enumerate(cls.ap_ports):
            env = dict(os.environ, MOCK_MASTER="1" if i == 0 else "0", MOCK_PEERS=",".join(cls.hosts[1:]),
                       MOCK_SHARED=os.path.join(cls.tmp, "shared.json"))
            cls.procs.append(subprocess.Popen([sys.executable, os.path.join(TESTS, "mock_ap.py"), str(port)], env=env))
        cls.port = free_port()
        env = {k: v for k, v in os.environ.items() if k not in appconfig.ENV_IMPORT}     # no old .env
        env.update(PORT=str(cls.port), DATA_DIR=cls.tmp)
        cls.procs.append(subprocess.Popen([sys.executable, os.path.join(APP, "server.py")], env=env, stderr=subprocess.DEVNULL))
        for p in cls.ap_ports + [cls.port]:
            wait_port(p)
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        for p in cls.procs:
            p.terminate()
            p.wait(5)

    def call(self, o, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data is not None else {})
        try:
            with o.open(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def test_first_start_flow(self):
        o = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        other = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        self.assertEqual(self.call(o, "GET", "/api/setup")[1]["setup"], True)
        self.assertEqual(self.call(o, "GET", "/api/configuration")[0], 401)          # nothing without a login
        self.assertEqual(self.call(o, "POST", "/api/login", {"user": "admin", "password": ""})[0], 409)
        st, r = self.call(o, "POST", "/api/setup", {"user": "admin", "password": "short"})
        self.assertEqual((st, set(r["errors"])), (400, {"ui_password"}))
        st, r = self.call(o, "POST", "/api/setup", {"user": "admin", "password": "first-pass"})
        self.assertEqual(st, 200, r)
        # a second visitor can't create the login again
        self.assertEqual(self.call(other, "POST", "/api/setup", {"user": "x", "password": "takeover!"})[0], 409)
        self.assertEqual(self.call(other, "GET", "/api/setup")[1]["setup"], False)
        self.assertEqual(self.call(other, "POST", "/api/login", {"user": "admin", "password": "takeover!"})[0], 401)

        st, c = self.call(o, "GET", "/api/configuration")
        self.assertEqual(st, 200)
        self.assertTrue(c["config"]["auto_hosts"])
        self.assertFalse(c["config"]["ap_password_set"])
        st, r = self.call(o, "PUT", "/api/configuration", {"auto_hosts": False, "hosts": self.hosts, "ap_password": "secret",
                                                          "ssh_enabled": False})
        self.assertEqual(st, 200, r)
        self.assertEqual(r["hosts"], self.hosts)
        with open(os.path.join(self.tmp, "config.json")) as f:
            stored = json.load(f)
        self.assertEqual(stored["ap_password"], "secret")
        self.assertNotIn("first-pass", json.dumps(stored))                     # the app password only as a hash
        cfg = self.call(o, "GET", "/api/config")[1]
        self.assertEqual((cfg["hosts"], cfg["password_set"]), (self.hosts, True))

        st, t = self.call(o, "GET", "/api/topology?clients=1")
        self.assertEqual((st, t["source"]), (200, self.hosts[0]))
        by = {n["ip"]: n for n in t["nodes"]}
        self.assertEqual([by[h]["link"] for h in self.hosts], ["root", "wired", "wireless"])
        self.assertEqual(by[self.hosts[2]]["rssi"], -61)
        self.assertEqual(by[self.hosts[0]]["role"], "master")
        macs = [c["mac"] for c in by[self.hosts[0]]["clients"]]
        self.assertIn("aa:bb:cc:00:11:20", macs)
        self.assertNotIn("02:3a:ef:00:00:49", macs)                           # the backhaul is not a client

        # changing the app login signs out the other sessions
        st, r = self.call(o, "PUT", "/api/configuration", {"ui_password": "second-pass", "ui_password_current": "first-pass"})
        self.assertEqual(st, 200, r)
        self.assertEqual(self.call(o, "GET", "/api/config")[0], 200)
        self.assertEqual(self.call(other, "POST", "/api/login", {"user": "admin", "password": "second-pass"})[0], 200)


if __name__ == "__main__":
    unittest.main()
