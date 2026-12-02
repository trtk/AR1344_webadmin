"""SSH access to the APs.

dropbear on the AP lands in the Broadcom CMS CLI, not in a Linux shell, so a plain
`exec_command` doesn't work. Instead we open an interactive session, send the escape
(default: `echo ; exec /bin/sh -i`), quiet the shell (no echo, no prompts), and run a
script between two markers. Every script used by this app only reads state.
"""
import os
import re
import threading
import time

try:
    import paramiko
except ImportError:  # pragma: no cover
    paramiko = None

ESCAPE = os.environ.get("SSH_SHELL_ESCAPE", "echo ; exec /bin/sh -i")
_locks = {}
_locks_guard = threading.Lock()


def _lock(host):
    with _locks_guard:
        return _locks.setdefault(host, threading.Lock())


def _read_until(chan, pattern, timeout):
    """Read from chan until regex `pattern` matches the collected text (or timeout)."""
    buf = ""
    end = time.time() + timeout
    rx = re.compile(pattern, re.S)
    while time.time() < end:
        if chan.recv_ready():
            buf += chan.recv(65536).decode("utf-8", "replace")
            if rx.search(buf):
                return buf, True
        elif chan.exit_status_ready():
            break
        else:
            time.sleep(0.05)
    return buf, False


def run_in_shell(chan, script, timeout=40):
    """Drive an interactive channel: escape to /bin/sh, then run `script` between markers.
    `chan` needs send(), recv(), recv_ready(), exit_status_ready() (paramiko Channel API)."""
    transcript, _ = _read_until(chan, r"[>#$]\s*$", 6)          # CLI banner / prompt
    chan.send(ESCAPE + "\n")
    t, _ = _read_until(chan, r"[#$]\s*$", 6)                     # sh prompt
    transcript += t
    chan.send("stty -echo 2>/dev/null; PS1=''; PS2=''; export PS1 PS2\n")
    time.sleep(0.4)
    if chan.recv_ready():
        transcript += chan.recv(65536).decode("utf-8", "replace")
    # markers are split in the command so an echoed command line can't match them
    chan.send("echo '@@BE''GIN@@'\n" + script.strip() + "\necho '@@E''ND@@'\n")
    out, ok = _read_until(chan, r"@@END@@", timeout)
    transcript += out
    m = re.search(r"@@BEGIN@@\r?\n(.*?)@@END@@", out, re.S)
    if not m:
        return False, "Could not get a shell. Session transcript:\n" + transcript[-3000:]
    return True, m.group(1).replace("\r\n", "\n")


def run_script(host, user, password, script, port=22, timeout=10):
    if paramiko is None:
        return False, "paramiko not installed"
    with _lock(host):
        cli = paramiko.SSHClient()
        cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            cli.connect(host, port=port, username=user, password=password, timeout=timeout,
                        allow_agent=False, look_for_keys=False, banner_timeout=timeout, auth_timeout=timeout)
            chan = cli.invoke_shell(term="vt100", width=250, height=50)
            try:
                return run_in_shell(chan, script)
            finally:
                try:
                    chan.send("exit\n")
                except Exception:
                    pass
                chan.close()
        except Exception as ex:
            return False, f"SSH to {host} failed: {ex}"
        finally:
            cli.close()


DIAG_SCRIPT = r"""
echo "### uptime"; uptime
echo "### ethernet"; for e in eth0 eth1; do echo "$e state=$(cat /sys/class/net/$e/operstate 2>/dev/null) speed=$(cat /sys/class/net/$e/speed 2>/dev/null)"; done
echo "### bridge"; brctl show
echo "### bond"; if [ -f /proc/net/bonding/bond0 ]; then cat /proc/net/bonding/bond0; else echo "no bond0"; fi
echo "### wifi"
for i in wl0 wl0.1 wl0.2 wl0.3 wl1 wl1.1 wl1.2 wl1.3; do
  if [ -d /sys/class/net/$i ]; then echo "$i bss=$(wlctl -i $i bss 2>/dev/null) ap=$(wlctl -i $i ap 2>/dev/null) ssid=$(wlctl -i $i ssid 2>/dev/null | sed 's/Current SSID: //') clients=$(wlctl -i $i assoclist 2>/dev/null | grep -c assoclist)"; fi
done
echo "### uplink"; for i in wl0 wl1; do echo "-- $i"; wlctl -i $i status 2>/dev/null | sed -n 1,4p; done
"""

CLIENTS_SCRIPT = r"""
for i in wl0 wl0.1 wl0.2 wl0.3 wl1 wl1.1 wl1.2 wl1.3; do
  [ -d /sys/class/net/$i ] || continue
  [ "$(wlctl -i $i bss 2>/dev/null)" = "up" ] || continue
  echo "@@IF $i $(wlctl -i $i ap 2>/dev/null) $(wlctl -i $i ssid 2>/dev/null | sed -e 's/^Current SSID: "//' -e 's/"$//')"
  for m in $(wlctl -i $i assoclist 2>/dev/null | awk '{print $2}'); do
    echo "@@STA $i $m"
    wlctl -i $i sta_info $m 2>/dev/null
  done
done
echo "@@ARP"; cat /proc/net/arp
"""


def _num(rx, text, cast=int):
    m = re.search(rx, text, re.I | re.M)
    if not m:
        return None
    try:
        return cast(m.group(1))
    except ValueError:
        return None


def parse_clients(text):
    """Parse CLIENTS_SCRIPT output -> list of client dicts."""
    ifs, clients, arp = {}, [], {}
    blocks = re.split(r"^(?=@@)", text, flags=re.M)
    for b in blocks:
        head, _, rest = b.partition("\n")
        if head.startswith("@@IF "):
            parts = head.split(" ", 3)
            if len(parts) >= 3:
                ifs[parts[1]] = {"ap": parts[2].strip() == "1", "ssid": parts[3].strip() if len(parts) > 3 else ""}
        elif head.startswith("@@STA "):
            _, iface, mac = head.split()[:3]
            info = ifs.get(iface, {})
            tx_rate = _num(r"rate of last tx pkt:\s*(\d+)", rest)
            rx_rate = _num(r"rate of last rx pkt:\s*(\d+)", rest)
            clients.append({
                "iface": iface,
                "band": "5 GHz" if iface.startswith("wl0") else "2.4 GHz",
                "ssid": info.get("ssid", ""),
                "role": "client" if info.get("ap", True) else "uplink",
                "mac": mac.lower(),
                "rssi": _num(r"smoothed rssi:\s*(-?\d+)", rest),
                "tx_rate_mbps": round(tx_rate / 1000) if tx_rate else None,
                "rx_rate_mbps": round(rx_rate / 1000) if rx_rate else None,
                "connected_s": _num(r"in network\s+(\d+)\s+seconds", rest),
                "idle_s": _num(r"idle\s+(\d+)\s+seconds", rest),
                "tx_bytes": _num(r"tx (?:total|data) bytes:\s*(\d+)", rest),
                "rx_bytes": _num(r"rx (?:data|ucast) bytes:\s*(\d+)", rest),
                "bw_mhz": _num(r"link bandwidth\s*=\s*(\d+)", rest),
            })
        elif head.startswith("@@ARP"):
            for line in rest.splitlines()[1:]:
                f = line.split()
                if len(f) >= 4 and re.fullmatch(r"[0-9a-fA-F:]{17}", f[3]) and f[3] != "00:00:00:00:00:00":
                    arp[f[3].lower()] = f[0]
    for c in clients:
        c["ip"] = arp.get(c["mac"])
    return clients
