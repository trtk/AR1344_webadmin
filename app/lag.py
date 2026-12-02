"""Link aggregation (Linux bonding of eth0 + eth1) on a single AP, done over SSH.

The stock firmware has bonding.ko but its own LAG code only supports the WAN side, so the bond
is built by hand:
  - remove the CMS vlanctl interfaces of eth0/eth1 (eth0.0, eth1.1, ...) from br0 and delete them
  - enslave the raw eth0 + eth1 to bond0 and put bond0 into br0

Safety ("commit-confirm"): `apply` builds the bond in the background and REBOOTS the AP after
CONFIRM_SECS unless /tmp/kaon_bond.confirm appears. The app writes that file only after it can
reach the AP again over the new bond. Nothing is persistent until `persist` installs the script
as /etc/rc3.d/S99kaon_bond.
"""
import re

MODES = ["802.3ad", "balance-xor", "balance-rr", "active-backup"]
HASHES = ["layer2", "layer2+3", "layer3+4"]
LACP_RATES = ["slow", "fast"]
DEFAULT_CFG = {"mode": "802.3ad", "hash": "layer3+4", "lacp": "fast", "miimon": 100, "fcoff": True}

SCRIPT_PATH = "/tmp/kaon_bond.sh"
INIT_PATH = "/etc/init.d/kaon_bond.sh"
RC_LINK = "/etc/rc3.d/S99kaon_bond"
CONFIRM_FILE = "/tmp/kaon_bond.confirm"
LOG_FILE = "/tmp/kaon_bond.log"
CONFIRM_SECS = 180


def clean_cfg(c):
    c = {**DEFAULT_CFG, **(c or {})}
    if c["mode"] not in MODES or c["hash"] not in HASHES or c["lacp"] not in LACP_RATES:
        raise ValueError("invalid bond setting")
    c["miimon"] = max(10, min(1000, int(c["miimon"])))
    c["fcoff"] = bool(c["fcoff"])
    return c


def bond_script(cfg):
    """The script that runs ON the AP. Only fixed, validated values are interpolated."""
    c = clean_cfg(cfg)
    return f"""#!/bin/sh
# kaon-manager: eth0 + eth1 bond (installed by the Kaon AP manager web app)
MODE={c['mode']}; HASH={c['hash']}; LACP={c['lacp']}; MIIMON={c['miimon']}; FCOFF={1 if c['fcoff'] else 0}
CONFIRM={CONFIRM_FILE}; LOG={LOG_FILE}; WAIT={CONFIRM_SECS}
log() {{ echo "$(date +%H:%M:%S) $*" >> $LOG; logger -t kaon-bond "$*" 2>/dev/null; }}

setup() {{
  B=/sys/class/net/bond0/bonding
  if [ -f /proc/net/bonding/bond0 ] && grep -q "Slave Interface: eth0" /proc/net/bonding/bond0; then
    log "bond0 already active"; return 0
  fi
  grep -q '^bonding ' /proc/modules || insmod /lib/modules/$(uname -r)/kernel/drivers/net/bonding/bonding.ko max_bonds=2
  [ -d /sys/class/net/bond0 ] || echo +bond0 > /sys/class/net/bonding_masters
  ip link set bond0 down
  echo $MODE > $B/mode
  echo $MIIMON > $B/miimon
  [ "$MODE" = "802.3ad" ] && echo $LACP > $B/lacp_rate
  [ "$MODE" = "802.3ad" -o "$MODE" = "balance-xor" ] && echo $HASH > $B/xmit_hash_policy
  [ "$FCOFF" = "1" ] && fcctl disable >/dev/null 2>&1
  for v in $(ls /sys/class/net | grep -E '^eth[01][.]'); do
    brctl delif br0 $v 2>/dev/null
    vlanctl --if-delete $v >/dev/null 2>&1
    log "removed $v"
  done
  ip link set eth0 down; ip link set eth1 down
  echo +eth0 > $B/slaves; echo +eth1 > $B/slaves
  ip link set bond0 up
  brctl addif br0 bond0
  log "bond0 up: mode=$MODE hash=$HASH lacp=$LACP miimon=$MIIMON fcoff=$FCOFF"
}}

case "$1" in
  apply)       # test with automatic roll-back (reboot) unless confirmed
    rm -f $CONFIRM
    sleep 3    # let the SSH session that started us close first
    setup
    i=0
    while [ $i -lt $WAIT ]; do
      [ -f $CONFIRM ] && {{ log "confirmed - keeping the bond until reboot"; exit 0; }}
      sleep 5; i=$((i+5))
    done
    log "not confirmed within $WAIT s - rebooting to roll back"
    sync; reboot ;;
  start|boot)  # at boot (rc3.d): wait for CMS to build br0, then bond
    (
      n=0
      while ! brctl show br0 2>/dev/null | grep -q 'eth[01][.]'; do
        sleep 2; n=$((n+1)); [ $n -gt 90 ] && {{ log "br0 not ready - no bond"; exit 1; }}
      done
      sleep 10
      setup
    ) </dev/null >/dev/null 2>&1 &
    ;;
  *) echo "usage: $0 apply|start" ;;
esac
"""


def upload_and_apply_cmd(cfg):
    """Shell commands (run in the AP's interactive shell) that write the script and start it detached."""
    return (f"cat > {SCRIPT_PATH} <<'KAONBONDEOF'\n{bond_script(cfg)}KAONBONDEOF\n"
            f"chmod +x {SCRIPT_PATH}\n"
            f"echo \"$(date +%H:%M:%S) test requested\" >> {LOG_FILE}\n"
            f"start-stop-daemon -S -b -x /bin/sh -- {SCRIPT_PATH} apply "
            f"|| ( trap '' HUP; /bin/sh {SCRIPT_PATH} apply </dev/null >/dev/null 2>&1 & )\n"
            f"echo started\n")


CONFIRM_CMD = f"echo ok > {CONFIRM_FILE}; echo \"$(date +%H:%M:%S) confirmed by web app\" >> {LOG_FILE}; echo confirmed\n"

_RW = ("RO=$(awk '$2==\"/\"{print $4}' /proc/mounts | cut -d, -f1); "
       "[ \"$RO\" = ro ] && mount -o remount,rw /; ")
_RESTORE = "sync; [ \"$RO\" = ro ] && mount -o remount,ro /; "

PERSIST_CMD = (_RW + f"cp {SCRIPT_PATH} {INIT_PATH} && chmod +x {INIT_PATH} && ln -sf ../init.d/kaon_bond.sh {RC_LINK}; "
               + _RESTORE + f"[ -e {RC_LINK} ] && echo persisted || echo FAILED\n")

REMOVE_CMD = (_RW + f"rm -f {RC_LINK} {INIT_PATH}; " + _RESTORE
              + f"[ -e {RC_LINK} ] && echo FAILED || echo removed\n"
              + f"echo \"$(date +%H:%M:%S) removed, rebooting\" >> {LOG_FILE}\n")

STATUS_SCRIPT = f"""
echo "@@BOND"; if [ -f /proc/net/bonding/bond0 ]; then cat /proc/net/bonding/bond0; else echo none; fi
echo "@@BR"; brctl show br0
echo "@@ETH"; for e in eth0 eth1; do echo "$e $(cat /sys/class/net/$e/operstate 2>/dev/null) $(cat /sys/class/net/$e/speed 2>/dev/null)"; done
echo "@@PERSIST"; [ -e {RC_LINK} ] && echo yes || echo no
echo "@@CONFIRMED"; [ -f {CONFIRM_FILE} ] && echo yes || echo no
echo "@@UPLINK"; for i in wl0 wl1; do echo "$i ap=$(wlctl -i $i ap 2>/dev/null) bssid=$(wlctl -i $i bssid 2>/dev/null)"; done
echo "@@FC"; fcctl status 2>&1 | sed -n 1,2p
echo "@@LOG"; tail -15 {LOG_FILE} 2>/dev/null
"""


def _sections(text):
    out, cur = {}, None
    for line in text.splitlines():
        if line.startswith("@@"):
            cur = line[2:].strip()
            out[cur] = []
        elif cur:
            out[cur].append(line)
    return out


def parse_status(text):
    s = _sections(text)
    bond_txt = "\n".join(s.get("BOND", []))
    bond = None
    if bond_txt.strip() and bond_txt.strip() != "none":
        slaves = []
        for blk in re.split(r"\n(?=Slave Interface:)", bond_txt)[1:]:
            g = lambda rx: (re.search(rx, blk, re.M) or [None, None])[1]  # noqa: E731
            slaves.append({"name": g(r"Slave Interface:\s*(\S+)"), "mii": g(r"MII Status:\s*(\S+)"),
                           "speed": g(r"Speed:\s*(.+)"), "aggregator": g(r"Aggregator ID:\s*(\d+)"),
                           "partner": g(r"details partner lacp pdu:[\s\S]*?system mac address:\s*(\S+)")})
        g = lambda rx: (re.search(rx, bond_txt, re.M) or [None, None])[1]  # noqa: E731
        bond = {"mode": g(r"Bonding Mode:\s*(.+)"), "hash": g(r"Transmit Hash Policy:\s*(.+)"),
                "mii": g(r"^MII Status:\s*(\S+)"), "lacp_rate": g(r"LACP rate:\s*(\S+)"),
                "active_aggregator": g(r"Active Aggregator Info:\s*\n\s*Aggregator ID:\s*(\d+)"),
                "partner_mac": g(r"Partner Mac Address:\s*(\S+)"), "slaves": slaves}
    eth = {}
    for line in s.get("ETH", []):
        f = line.split()
        if f:
            eth[f[0]] = {"state": f[1] if len(f) > 1 else None, "speed": f[2] if len(f) > 2 else None}
    uplink = []
    for line in s.get("UPLINK", []):
        m = re.match(r"(\S+) ap=(\S*) bssid=(\S*)", line)
        if m and m.group(2) == "0" and m.group(3) and m.group(3) != "00:00:00:00:00:00":
            uplink.append({"iface": m.group(1), "bssid": m.group(3)})
    br = [ln.split()[-1] for ln in s.get("BR", [])[1:] if ln.split()]
    warnings = []
    if bond:
        ups = [x for x in bond["slaves"] if (x["mii"] or "").lower() == "up"]
        if len(ups) < 2:
            warnings.append("only one link is up in the bond – is the second cable connected?")
        if "802.3ad" in (bond["mode"] or "") and (bond["partner_mac"] in (None, "00:00:00:00:00:00")):
            warnings.append("no LACP partner – configure an LACP (802.3ad) group on the switch ports")
        aggs = {x["aggregator"] for x in ups if x["aggregator"]}
        if len(aggs) > 1:
            warnings.append("links are in different aggregators – the two switch ports are not in the same LAG")
    if uplink:
        warnings.append("this AP has a WIRELESS mesh uplink – bonding its Ethernet ports to a switch can create a loop. "
                        "Use link aggregation on the AP that is wired to the router (usually the master).")
    return {"bond": bond, "eth": eth, "bridge": br, "persistent": (s.get("PERSIST") or ["no"])[0].strip() == "yes",
            "confirmed": (s.get("CONFIRMED") or ["no"])[0].strip() == "yes", "wireless_uplink": uplink,
            "flowcache": "\n".join(s.get("FC", [])).strip(), "log": s.get("LOG", []), "warnings": warnings}
