"""Tests for Kaon AP manager. Run:  python -m unittest discover -s tests -v

Unit tests need nothing; the integration tests start fake APs (tests/mock_ap.py) and the server locally.
No real access point is contacted.
"""
import json
import os
import pty
import select
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from http.cookiejar import CookieJar

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
TESTS = os.path.join(ROOT, "tests")
sys.path.insert(0, APP)
os.environ.setdefault("AP_HOSTS", "127.0.0.1:1")

import server  # noqa: E402
import ssh_shell  # noqa: E402
from kaon import KaonAP, APError  # noqa: E402


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"port {port} did not open")


# ---------------------------------------------------------------- unit tests
class TestParsing(unittest.TestCase):
    SAMPLE = (
        "@@IF wl0 0 Uplink SSID\n@@STA wl0 62:3A:EF:00:00:61\n\t smoothed rssi: -58\n"
        "\t rate of last tx pkt: 1729000 kbps\n\t link bandwidth = 160 MHZ\n"
        "@@IF wl0.1 1 Home\n@@STA wl0.1 AA:BB:CC:00:11:22\n\t idle 3 seconds\n\t in network 1234 seconds\n"
        "\t tx total bytes: 1000\n\t rx data bytes: 2000\n\t rate of last tx pkt: 1201000 kbps\n"
        "\t rate of last rx pkt: 864000 kbps\n\t smoothed rssi: -47\n"
        "@@ARP\nIP address HW type Flags HW address Mask Device\n"
        "192.168.1.50 0x1 0x2 aa:bb:cc:00:11:22 * br0\n"
    )

    def test_parse_clients(self):
        c = ssh_shell.parse_clients(self.SAMPLE)
        self.assertEqual(len(c), 2)
        up, cl = c
        self.assertEqual(up["role"], "uplink")
        self.assertEqual(up["bw_mhz"], 160)
        self.assertEqual(cl["role"], "client")
        self.assertEqual(cl["ssid"], "Home")
        self.assertEqual(cl["rssi"], -47)
        self.assertEqual((cl["tx_rate_mbps"], cl["rx_rate_mbps"]), (1201, 864))
        self.assertEqual((cl["connected_s"], cl["idle_s"]), (1234, 3))
        self.assertEqual(cl["ip"], "192.168.1.50")

    def test_detect_role(self):
        self.assertEqual(server.detect_role({"mesh": {"mode": "Master", "friendly": "A"}}), "master")
        self.assertEqual(server.detect_role({"mode": "Repeater"}), "slave")
        self.assertEqual(server.detect_role({"mode": "Slave"}), "slave")
        self.assertIsNone(server.detect_role({"mode": "7"}))
        self.assertEqual(server.detect_role({"master": "enable"}), "master")
        self.assertEqual(server.mesh_field({"mesh": {"friendly": "Living room"}}, "friendly"), "Living room")

    def test_validate(self):
        self.assertEqual(server.validate({"ssid": "Home", "key": "longenough"}), [])
        self.assertTrue(server.validate({"ssid": "bad/ssid"}))
        self.assertTrue(server.validate({"key": "short"}))
        self.assertTrue(server.validate({"key": "has space 123"}))
        self.assertTrue(server.validate({"method": "WEP"}))
        self.assertTrue(server.validate({"method": "WPA2"}, server.MAIN_METHODS))

    def test_ap_refusal(self):
        from kaon import ap_refusal
        msg = {"text": "System setting is not applied during the mesh grouping.\rWhen the WPS LEDs of all slaves are solid, please try again."}
        refused, busy, text = ap_refusal(201, msg)
        self.assertTrue(refused and busy)
        self.assertNotIn("\r", text)
        self.assertEqual(ap_refusal(201, {"text": "Invalid key"})[:2], (True, False))
        self.assertEqual(ap_refusal(200, {"result": "ok"})[:2], (False, False))

    def test_same_wlan(self):
        a = {"status": "enable", "ssid": "x", "isolate": "disable", "hidden": "disable",
             "encryption": {"method": "WPA2", "key": "k1234567"}}
        self.assertTrue(server.same_wlan(a, dict(a)))
        self.assertFalse(server.same_wlan(a, {**a, "encryption": {"method": "WPA2", "key": "other123"}}))


@unittest.skipUnless(hasattr(pty, "fork"), "needs a POSIX pty")
class TestShellEscape(unittest.TestCase):
    """A fake CMS CLI that only drops to /bin/sh on the escape command."""
    FAKE_CLI = (
        "import os,sys\nsys.stdout.write('Kaon CLI\\n > ');sys.stdout.flush()\n"
        "while True:\n line=sys.stdin.readline()\n if not line: break\n"
        " if line.strip()=='echo ; exec /bin/sh -i': os.execv('/bin/sh',['/bin/sh','-i'])\n"
        " sys.stdout.write('Invalid command\\n > ');sys.stdout.flush()\n"
    )

    def test_escape_and_markers(self):
        class Chan:
            def __init__(s, code):
                s.pid, s.fd = pty.fork()
                if s.pid == 0:
                    os.execv(sys.executable, [sys.executable, "-c", code])

            def send(s, d): os.write(s.fd, d.encode())
            def recv(s, n): return os.read(s.fd, n)
            def recv_ready(s): return bool(select.select([s.fd], [], [], 0)[0])
            def exit_status_ready(s): return False

        ok, out = ssh_shell.run_in_shell(Chan(self.FAKE_CLI), 'echo "hello"; echo "@@IF wl0.1 1 My SSID"', timeout=10)
        self.assertTrue(ok, out)
        self.assertEqual(out.strip().splitlines(), ["hello", "@@IF wl0.1 1 My SSID"])


# ---------------------------------------------------------------- integration tests (fake APs + server)
class TestIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        shared = os.path.join(cls.tmp, "shared.json")
        cls.ap_ports = [free_port() for _ in range(3)]
        cls.procs = []
        for i, port in enumerate(cls.ap_ports):
            env = dict(os.environ, MOCK_MASTER="1" if i == 0 else "0", MOCK_SHARED=shared, MOCK_SYNC="1",
                       MOCK_SYNC_DELAY="1", MOCK_GROUP_SECS="2")
            cls.procs.append(subprocess.Popen([sys.executable, os.path.join(TESTS, "mock_ap.py"), str(port)], env=env))
        for port in cls.ap_ports:
            wait_port(port)
        cls.hosts = [f"127.0.0.1:{p}" for p in cls.ap_ports]
        cls.port = free_port()
        env = dict(os.environ, AP_HOSTS=",".join(cls.hosts), AP_PASSWORD="secret", UI_USER="admin",
                   UI_PASSWORD="ui-pass", PORT=str(cls.port), DATA_DIR=cls.tmp, SSH_ENABLED="0",
                   POLL_SECONDS="0.5", GROUPING_WAIT="20", SYNC_WAIT="20", MAIN_SETTLE="0.5")
        cls.procs.append(subprocess.Popen([sys.executable, os.path.join(APP, "server.py")], env=env,
                                          stderr=subprocess.DEVNULL))
        wait_port(cls.port)
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        for p in cls.procs:
            p.terminate()
            p.wait(5)

    def opener(self, login=True):
        o = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        if login:
            st, _ = self.call(o, "POST", "/api/login", {"user": "admin", "password": "ui-pass"})
            self.assertEqual(st, 200)
        return o

    def call(self, o, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data is not None else {})
        try:
            with o.open(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def run_job(self, o, method, path, body):
        st, r = self.call(o, method, path, body)
        self.assertEqual(st, 200, r)
        end = time.time() + 60
        while time.time() < end:
            st, j = self.call(o, "GET", f"/api/jobs/{r['job']}")
            if j["done"]:
                return j
            time.sleep(0.3)
        self.fail("job did not finish")

    def test_01_login_required(self):
        o = self.opener(login=False)
        self.assertEqual(self.call(o, "GET", "/api/config")[0], 401)
        self.assertEqual(self.call(o, "POST", "/api/login", {"user": "admin", "password": "nope"})[0], 401)

    def test_02_summary_names_roles(self):
        o = self.opener()
        st, m = self.call(o, "GET", f"/api/ap/{self.hosts[0]}/summary")
        self.assertEqual(st, 200)
        self.assertTrue(m["ok"])
        self.assertEqual((m["name"], m["role"]), ("Living room", "master"))
        self.assertEqual(len(m["slots"]), 4)
        self.assertEqual(m["main"]["0"]["ssid"], "Home-5G")
        st, s = self.call(o, "GET", f"/api/ap/{self.hosts[1]}/summary")
        self.assertEqual(s["role"], "slave")

    def test_03_extra_ssid_via_master_with_grouping(self):
        o = self.opener()
        for h in self.hosts:                      # make sure roles are known
            self.call(o, "GET", f"/api/ap/{h}/summary")
        j = self.run_job(o, "PUT", "/api/extra/2", {"ssid": "HomeIoT", "key": "iotpass123", "method": "WPA2",
                                                     "isolate": "disable", "hidden": "disable",
                                                     "bands": {"0": True, "1": True}})
        text = "\n".join(l["msg"] for l in j["log"])
        self.assertTrue(j["ok"], text)
        self.assertIn("mesh is still grouping", text)          # 2.4 GHz write had to wait for the 5 GHz grouping
        self.assertIn(f"{self.hosts[1]} updated", text)
        st, x = self.call(o, "GET", "/api/extra")
        for slot in x["slots"]:
            if slot["slot"] == 2:
                self.assertEqual(set(slot["hosts"].values()), {"same"})
                self.assertEqual(slot["master"]["ssid"], "HomeIoT")

    def test_04_only_one_change_at_a_time_and_resync(self):
        o = self.opener()
        time.sleep(2.5)                            # let the previous grouping end
        st, r = self.call(o, "POST", "/api/extra/sync", {})
        self.assertEqual(st, 200)
        st2, r2 = self.call(o, "POST", "/api/extra/sync", {})
        self.assertEqual(st2, 409)                 # second change refused while the first runs
        while True:
            st, j = self.call(o, "GET", f"/api/jobs/{r['job']}")
            if j["done"]:
                break
            time.sleep(0.3)
        self.assertTrue(j["ok"], j["log"])

    def test_045_disable_slot_via_master(self):
        o = self.opener()
        time.sleep(2.5)
        j = self.run_job(o, "POST", "/api/extra/2/disable", {})
        self.assertTrue(j["ok"], j["log"])
        for h in self.hosts:
            for r in (0, 1):
                st, g = self.call(o, "GET", f"/api/ap/{h}/guest/{r}/2")
                self.assertEqual(g["wlan"]["status"], "disable", (h, r))
                self.assertEqual(g["wlan"]["ssid"], "HomeIoT")        # name kept

    def test_046_single_band(self):
        o = self.opener()
        time.sleep(2.5)
        j = self.run_job(o, "PUT", "/api/extra/1/1", {"status": "enable", "ssid": "Only24", "key": "only24pass",
                                                       "method": "WPA2", "isolate": "enable", "hidden": "disable"})
        self.assertTrue(j["ok"], j["log"])
        st, g24 = self.call(o, "GET", f"/api/ap/{self.hosts[2]}/guest/1/1")
        st, g5 = self.call(o, "GET", f"/api/ap/{self.hosts[2]}/guest/0/1")
        self.assertEqual((g24["wlan"]["ssid"], g24["wlan"]["status"], g24["wlan"]["isolate"]), ("Only24", "enable", "enable"))
        self.assertNotEqual(g5["wlan"]["ssid"], "Only24")                 # 5 GHz untouched
        time.sleep(2.5)
        j = self.run_job(o, "POST", "/api/extra/1/1/disable", {})
        self.assertTrue(j["ok"], j["log"])
        st, g24 = self.call(o, "GET", f"/api/ap/{self.hosts[1]}/guest/1/1")
        self.assertEqual((g24["wlan"]["status"], g24["wlan"]["ssid"]), ("disable", "Only24"))

    def test_05_main_ssid_via_master(self):
        o = self.opener()
        time.sleep(2.5)
        j = self.run_job(o, "PUT", "/api/main", {"0": {"ssid": "NewMain", "method": "WPA2 Mixed"}})
        self.assertTrue(j["ok"], j["log"])
        st, m = self.call(o, "GET", f"/api/ap/{self.hosts[2]}/main")
        self.assertEqual(m["main"]["0"]["ssid"], "NewMain")

    def test_06_unreachable_ap(self):
        ap = KaonAP(f"127.0.0.1:{free_port()}", "admin", "secret")
        with self.assertRaises(APError):
            ap.get_guest(0, 1)

    def test_07_settings_persist(self):
        o = self.opener()
        st, s = self.call(o, "PUT", "/api/settings", {"enforce": True, "interval_min": 5})
        self.assertEqual((s["enforce"], s["interval_min"]), (True, 5))
        with open(os.path.join(self.tmp, "settings.json")) as f:
            self.assertTrue(json.load(f)["enforce"])


if __name__ == "__main__":
    unittest.main()
