"""Find Kaon APs on the local network from their own multicast announcements.

Every AP sends SSDP-style messages ("KaonMedia-Starter", the "Garden" mesh protocol) to
239.255.255.250 on UDP port 1933 (not the usual SSDP port 1900), a burst about every 20 s:

  NOTIFY * HTTP/1.1
  Location:http://192.168.1.12:5533/dyndev-RSS/uuid:743aef00-0003-743a-ef00-000300f08930
  NT:urn:com-kaonmedia:service:Garden-CfgSlave:1          <- Garden-CfgMaster:1 on the mesh master
  Server:KaonMedia-Starter/2.2b78p13 UPnP/1.0 RSS/1.1
  USN:uuid:743aef00-0003-...::urn:com-kaonmedia:service:Garden-CfgSlave:1
  SEQ: 30018/17413 AutoMstr/1 ConMstr/uuid:743aef00-0003  <- slave: key of the mesh it belongs to
  (master only) M_Key: uuid:743aef00-0003   SEQ: ... ConSlvNo/3   SList: 0111 0114 0113

- The first 12 hex digits of the uuid are the AP's MAC address.
- SList lists the master's slaves as "01" + the last octet of their IP in hex (0x11 = .17).

The APs also answer an M-SEARCH to that group/port (as the master's own search for its slaves)
within ~0.1 s with a unicast "HTTP/1.1 200 OK" carrying the same headers. So a scan sends a few
searches and listens a few seconds; if nothing answers, it keeps listening for the announcements
for up to one burst cycle.
Only the standard library is used. Nothing here reads the environment, so the Android app
can use it before the server is configured.
"""
import ipaddress
import re
import socket
import struct
import sys
import threading
import time

GROUP = "239.255.255.250"
PORT = 1933
SEARCH_TARGETS = ("urn:com-kaonmedia:service:Garden-App:1", "upnp:rootdevice")
DEFAULT_SECONDS = 5        # searches are answered at once
PASSIVE_SECONDS = 25       # if not: one announcement cycle (~20 s) and some margin
SEARCH_AT = (0, 1, 2.5)    # seconds into the scan; repeated for lossy Wi-Fi

# Optional callables run around a scan. The Android app sets them to hold a Wi-Fi multicast lock
# (Android drops multicast packets otherwise).
HOOKS = {"before": None, "after": None}

_scan_lock = threading.Lock()   # only one socket can listen on port 1933 at a time
_UUID_RX = re.compile(r"uuid:([0-9a-f]{8})-([0-9a-f]{4})", re.I)


def _headers(text):
    lines = text.replace("\r\n", "\n").split("\n")
    out = {}
    for line in lines[1:]:
        k, sep, v = line.partition(":")
        if sep and k.strip():
            out.setdefault(k.strip().lower(), v.strip())
    return lines[0].strip(), out


def _token(seq, name):
    """'AutoMstr/1 ConMstr/uuid:743aef00-0003' -> value of name, or None."""
    m = re.search(r"(?:^|\s)" + re.escape(name) + r"/(\S+)", seq or "")
    return m.group(1) if m else None


def _mac_from_uuid(s):
    m = _UUID_RX.search(s or "")
    if not m:
        return None
    h = (m.group(1) + m.group(2)).lower()
    return ":".join(h[i:i + 2] for i in range(0, 12, 2))


def _mesh_key(s):
    m = _UUID_RX.search(s or "")
    return f"{m.group(1)}-{m.group(2)}".lower() if m else None


def parse_message(data, src_ip):
    """One UDP datagram -> dict describing the announcing Kaon AP, or None if it isn't one."""
    try:
        text = data.decode("utf-8", "replace")
    except Exception:
        return None
    start, h = _headers(text)
    if start.upper().startswith("M-SEARCH"):
        return None          # a search (from the master or from us), not an announcement
    kind_src = " ".join(h.get(k, "") for k in ("nt", "st", "usn"))
    if "com-kaonmedia" not in kind_src.lower() and "kaonmedia" not in h.get("server", "").lower():
        return None
    if h.get("nts", "").lower() == "ssdp:byebye":
        return {"ip": src_ip, "bye": True}
    ip = src_ip
    m = re.match(r"https?://([0-9.]+)(?::\d+)?/", h.get("location", ""))
    if m:
        try:
            ip = str(ipaddress.IPv4Address(m.group(1)))
        except ValueError:
            pass
    kind = None
    m = re.search(r"service:Garden-([A-Za-z]+):", kind_src)
    if m:
        kind = m.group(1)         # App | CfgMaster | CfgSlave
    seq = h.get("seq", "")
    slaves = None
    if "slist" in h:
        slaves = [int(t[2:], 16) for t in h["slist"].split() if re.fullmatch(r"01[0-9a-fA-F]{2}", t)]
    return {
        "ip": ip,
        "mac": _mac_from_uuid(h.get("usn") or h.get("location")),
        "kind": kind,
        "server": h.get("server"),
        "auto_master": _token(seq, "AutoMstr"),
        "member_of": _mesh_key(_token(seq, "ConMstr")),
        "mesh_key": _mesh_key(h.get("m_key")),
        "slave_count": _token(seq, "ConSlvNo"),
        "slave_octets": slaves,
    }


def merge(messages):
    """Combine parsed messages into one record per AP (by IP), sorted by IP."""
    aps = {}
    for msg in messages:
        if not msg or msg.get("bye"):
            continue
        ap = aps.setdefault(msg["ip"], {"ip": msg["ip"], "mac": None, "role": None, "mesh": None,
                                        "firmware": None, "slaves": None, "messages": 0})
        ap["messages"] += 1
        ap["mac"] = ap["mac"] or msg["mac"]
        if msg.get("server") and not ap["firmware"]:
            m = re.search(r"KaonMedia-Starter/(\S+)", msg["server"])
            ap["firmware"] = m.group(1) if m else msg["server"]
        if msg["kind"] == "CfgMaster" or msg.get("slave_count") or msg.get("mesh_key"):
            ap["role"] = "master"
        elif (msg["kind"] == "CfgSlave" or msg.get("member_of")) and ap["role"] != "master":
            ap["role"] = "slave"
        ap["mesh"] = ap["mesh"] or msg.get("mesh_key") or msg.get("member_of")
        if msg.get("slave_octets") is not None:
            prefix = msg["ip"].rsplit(".", 1)[0]
            ap["slaves"] = [f"{prefix}.{o}" for o in msg["slave_octets"]]
    # APs the master lists as its slaves belong to its mesh, even if they don't say so themselves
    for m in [a for a in aps.values() if a["role"] == "master" and a["slaves"]]:
        for ip in m["slaves"]:
            if ip in aps:
                aps[ip]["role"] = aps[ip]["role"] or "slave"
                aps[ip]["mesh"] = aps[ip]["mesh"] or m["mesh"]
    return sorted(aps.values(), key=lambda a: ipaddress.IPv4Address(a["ip"]))


def _join_group(sock):
    """Join the multicast group on every interface where possible (Linux), else on the default one."""
    joined = False
    if sys.platform.startswith("linux") and hasattr(socket, "if_nameindex"):
        for idx, _name in socket.if_nameindex():
            mreqn = struct.pack("4s4si", socket.inet_aton(GROUP), socket.inet_aton("0.0.0.0"), idx)
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreqn)
                joined = True
            except OSError:
                pass
    if not joined:
        mreq = struct.pack("4s4s", socket.inet_aton(GROUP), socket.inet_aton("0.0.0.0"))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)


def _search(sock):
    for st in SEARCH_TARGETS:
        msg = (f"M-SEARCH * HTTP/1.1\r\nHOST:{GROUP}:{PORT}\r\nST:{st}\r\n"
               f'Man:"ssdp:discover"\r\nMX:3\r\n\r\n').encode()
        try:
            sock.sendto(msg, (GROUP, PORT))
        except OSError:
            pass


def discover(seconds=DEFAULT_SECONDS, search=True, port=PORT, extend_to=PASSIVE_SECONDS):
    """Search and listen for `seconds`; if nothing was found by then, keep listening up to
    `extend_to` seconds in total. Returns the APs found (see merge()). Raises OSError if the
    port can't be opened. Concurrent calls wait for each other."""
    seconds = max(0.5, min(120.0, float(seconds)))
    extend_to = max(seconds, min(120.0, float(extend_to or 0)))
    with _scan_lock:
        if HOOKS["before"]:
            HOOKS["before"]()
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if hasattr(socket, "SO_REUSEPORT"):
                    try:
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                    except OSError:
                        pass
                sock.bind(("", port))
                try:
                    _join_group(sock)
                except OSError as e:
                    print(f"discovery: could not join {GROUP}: {e}", file=sys.stderr)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
                messages = []
                t0 = time.time()
                end, final = t0 + seconds, t0 + extend_to
                searches = [t0 + t for t in SEARCH_AT] if search else []
                while True:
                    now = time.time()
                    if now >= end:
                        if messages or end >= final:
                            break
                        end = final              # nothing answered: wait for the announcements
                        if search:
                            searches = [now + 8.0]
                    if searches and now >= searches[0]:
                        searches.pop(0)
                        _search(sock)
                        if not searches and end == final:
                            searches = [now + 8.0]
                        continue
                    wake = min([end] + searches[:1])
                    sock.settimeout(max(0.05, wake - now))
                    try:
                        data, (src, _sport) = sock.recvfrom(4096)
                    except socket.timeout:
                        continue
                    except OSError:
                        continue      # e.g. Windows ICMP "port unreachable" on a UDP socket
                    msg = parse_message(data, src)
                    if msg:
                        messages.append(msg)
                return merge(messages)
            finally:
                sock.close()
        finally:
            if HOOKS["after"]:
                try:
                    HOOKS["after"]()
                except Exception:
                    pass


if __name__ == "__main__":       # python app/discovery.py [seconds]
    import json
    print(json.dumps(discover(float(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_SECONDS), indent=1))
