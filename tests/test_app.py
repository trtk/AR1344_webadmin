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


# ---------------------------------------------------------------- link aggregation (simulated SSH)
BOND_OK = """Ethernet Channel Bonding Driver: v3.7.1 (April 27, 2011)

Bonding Mode: IEEE 802.3ad Dynamic link aggregation
Transmit Hash Policy: layer3+4 (1)
MII Status: up
MII Polling Interval (ms): 100

802.3ad info
LACP rate: fast
Active Aggregator Info:
\tAggregator ID: 1
\tNumber of ports: 2
\tPartner Mac Address: 00:11:22:33:44:55

Slave Interface: eth0
MII Status: up
Speed: 1000 Mbps
Aggregator ID: 1

Slave Interface: eth1
MII Status: up
Speed: 1000 Mbps
Aggregator ID: 1
"""


class FakeAPShell:
    """Plays the AP side of the SSH scripts used by lag.py."""
    def __init__(self, wireless_uplink=False, reachable_after_bond=True):
        self.bond = False
        self.confirmed = False
        self.persistent = False
        self.wireless = wireless_uplink
        self.reachable = reachable_after_bond
        self.calls = []

    def run_script(self, host, user, pw, script, **kw):
        import lag
        self.calls.append(script[:40])
        if self.bond and not self.reachable:
            return False, "SSH to host failed: timed out"
        if "KAONBONDEOF" in script:
            self.bond = True
            return True, "started\n"
        if script == lag.CONFIRM_CMD:
            self.confirmed = True
            return True, "confirmed\n"
        if script == lag.PERSIST_CMD:
            self.persistent = True
            return True, "persisted\n"
        if script == lag.REMOVE_CMD:
            self.persistent = False
            self.bond = False          # (after the reboot)
            return True, "removed\n"
        if script == lag.STATUS_SCRIPT:
            up = "wl0 ap=0 bssid=62:3A:EF:00:00:61" if self.wireless else "wl0 ap=1 bssid=00:00:00:00:00:00"
            return True, (f"@@BOND\n{BOND_OK if self.bond else 'none'}\n@@BR\nbridge name\tid\tSTP\tinterfaces\nbr0\tx\tno\t"
                          f"{'bond0' if self.bond else 'eth0.0'}\n@@ETH\neth0 up 1000\neth1 up 1000\n"
                          f"@@PERSIST\n{'yes' if self.persistent else 'no'}\n@@CONFIRMED\n{'yes' if self.confirmed else 'no'}\n"
                          f"@@UPLINK\n{up}\nwl1 ap=1 bssid=00:00:00:00:00:00\n@@FC\nok\n@@LOG\n")
        return False, "unexpected script"


class TestLinkAggregation(unittest.TestCase):
    def setUp(self):
        import lag
        self.lag = lag
        self._orig = (ssh_shell.run_script, server.time.sleep, lag.CONFIRM_SECS, server.APS)
        server.time.sleep = lambda s: None
        lag.CONFIRM_SECS = 44

        class FakeWebAP:
            def reboot(self): return {"ok": True}
            def get_guest(self, r, s): return {"status": "disable"}
        server.APS = {"ap1": FakeWebAP()}

    def tearDown(self):
        ssh_shell.run_script, server.time.sleep, self.lag.CONFIRM_SECS, server.APS = self._orig

    def run_fn(self, fn):
        job = server.Job("t")
        return fn(job), "\n".join(l["msg"] for l in job.log)

    def test_parse_status(self):
        st = self.lag.parse_status(FakeAPShell().run_script("h", "", "", self.lag.STATUS_SCRIPT)[1].replace("none", BOND_OK))
        self.assertEqual(st["bond"]["mode"], "IEEE 802.3ad Dynamic link aggregation")
        self.assertEqual([s["name"] for s in st["bond"]["slaves"]], ["eth0", "eth1"])
        self.assertEqual(st["bond"]["partner_mac"], "00:11:22:33:44:55")
        self.assertEqual(st["warnings"], [])

    def test_script_is_valid_shell(self):
        for cfg in ({}, {"mode": "balance-xor", "hash": "layer2+3"}, {"mode": "active-backup", "fcoff": False}):
            r = subprocess.run(["sh", "-n"], input=self.lag.bond_script(cfg), text=True, capture_output=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        with self.assertRaises(ValueError):
            self.lag.clean_cfg({"mode": "802.3ad; reboot"})

    def test_full_cycle(self):
        fake = FakeAPShell()
        ssh_shell.run_script = fake.run_script
        ok, log = self.run_fn(server.lag_test_job("ap1", self.lag.clean_cfg({})))
        self.assertTrue(ok, log)
        self.assertTrue(fake.confirmed)
        self.assertIn("CONFIRMED", log)
        ok, log = self.run_fn(server.lag_persist_job("ap1"))
        self.assertTrue(ok and fake.persistent, log)
        ok, log = self.run_fn(server.lag_remove_job("ap1"))
        self.assertTrue(ok, log)
        self.assertFalse(fake.persistent or fake.bond)

    def test_refuses_wireless_uplink(self):
        fake = FakeAPShell(wireless_uplink=True)
        ssh_shell.run_script = fake.run_script
        ok, log = self.run_fn(server.lag_test_job("ap1", self.lag.clean_cfg({})))
        self.assertFalse(ok)
        self.assertIn("WIRELESS", log)
        self.assertFalse(fake.bond)

    def test_unreachable_rolls_back(self):
        fake = FakeAPShell(reachable_after_bond=False)
        ssh_shell.run_script = fake.run_script
        ok, log = self.run_fn(server.lag_test_job("ap1", self.lag.clean_cfg({})))
        self.assertFalse(ok)
        self.assertFalse(fake.confirmed)
        self.assertIn("rolls back", log)

    def test_persist_needs_confirmed_test(self):
        fake = FakeAPShell()
        ssh_shell.run_script = fake.run_script
        ok, log = self.run_fn(server.lag_persist_job("ap1"))
        self.assertFalse(ok)
        self.assertFalse(fake.persistent)


# ---------------------------------------------------------------- VLAN per extra SSID
class TestVlan(unittest.TestCase):
    def setUp(self):
        import vlan
        self.vlan = vlan

    def test_clean_map(self):
        self.assertEqual(self.vlan.clean_map({"0/1": 20, "1/1": "20", "0/2": None, "1/2": ""}), {"wl0.2": 20, "wl1.2": 20})
        for bad in ({"0/1": 0.5}, {"0/1": 5000}, {"2/1": 10}, {"0/1": "x"}):
            with self.assertRaises((ValueError, TypeError)):
                self.vlan.clean_map(bad)

    def test_scripts_are_valid_shell(self):
        for txt in (self.vlan.agent_script(), self.vlan.apply_cmd({"wl0.2": 20}), self.vlan.apply_cmd({}),
                    self.vlan.persist_cmd({"wl0.2": 20}), self.vlan.persist_cmd({}), self.vlan.STATUS_SCRIPT):
            r = subprocess.run(["sh", "-n"], input=txt, text=True, capture_output=True)
            self.assertEqual(r.returncode, 0, r.stderr + txt[:200])

    def test_agent_in_sandbox(self):
        """Run the real agent against a fake /sys/class/net with stub brctl/ip/wlctl."""
        root = tempfile.mkdtemp()
        net, binp = os.path.join(root, "net"), os.path.join(root, "bin")
        os.makedirs(os.path.join(net, "br0", "brif"))
        os.makedirs(binp)
        for i in ("eth0.0", "wl0", "wl0.1", "wl0.2", "wl0.3", "wl1.2", "wds0.0.1"):
            os.makedirs(os.path.join(net, i))
            open(os.path.join(net, "br0", "brif", i), "w").close()
        stubs = {
            "brctl": f'N={net}\ncase "$1" in addbr) mkdir -p $N/$2/brif;; delbr) rm -rf $N/$2;; '
                     'addif) [ -d $N/$2/brif ] && : > $N/$2/brif/$3;; delif) rm -f $N/$2/brif/$3;; esac',
            "ip": f'N={net}\n[ "$1 $2" = "link add" ] && mkdir -p $N/$6\n[ "$1 $2" = "link del" ] && rm -rf $N/$3\nexit 0',
            "wlctl": '[ "$2" = "wl0" ] && echo 0 || echo 1',       # wl0 = uplink STA of a wireless slave
            "logger": "exit 0"}
        for name, body in stubs.items():
            with open(os.path.join(binp, name), "w") as f:
                f.write("#!/bin/sh\n" + body + "\n")
            os.chmod(os.path.join(binp, name), 0o755)
        agent = (self.vlan.agent_script().replace("N=/sys/class/net", f"N={net}")
                 .replace("/tmp/kaon_vlan", os.path.join(root, "kv")).replace("/data/kaon_vlan", os.path.join(root, "pkv")))
        with open(os.path.join(root, "agent.sh"), "w") as f:
            f.write(agent)
        env = dict(os.environ, PATH=binp + ":" + os.environ["PATH"])

        def run(conf, action="once"):
            with open(os.path.join(root, "kv.conf"), "w") as f:
                f.write(self.vlan.conf_text(conf))
            subprocess.run(["sh", os.path.join(root, "agent.sh"), action], env=env, check=True, capture_output=True)
            return {b: sorted(os.listdir(os.path.join(net, b, "brif"))) for b in os.listdir(net)
                    if b == "br0" or b.startswith("brv")}

        br = run({"wl0.2": 20, "wl1.2": 20, "wl0.3": 2})      # VLAN 2 must not collide with SSID wl0.2
        self.assertEqual(br["brv20"], ["v20-eth0.0", "v20-wds0.0.1", "v20-wl0", "wl0.2", "wl1.2"])
        self.assertEqual(br["brv2"], ["v2-eth0.0", "v2-wds0.0.1", "v2-wl0", "wl0.3"])
        self.assertNotIn("wl0.2", br["br0"])
        os.remove(os.path.join(net, "brv20", "brif", "wl0.2"))          # stock CMS puts it back into br0
        open(os.path.join(net, "br0", "brif", "wl0.2"), "w").close()
        br = run({"wl0.2": 20, "wl1.2": 20, "wl0.3": 2})
        self.assertIn("wl0.2", br["brv20"])
        self.assertNotIn("wl0.2", br["br0"])
        br = run({"wl0.2": 20})                                  # wl1.2 and VLAN 2 removed
        self.assertNotIn("brv2", br)
        self.assertIn("wl1.2", br["br0"])
        self.assertIn("wl0.3", br["br0"])
        br = run({}, "clear")
        self.assertEqual(set(br), {"br0"})
        self.assertFalse([n for n in os.listdir(net) if n.startswith("v")])
        self.assertEqual(br["br0"], ["eth0.0", "wds0.0.1", "wl0", "wl0.1", "wl0.2", "wl0.3", "wl1.2"])

    def test_apply_job_refuses_without_ssh_everywhere(self):
        orig = (server.HOSTS, server.ssh_ok)
        try:
            server.HOSTS = ["a", "b"]
            server.ssh_ok = lambda h: h == "a"
            job = server.Job("t")
            self.assertFalse(server.vlan_job(False)(job))
            self.assertIn("No SSH for: b", "\n".join(l["msg"] for l in job.log))
        finally:
            server.HOSTS, server.ssh_ok = orig

    def test_apply_job(self):
        import vlan
        state = {}

        def fake(host, u, p, script, **kw):
            if script == vlan.STATUS_SCRIPT:
                conf = state.get(host, {})
                vids = sorted(set(conf.values()))
                br = "".join(f"brv{v} {' '.join(i for i, x in conf.items() if x == v)} v{v}-eth0.0\n" for v in vids)
                return True, (f"@@VLANSUP\nyes\n@@RUN\n{'yes' if conf else 'no'}\n@@PERSIST\nno\n@@CONF\n"
                              + "".join(f"{i} {v}\n" for i, v in conf.items())
                              + f"@@BR\nbr0 eth0.0 wl0.1\n{br}@@LOG\n")
            if "KAONVLANEOF" in script:
                state[host] = {ln.split()[0]: int(ln.split()[1]) for ln in script.split("KAONVLANEOF\n")[1].split("<<'KAONVLANEOF'\n")[1].splitlines() if ln.strip()}
                return True, "applied\n"
            return False, "?"
        orig = (server.HOSTS, server.ssh_ok, ssh_shell.run_script, server.time.sleep, dict(server.SETTINGS))
        try:
            server.HOSTS = ["a", "b"]
            server.ssh_ok = lambda h: True
            ssh_shell.run_script = fake
            server.time.sleep = lambda s: None
            server.SETTINGS["vlans"] = {"0/1": 20, "1/1": 20}
            job = server.Job("t")
            self.assertTrue(server.vlan_job(False)(job), job.log)
            self.assertEqual(state["b"], {"wl0.2": 20, "wl1.2": 20})
            self.assertIn("a: wl0.2 in VLAN 20 via v20-eth0.0", "\n".join(l["msg"] for l in job.log))
        finally:
            server.HOSTS, server.ssh_ok, ssh_shell.run_script, server.time.sleep = orig[:4]
            server.SETTINGS.clear(); server.SETTINGS.update(orig[4])
