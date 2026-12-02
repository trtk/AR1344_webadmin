"""Optional VLAN per extra SSID, applied on every AP over SSH.

The stock firmware puts all SSIDs into br0. For an extra SSID with a VLAN ID we:
  - create a bridge  brv<VID>
  - move the SSID's interface (e.g. wl0.2) from br0 into brv<VID>
  - for every *trunk* member of br0 (wired uplink eth*/bond*, mesh backhaul wds* and the
    uplink STA interface wlX of a wireless slave) create an 802.1Q sub-interface v<VID>-<trunk>
    (e.g. v20-eth0.0; never named like an SSID interface such as wl0.2) and put it into brv<VID>
So the SSID's traffic leaves the AP tagged with VID on the uplink and on the mesh backhaul,
while the AP's own management stays untagged in br0.

The stock CMS re-adds interfaces to br0 whenever Wi-Fi restarts, so the script runs as a small
loop (every 5 s) that keeps this state. Only BusyBox tools that exist on the AP are used
(no head/tr/readlink/basename/wc/sort/lsmod there).
"""
import re

SCRIPT_PATH = "/tmp/kaon_vlan.sh"
CONF = "/tmp/kaon_vlan.conf"
PCONF = "/data/kaon_vlan.conf"            # persistent copy (data partition)
INIT_PATH = "/etc/init.d/kaon_vlan.sh"
RC_LINK = "/etc/rc3.d/S98kaon_vlan"
PID = "/tmp/kaon_vlan.pid"
LOG = "/tmp/kaon_vlan.log"


def clean_map(m):
    """{"0/1": 20, "1/2": None, ...} -> validated {iface: vid} for the slots that have a VLAN."""
    out = {}
    for key, vid in (m or {}).items():
        if vid in (None, "", 0, "0"):
            continue
        r, sl = (int(x) for x in str(key).split("/"))
        if (r, sl) not in ((0, 1), (0, 2), (1, 1), (1, 2)):
            raise ValueError(f"bad slot {key}")
        vid = int(vid)
        if not 1 <= vid <= 4094:
            raise ValueError(f"VLAN ID must be 1–4094 (got {vid})")
        out[f"wl{r}.{sl + 1}"] = vid
    return out


def conf_text(ifmap):
    return "".join(f"{i} {v}\n" for i, v in sorted(ifmap.items()))


AGENT = r"""#!/bin/sh
# kaon-manager: VLAN per extra SSID (installed by the Kaon AP manager web app)
CONF=@CONF@; PCONF=@PCONF@; PID=@PID@; LOG=@LOG@
log() { echo "$(date +%H:%M:%S) $*" >> $LOG; logger -t kaon-vlan "$*" 2>/dev/null; }
N=/sys/class/net

is_trunk() {   # uplink / backhaul members of br0 that must carry the tagged VLANs
  case "$1" in
    v[0-9]*-*) return 1 ;;                    # our own VLAN sub-interfaces
    eth*|bond*|wds*) return 0 ;;
    wl[0-9]) [ "$(wlctl -i $1 ap 2>/dev/null)" = "0" ] && return 0 ;;   # uplink STA of a wireless slave
  esac
  return 1
}

is_ssid() { echo "$1" | grep -qE '^wl[0-9][.][0-9]$'; }
bridge_of() { for b in $(ls $N | grep -E '^(br0|brv[0-9]+)$'); do [ -e $N/$b/brif/$1 ] && { echo $b; return; }; done; }
wanted_vid() { grep -E "^$1 " $CONF 2>/dev/null | sed -n '1s/^[^ ]* //p'; }
stop_agent() { [ -f $PID ] && kill $(cat $PID) 2>/dev/null; rm -f $PID; }

cleanup_stale() {
  for b in $(ls $N | grep -E '^brv[0-9]+$'); do
    vid=${b#brv}
    for m in $(ls $N/$b/brif 2>/dev/null); do
      if is_ssid $m; then
        w=$(wanted_vid $m)
        if [ "$w" != "$vid" ]; then
          brctl delif $b $m; [ -z "$w" ] && brctl addif br0 $m; log "$m left $b"
        fi
      fi
    done
    if ! grep -qE " $vid\$" $CONF 2>/dev/null; then
      for m in $(ls $N/$b/brif 2>/dev/null); do
        brctl delif $b $m
        case "$m" in v$vid-*) ip link del $m 2>/dev/null ;; esac
      done
      for v in $(ls $N | grep -E "^v$vid-"); do ip link del $v 2>/dev/null; done
      ip link set $b down; brctl delbr $b; log "removed $b"
    fi
  done
}

apply_once() {
  [ -f $CONF ] || return
  cleanup_stale
  while read ifc vid; do
    [ -n "$vid" ] || continue
    is_ssid $ifc || continue
    br=brv$vid
    if [ ! -d $N/$br ]; then
      brctl addbr $br && brctl stp $br off; brctl setfd $br 0 2>/dev/null; ip link set $br up; log "created $br"
    fi
    if [ -d $N/$ifc ] && [ ! -e $N/$br/brif/$ifc ]; then
      cur=$(bridge_of $ifc); [ -n "$cur" ] && brctl delif $cur $ifc
      brctl addif $br $ifc && log "$ifc -> $br (VLAN $vid)"
    fi
    for t in $(ls $N/br0/brif 2>/dev/null); do
      is_trunk $t || continue
      v=v$vid-$t
      if [ ! -d $N/$v ]; then
        ip link add link $t name $v type vlan id $vid && ip link set $v up && log "created $v"
      fi
      [ -d $N/$v ] && [ ! -e $N/$br/brif/$v ] && brctl addif $br $v
    done
  done < $CONF
}

case "$1" in
  run)    echo $$ > $PID; log "agent running"
          while true; do apply_once; sleep 5; done ;;
  once)   apply_once ;;
  stop)   stop_agent ;;
  clear)  stop_agent; echo -n > $CONF; cleanup_stale; log "all VLANs removed" ;;
  start)  [ -s $PCONF ] || exit 0          # at boot (rc3.d)
          ( n=0; while [ ! -d $N/br0 ]; do sleep 2; n=$((n+1)); [ $n -gt 90 ] && exit 1; done
            sleep 20; cp $PCONF $CONF; exec $0 run ) </dev/null >/dev/null 2>&1 & ;;
  *) echo "usage: $0 run|once|stop|clear|start" ;;
esac
"""


def agent_script():
    return (AGENT.replace("@CONF@", CONF).replace("@PCONF@", PCONF)
            .replace("@PID@", PID).replace("@LOG@", LOG))


def apply_cmd(ifmap):
    """Upload agent + config, restart the agent detached. Works for an empty map too (= remove VLANs)."""
    conf = conf_text(ifmap)
    return (f"cat > {SCRIPT_PATH} <<'KAONVLANEOF'\n{agent_script()}KAONVLANEOF\n"
            f"chmod +x {SCRIPT_PATH}\n"
            f"cat > {CONF} <<'KAONVLANEOF'\n{conf}KAONVLANEOF\n"
            f"/bin/sh {SCRIPT_PATH} stop\n"
            + ("" if ifmap else f"/bin/sh {SCRIPT_PATH} clear\n")
            + (f"start-stop-daemon -S -b -x /bin/sh -- {SCRIPT_PATH} run "
               f"|| ( trap '' HUP; /bin/sh {SCRIPT_PATH} run </dev/null >/dev/null 2>&1 & )\n" if ifmap else "")
            + "echo applied\n")


_RW = ("RO=$(awk '$2==\"/\"{print $4}' /proc/mounts | cut -d, -f1); "
       "[ \"$RO\" = ro ] && mount -o remount,rw /; ")
_RESTORE = "sync; [ \"$RO\" = ro ] && mount -o remount,ro /; "


def persist_cmd(ifmap):
    if not ifmap:   # nothing configured -> remove the boot hook and the saved config
        return (_RW + f"rm -f {RC_LINK} {INIT_PATH}; " + _RESTORE + f"rm -f {PCONF}; echo persisted\n")
    return (f"cp {CONF} {PCONF}; " + _RW
            + f"cp {SCRIPT_PATH} {INIT_PATH} && chmod +x {INIT_PATH} && ln -sf ../init.d/kaon_vlan.sh {RC_LINK}; "
            + _RESTORE + f"[ -e {RC_LINK} ] && [ -s {PCONF} ] && echo persisted || echo FAILED\n")


STATUS_SCRIPT = f"""
echo "@@VLANSUP"; [ -d /proc/net/vlan ] && echo yes || echo no
echo "@@RUN"; if [ -f {PID} ] && kill -0 $(cat {PID}) 2>/dev/null; then echo yes; else echo no; fi
echo "@@PERSIST"; [ -e {RC_LINK} ] && [ -s {PCONF} ] && echo yes || echo no
echo "@@CONF"; cat {CONF} 2>/dev/null
echo "@@BR"; for b in $(ls /sys/class/net | grep -E '^(br0|brv[0-9]+)$'); do echo "$b $(ls /sys/class/net/$b/brif | sed -n 'H;${{x;s/\\n/ /g;p}}')"; done
echo "@@LOG"; tail -12 {LOG} 2>/dev/null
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


def parse_status(text, want=None):
    """want: {iface: vid} expected on this AP -> adds per-iface check results."""
    s = _sections(text)
    bridges = {}
    for line in s.get("BR", []):
        f = line.split()
        if f:
            bridges[f[0]] = f[1:]
    conf = {}
    for line in s.get("CONF", []):
        f = line.split()
        if len(f) == 2:
            conf[f[0]] = int(f[1])
    checks = []
    for ifc, vid in sorted((want or {}).items()):
        members = bridges.get(f"brv{vid}", [])
        trunks = [m for m in members if m.startswith(f"v{vid}-")]
        checks.append({"iface": ifc, "vid": vid, "in_bridge": ifc in members, "trunks": trunks,
                       "ok": ifc in members and bool(trunks)})
    leaks = [i for i in (want or {}) if i in bridges.get("br0", [])]
    return {"supported": (s.get("VLANSUP") or ["no"])[0].strip() == "yes",
            "running": (s.get("RUN") or ["no"])[0].strip() == "yes",
            "persistent": (s.get("PERSIST") or ["no"])[0].strip() == "yes",
            "conf": conf, "bridges": bridges, "checks": checks, "leaks": leaks, "log": s.get("LOG", [])}
