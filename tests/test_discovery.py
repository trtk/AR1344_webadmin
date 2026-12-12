"""Tests for AP discovery (app/discovery.py). Run:  python -m unittest discover -s tests -v

The messages below have the structure of real AR1344E announcements (firmware 5027p1AR13441481951),
with addresses changed. No network beyond the loopback interface is used.
"""
import os
import socket
import sys
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
os.environ.setdefault("AP_HOSTS", "127.0.0.1:1")

import discovery  # noqa: E402


def notify(ip, uid, nt, seq, extra=""):
    return (f"NOTIFY * HTTP/1.1 \r\nHOST:239.255.255.250: 1933\r\nCache-Control:max-age=30\r\n"
            f"Location:http://{ip}:5533/dyndev-RSS/uuid:{uid}\r\nNT:{nt}\r\nNTS:ssdp:alive\r\n"
            f"Server:KaonMedia-Starter/2.2b78p13 UPnP/1.0 RSS/1.1\r\nUSN:uuid:{uid}::{nt}\r\n"
            f"SEQ: 30018/17413 {seq}\r\n{extra}StaNo:3\r\n\r\n").encode()


def response(ip, uid, seq, extra=""):
    st = "urn:com-kaonmedia:service:Garden-App:1"
    return (f"HTTP/1.1 200 OK\r\nST:{st}\r\nUSN:uuid:{uid}::{st}\r\n"
            f"Location:http://{ip}:5533/dyndev-RSS/uuid:{uid}\r\n"
            f"Server:KaonMedia-Starter/2.2b78p13 UPnP/1.0 RSS/1.1 Proc/Ver\r\nEXT:\r\nCache-Control:max-age=30\r\n"
            f"SEQ: 30018/17413 {seq}\r\n{extra}\r\n").encode()


MESH = "743aef00-0003"
U1, U2, U3, U4 = (f"743aef00-000{i}-743a-ef00-000{i}00f08930" for i in (1, 2, 3, 4))
MASTER_EXTRA = (f"M_Key: uuid:{MESH}\r\nSList: 0115 0117 0118 \r\nSsoInfo: 1\r\n"
                "ApList: ba:3a:ef:00:00:02/c2:3a:ef:00:00:03\r\nFOId: 47A4\r\nWlanCh: 4097/59698\r\nSlvMaxNo: 64/3\r\n")
CAPTURE = [
    ("10.0.0.15", notify("10.0.0.15", U1, "upnp:rootdevice", "AutoMstr/0")),     # slave that names no master
    ("10.0.0.15", notify("10.0.0.15", U1, "urn:com-kaonmedia:service:Garden-CfgSlave:1", "AutoMstr/0")),
    ("10.0.0.16", notify("10.0.0.16", U2, "urn:com-kaonmedia:service:Garden-CfgMaster:1", "AutoMstr/1 ConSlvNo/3", MASTER_EXTRA)),
    ("10.0.0.16", b"M-SEARCH * HTTP/1.1 \r\nHOST:239.255.255.250:1933\r\nST:urn:com-kaonmedia:service:Garden-CfgSlave:1\r\n"
                  b"Man:\"ssdp:discover\"\r\nMX:3\r\n\r\n"),
    ("10.0.0.17", notify("10.0.0.17", U3, "urn:com-kaonmedia:service:Garden-App:1", f"AutoMstr/1 ConMstr/uuid:{MESH}",
                         "_ExTcFg_: CmdID/011352 Encrypt/1 CfgData/Ii1Sbh ExtData/Ii1Sbh0R \r\n")),
    ("10.0.0.18", response("10.0.0.18", U4, f"AutoMstr/1 ConMstr/uuid:{MESH}")),
    ("10.0.0.50", b"NOTIFY * HTTP/1.1\r\nHOST:239.255.255.250:1900\r\nNT:upnp:rootdevice\r\nServer:Linux UPnP/1.0 Other/1\r\n\r\n"),
]


class TestParse(unittest.TestCase):
    def test_master_message(self):
        m = discovery.parse_message(CAPTURE[2][1], "10.0.0.16")
        self.assertEqual((m["ip"], m["kind"], m["mac"]), ("10.0.0.16", "CfgMaster", "74:3a:ef:00:00:02"))
        self.assertEqual((m["mesh_key"], m["slave_count"], m["slave_octets"]), (MESH, "3", [0x15, 0x17, 0x18]))

    def test_slave_and_response(self):
        m = discovery.parse_message(CAPTURE[5][1], "10.0.0.18")
        self.assertEqual((m["kind"], m["member_of"], m["mac"]), ("App", MESH, "74:3a:ef:00:00:04"))

    def test_ignores_searches_and_other_devices(self):
        self.assertIsNone(discovery.parse_message(CAPTURE[3][1], "10.0.0.16"))
        self.assertIsNone(discovery.parse_message(CAPTURE[6][1], "10.0.0.50"))
        self.assertIsNone(discovery.parse_message(b"\xff\xfe garbage", "10.0.0.51"))

    def test_location_wins_over_source(self):
        m = discovery.parse_message(notify("10.0.0.20", U1, "upnp:rootdevice", "AutoMstr/0"), "10.9.9.9")
        self.assertEqual(m["ip"], "10.0.0.20")

    def test_merge(self):
        aps = discovery.merge(discovery.parse_message(d, ip) for ip, d in CAPTURE)
        self.assertEqual([a["ip"] for a in aps], ["10.0.0.15", "10.0.0.16", "10.0.0.17", "10.0.0.18"])
        by = {a["ip"]: a for a in aps}
        self.assertEqual(by["10.0.0.16"]["role"], "master")
        self.assertEqual(by["10.0.0.16"]["slaves"], ["10.0.0.21", "10.0.0.23", "10.0.0.24"])
        for ip in ("10.0.0.15", "10.0.0.17", "10.0.0.18"):
            self.assertEqual(by[ip]["role"], "slave", ip)
        self.assertEqual({a["mesh"] for a in aps if a["ip"] != "10.0.0.15"}, {MESH})
        self.assertEqual(by["10.0.0.16"]["firmware"], "2.2b78p13")

    def test_master_slave_list_adds_mesh_membership(self):
        msgs = [discovery.parse_message(notify("10.0.0.16", U2, "urn:com-kaonmedia:service:Garden-CfgMaster:1",
                                               "AutoMstr/1 ConSlvNo/1", f"M_Key: uuid:{MESH}\r\nSList: 010f \r\n"), "10.0.0.16"),
                discovery.parse_message(notify("10.0.0.15", U1, "upnp:rootdevice", "AutoMstr/0"), "10.0.0.15")]
        by = {a["ip"]: a for a in discovery.merge(msgs)}
        self.assertEqual((by["10.0.0.15"]["role"], by["10.0.0.15"]["mesh"]), ("slave", MESH))


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestScan(unittest.TestCase):
    def send_later(self, port, packets, delay):
        def run():
            time.sleep(delay)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                for _ip, data in packets:
                    s.sendto(data, ("127.0.0.1", port))
        threading.Thread(target=run, daemon=True).start()

    def test_scan_receives_answers(self):
        port = free_udp_port()
        self.send_later(port, CAPTURE, 0.3)
        t = time.time()
        aps = discovery.discover(1.0, search=False, port=port)
        self.assertLess(time.time() - t, 3)
        self.assertEqual(len(aps), 4)      # sent from 127.0.0.1, but each Location names the AP

    def test_waits_longer_when_nothing_answers(self):
        port = free_udp_port()
        self.send_later(port, CAPTURE[:2], 1.5)
        aps = discovery.discover(0.5, search=False, port=port, extend_to=4)
        self.assertEqual([a["ip"] for a in aps], ["10.0.0.15"])

    def test_hooks_run(self):
        calls = []
        discovery.HOOKS.update(before=lambda: calls.append("before"), after=lambda: calls.append("after"))
        try:
            discovery.discover(0.2, search=False, port=free_udp_port(), extend_to=0.2)
        finally:
            discovery.HOOKS.update(before=None, after=None)
        self.assertEqual(calls, ["before", "after"])


class TestServerAutoHosts(unittest.TestCase):
    def test_run_discovery_adds_hosts_in_auto_mode(self):
        import server
        found = discovery.merge(discovery.parse_message(d, ip) for ip, d in CAPTURE)
        saved = (server.AUTO_HOSTS, list(server.HOSTS), dict(server.APS), server.discovery.discover,
                 server.save_settings, dict(server.DISCOVERED))
        try:
            server.AUTO_HOSTS = True
            server.discovery.discover = lambda secs=0: found
            server.save_settings = lambda: None
            v = server.run_discovery()
            self.assertEqual(v["added"], ["10.0.0.15", "10.0.0.16", "10.0.0.17", "10.0.0.18"])
            self.assertTrue(all(a["configured"] for a in v["aps"]))
            self.assertIn("10.0.0.16", server.APS)
            self.assertEqual([h for h in server.HOSTS if h.startswith("10.")],     # kept sorted by address
                             ["10.0.0.15", "10.0.0.16", "10.0.0.17", "10.0.0.18"])
            self.assertEqual(server.SETTINGS["discovered"], v["added"])
            self.assertEqual(server.run_discovery()["added"], [])                       # nothing twice
            server.SETTINGS["master"] = ""
            server.ROLES.clear()
            self.assertEqual(server.master(), "10.0.0.16")                              # role from discovery
        finally:
            (server.AUTO_HOSTS, hosts, aps, server.discovery.discover, server.save_settings, disc) = saved
            server.HOSTS[:] = hosts
            server.APS.clear()
            server.APS.update(aps)
            server.DISCOVERED.clear()
            server.DISCOVERED.update(disc)
            server.SETTINGS["discovered"] = []

    def test_fixed_hosts_are_not_changed(self):
        import server
        found = discovery.merge(discovery.parse_message(d, ip) for ip, d in CAPTURE)
        saved = (server.AUTO_HOSTS, list(server.HOSTS), server.discovery.discover, dict(server.DISCOVERED))
        try:
            server.AUTO_HOSTS = False
            server.discovery.discover = lambda secs=0: found
            v = server.run_discovery()
            self.assertEqual(v["added"], [])
            self.assertEqual(server.HOSTS, saved[1])
            self.assertFalse(any(a["configured"] for a in v["aps"]))
            self.assertEqual(v["missing"], [h for h in server.HOSTS if h not in {a["ip"] for a in found}])
        finally:
            server.AUTO_HOSTS, server.HOSTS[:], server.discovery.discover, disc = saved
            server.DISCOVERED.clear()
            server.DISCOVERED.update(disc)


if __name__ == "__main__":
    unittest.main()
