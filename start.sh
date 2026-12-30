#!/bin/bash
# bash start.sh               run the HMI on this Mac
# bash start.sh --on-plc      run it on the PLC, and open it from anything on the same network
# bash start.sh --web         the same, and also open it to the internet behind a password
# bash start.sh --web-address panel.example.com    once: give it a permanent address on your Cloudflare domain
# bash start.sh --install     run all of it on the PLC by itself, without a computer, also after a power cut
# bash start.sh --uninstall   undo that
# bash start.sh --stop-plc    stop the one on the PLC (an installed one stays off until --install)
# bash start.sh --sim         no PLC: try things out, or name things at home
#
# Another PLC address goes last, for example: bash start.sh --on-plc 192.168.1.30
cd "$(dirname "$0")" || exit 1

command -v python3 >/dev/null && python3 -c 'pass' 2>/dev/null || {
  echo "Python 3 is missing. Run: xcode-select --install"; exit 1; }

MODE=mac
WEBPW=
CF=
case "$1" in
  --sim) shift; exec python3 hmi.py --sim "$@" ;;
  --on-plc) MODE=plc; shift ;;
  --web|--web-address) [ "$1" = --web ] && MODE=plc || MODE=address; shift
    for CF in "$(command -v cloudflared)" "$HOME/.homebrew/bin/cloudflared" /opt/homebrew/bin/cloudflared /usr/local/bin/cloudflared none; do
      [ -x "$CF" ] && break
    done
    [ "$CF" = none ] && { echo "One program is missing. Run: brew install cloudflared"; exit 1; }
    ;;
  --install) MODE=install; shift
    [ -f "$HOME/.plc-hmi/tunnel.yml" ] || { echo "It needs the permanent address first: bash start.sh --web-address panel.example.com"; exit 1; }
    ;;
  --uninstall) MODE=uninstall; shift ;;
  --stop-plc) MODE=stop; shift ;;
  -*) sed -n '2,11p' "$0"; exit 1 ;;
esac
TUNNEL="$HOME/.plc-hmi/tunnel.yml"

if [ "$MODE" = address ]; then
  NAME="$1"
  case "$NAME" in ""|*[!A-Za-z0-9.-]*) echo "Give the address too, for example: bash start.sh --web-address panel.example.com"; exit 1 ;; *.*.*) ;; *) echo "Use a name in front of your domain, for example panel.example.com"; exit 1 ;; esac
  mkdir -p "$HOME/.plc-hmi"
  CRED="$HOME/.plc-hmi/tunnel.json"
  if [ ! -f "$HOME/.cloudflared/cert.pem" ]; then
    echo "Your browser opens now. Log in to Cloudflare and pick your domain."
    "$CF" tunnel login || exit 1
  fi
  [ -f "$CRED" ] || "$CF" tunnel create --credentials-file "$CRED" plc-hmi || exit 1
  ID=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["TunnelID"])' "$CRED") || exit 1
  "$CF" tunnel route dns "$ID" "$NAME" || exit 1
  python3 -c 'import json,sys; t,c,n=sys.argv[1:]; print("# https://"+n); print("tunnel: "+t); print("credentials-file: "+json.dumps(c))' "$ID" "$CRED" "$NAME" > "$TUNNEL"
  echo "Done. From now on, bash start.sh --web opens it at https://$NAME"
  exit 0
fi
IP="${1:-192.168.1.10}"
[ $# -gt 0 ] && shift
WEB="http://$IP:8152"
MINE="$HOME/.plc-hmi/settings.json"

port_open() { python3 - "$IP" "$1" <<'E' 2>/dev/null
import socket, sys
socket.create_connection((sys.argv[1], int(sys.argv[2])), 2).close()
E
}
# hmi_at <address> [mode]: does this HMI answer there?
hmi_at() { python3 - "$1" "$2" <<'E' 2>/dev/null
import json, sys, urllib.request
web = urllib.request.build_opener(urllib.request.ProxyHandler({}))
d = json.load(web.open("http://%s:8152/alive" % sys.argv[1], timeout=2))
sys.exit(0 if d["app"] == "plc-hmi" and sys.argv[2] in ("", d["mode"]) else 1)
E
}

if ! port_open 22 && ! port_open 41100; then
  echo "Nothing answers at $IP."
  echo "  1. PLC powered, and this Mac on the same network: its Wi-Fi, or a cable to the same switch."
  echo "  2. On a cable: System Settings > Network > your Ethernet adapter > Details > TCP/IP"
  echo "     Configure IPv4: Manually    IP: 192.168.1.100    Subnet: 255.255.255.0    Router: blank"
  echo "  3. Another PLC address: bash start.sh <PLC-IP>"
  exit 1
fi

if [ "$MODE" = mac ]; then
  if hmi_at "$IP" plc; then
    echo "The HMI is already running on the PLC. Open $WEB"
    echo "Two at once would fight over the outputs. To run it on this Mac instead, first stop that one:"
    echo "  bash start.sh --stop-plc $IP"
    exit 1
  fi
  command -v caffeinate >/dev/null && caffeinate -i -w $$ &      # a sleeping Mac cannot switch anything off
  exec python3 hmi.py --ip "$IP" "$@"
fi

# ------------------------------------------------------------ on the PLC

DIR=/opt/plcnext/plc-hmi
PY=./python/bin/python3.13

if [ "$MODE" = plc ] && hmi_at 127.0.0.1 computer; then
  echo "The HMI is still running on this Mac. Quit it first: Ctrl-C in its Terminal window."
  exit 1
fi

if [ "$MODE" = install ]; then
  echo "This saves the PLC password and the key of your web address on the PLC, readable by its admin user only."
  echo "Without the password it could not start by itself after a power cut."
  echo
fi
if [ -n "$CF" ] || [ "$MODE" = install ]; then
  echo "Choose the admin password for the web page. It is all anyone on the internet needs to switch everything,
  so take a long one that you use nowhere else, such as four random words. At least 12 characters."
  echo "Do not reuse the PLC password."
  echo "Or press Enter to keep the one from last time."
  printf "Admin password for the web page (not shown while you type): "; read -rs WEBPW; echo
  if [ -z "$WEBPW" ]; then WEBPW=keep; else
    printf "Again: "; read -rs AGAIN; echo
    [ "$WEBPW" = "$AGAIN" ] || { echo "Those two were different. Run it again."; exit 1; }
    [ ${#WEBPW} -ge 12 ] || { echo "That is shorter than 12 characters. Run it again."; exit 1; }
  fi
fi
printf "PLC password for admin (not shown while you type): "
read -rs PLCHMI_PW; echo
[ -n "$WEBPW" ] && [ "$WEBPW" = "$PLCHMI_PW" ] && { echo "The web page needs a password of its own. Run it again."; exit 1; }
WORK=$(mktemp -d /tmp/plchmi.XXXXXX) || exit 1
WATCHER=
trap '[ -n "$WATCHER" ] && kill $WATCHER 2>/dev/null; [ -n "$RUNNING" ] && { echo; echo "Stopping the HMI on the PLC..."; stop_it; }
      ssh -o ControlPath="$WORK/s" -O exit "admin@$IP" 2>/dev/null; rm -rf "$WORK"' EXIT
printf '#!/bin/sh\nprintf "%%s\\n" "$PLCHMI_PW"\n' > "$WORK/ask"
chmod 700 "$WORK/ask"
export PLCHMI_PW SSH_ASKPASS="$WORK/ask" SSH_ASKPASS_REQUIRE=force DISPLAY="${DISPLAY:-none}"
SSH="ssh -o ControlMaster=auto -o ControlPath=$WORK/s -o ControlPersist=120 -o ConnectTimeout=8
     -o ServerAliveInterval=5 -o ServerAliveCountMax=3
     -o StrictHostKeyChecking=accept-new -o NumberOfPasswordPrompts=1 $PLC_SSH_EXTRA admin@$IP"
plc() { $SSH "$@" </dev/null; }
stop_it() { plc "cd $DIR 2>/dev/null && [ -f hmi.py ] || exit 0; P=$PY; \$P -c pass 2>/dev/null || P=python3; \$P hmi.py --stop 2>/dev/null"; }

plc true || { echo "Could not log in to the PLC. Wrong password? Nothing was changed."; exit 1; }

# The newest names and button types win, whether they were last changed on the Mac or on the PLC.
sync_names() {
  plc "cat $DIR/settings.json 2>/dev/null" > "$WORK/plc.json"
  python3 - "$WORK/plc.json" "$MINE" > "$WORK/newest" <<'E'
import json, sys
def saved(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("saved", 0)
    except Exception:
        return -1
plc, mac = map(saved, sys.argv[1:])
print("same" if plc == mac else "plc" if plc > mac else "mac")
E
  case "$(cat "$WORK/newest")" in
    mac) $SSH "cat > $DIR/settings.json" < "$MINE" && echo "Names and button types copied from this Mac to the PLC." ;;
    plc) mkdir -p "$HOME/.plc-hmi" && { [ ! -f "$MINE" ] || cp "$MINE" "$MINE.old"; } && cp "$WORK/plc.json" "$MINE" &&
         echo "Names and button types copied from the PLC to this Mac." ;;
  esac
}

installed() { plc "crontab -l 2>/dev/null | grep -q '$DIR/service.sh'"; }
# Ends the automatic start for now, and the HMI with it.
pause_service() {
  plc "cd $DIR 2>/dev/null || exit 0; touch service.paused; p=\$(cat service.pid 2>/dev/null); [ -n \"\$p\" ] || exit 0
       grep -q hmi.py /proc/\$p/cmdline 2>/dev/null || exit 0
       kill \$p; for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25; do [ -d /proc/\$p ] || exit 0; sleep 1; done; exit 1" ||
    { echo "The HMI on the PLC did not stop. OUTPUTS MAY STILL BE ON. Remove 24 V from the output module to be sure."; exit 4; }
}

if [ "$MODE" = uninstall ]; then
  pause_service; stop_it >/dev/null; sync_names
  plc "crontab -l 2>/dev/null | grep -v '$DIR/service.sh' | crontab -; cd $DIR && rm -rf secret cloudflared service.sh service.paused"
  if installed; then echo "Could not remove the automatic start."; exit 1; fi
  echo "Removed from the PLC: the automatic start, the internet link, the saved PLC password and the key of the web address."
  exit 0
fi
if [ "$MODE" = plc ] && installed; then
  echo "The HMI is installed on the PLC and runs there by itself. Open $WEB"
  echo "To run it from this Mac again: bash start.sh --uninstall"
  exit 1
fi
if [ "$MODE" = stop ]; then
  if installed; then
    pause_service
    echo "Stopped, and it stays off until: bash start.sh --install"
    plc "tail -n 1 $DIR/hmi.log"
    stop_it >/dev/null; CODE=$?
  else stop_it; CODE=$?; fi
  sync_names
  exit $CODE
fi

CPU=$(plc uname -m)
if [ "$CPU" != armv7l ]; then
  echo "This PLC has a $CPU processor. Running on the PLC is only prepared for the AXC F 2152 (armv7l)."
  exit 1
fi
# A copy that cannot be stopped properly is killed. The new one switches everything off when it starts.
[ "$MODE" = install ] && pause_service
stop_it >/dev/null || plc "cd $DIR && for p in \$(cat hmi.pid 2>/dev/null); do grep -q hmi.py /proc/\$p/cmdline && kill -9 \$p; done; rm -f hmi.pid; true"

VERSION=$(cat plc-python.version)
if [ "$(plc "cat $DIR/python/VERSION 2>/dev/null")" != "$VERSION" ]; then
  FREE=$(plc "df -Pk /opt/plcnext" | awk 'NR==2 {print $4}')
  if [ "${FREE:-0}" -lt 45000 ]; then
    echo "The PLC has only ${FREE:-0} KB free in /opt/plcnext. The HMI needs 45000."; exit 1
  fi
  echo "Copying Python to the PLC. Only the first time, about 10 MB..."
  $SSH "mkdir -p $DIR && cd $DIR && rm -rf python python.new && mkdir python.new && tar -xzf - -C python.new &&
        mv python.new/python python && rmdir python.new" < plc-python.tar.gz || {
    echo "Copying failed. Nothing is running on the PLC."; exit 1; }
fi

echo "Copying the HMI to the PLC..."
python3 - <<'E' | $SSH "cd $DIR && rm -rf vendor page.html *.py && tar -xf -" || { echo "Copying failed. Nothing is running on the PLC."; exit 1; }
import os, sys, tarfile
def plain(info):
    if "__pycache__" in info.name or os.path.basename(info.name).startswith("."):
        return None
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as out:
    for name in sorted(os.listdir(".")):
        if name.endswith(".py") or name in ("page.html", "vendor"):
            out.add(name, filter=plain)
E
sync_names

# Its own Python first, then the one in the PLC firmware.
for TRY in $PY python3 none; do
  [ $TRY = none ] && { echo "Python does not run on this PLC:"; cat "$WORK/err"; exit 1; }
  plc "cd $DIR && $TRY -c 'import argparse,collections,getpass,hashlib,hmac,http.server,ipaddress,json,queue,secrets,select,ssl,subprocess,urllib.request,uuid'" \
    2>>"$WORK/err" && { PY=$TRY; break; }
done

if [ "$MODE" = install ]; then
  echo "Copying the internet link to the PLC, about 20 MB..."
  $SSH "cd $DIR && gzip -dc > cloudflared.new && chmod 700 cloudflared.new && ./cloudflared.new --version >/dev/null && mv cloudflared.new cloudflared" < plc-cloudflared.gz ||
    { echo "Copying failed, or it does not run on this PLC. Nothing is running on the PLC."; exit 1; }
  printf '%s\n' "$WEBPW" | $SSH "cd $DIR && $PY hmi.py --set-web" > "$WORK/out" || { cat "$WORK/out"; exit 1; }
  CODE=$(sed -n 's/^CODE //p' "$WORK/out")
  { printf '%s\n' "$PLCHMI_PW"; } | $SSH "cd $DIR && umask 077 && mkdir -p secret && chmod 700 secret && cat > secret/password" &&
  $SSH "cd $DIR && umask 077 && cat > secret/tunnel.json" < "$HOME/.plc-hmi/tunnel.json" &&
  sed "s|^credentials-file:.*|credentials-file: $DIR/secret/tunnel.json|" "$TUNNEL" | $SSH "cd $DIR && umask 077 && cat > secret/tunnel.yml" &&
  $SSH "cat > $DIR/service.sh && chmod 700 $DIR/service.sh" <<E || { echo "Copying failed. Nothing is running on the PLC."; exit 1; }
#!/bin/sh
# Started every minute by cron. Does nothing if the HMI service already runs.
cd $DIR || exit 1
[ -e service.paused ] && exit 0
read p 2>/dev/null < service.pid && grep -q hmi.py /proc/\$p/cmdline 2>/dev/null && exit 0
exec $PY -u hmi.py --service --ip $IP
E
  # The clock: years off means no secure connections. The PLC's own time service takes over from here.
  printf '%s\n' "$PLCHMI_PW" | $SSH "sudo -S -p '' /bin/date -u -s @$(date +%s) >/dev/null 2>&1" || echo "Could not set the PLC's clock. It tries again by itself."
  plc "{ crontab -l 2>/dev/null | grep -v '$DIR/service.sh'; echo '* * * * * $DIR/service.sh >/dev/null 2>&1'; } | crontab - && rm -f $DIR/service.paused $DIR/link.log" && installed ||
    { echo "Could not set up the automatic start. Nothing is running on the PLC."; exit 1; }
  ADDRESS=$(sed -n '1s/^# //p' "$TUNNEL")
  echo "Waiting for the PLC to start it by itself. This takes up to 2 minutes..."
  N=0; until hmi_at "$IP" plc; do N=$((N+1)); [ $N -gt 40 ] && { echo "It did not start. What the PLC says:"; plc "tail -n 15 $DIR/service.log $DIR/hmi.log"; exit 1; }; sleep 3; done
  echo "The HMI runs on the PLC: $WEB   access code $CODE"
  # The address alone could still be served by this Mac, so the PLC's own link is checked too.
  N=0; until curl -sfm 5 "$ADDRESS/alive" 2>/dev/null | grep -q plc-hmi && plc "grep -q 'Registered tunnel connection' $DIR/link.log"; do N=$((N+1)); [ $N -gt 30 ] && { echo "The internet link is not up yet. What the PLC says:"; plc "date; tail -n 5 $DIR/service.log; tail -n 12 $DIR/link.log"; exit 1; }; sleep 3; done
  echo "The internet link works:"
  echo "    $ADDRESS/admin   for you: the admin password, full control, and guest codes under Guests"
  echo "    $ADDRESS   for everyone else: they can look, and switch only with a code from you"
  echo
  echo "Done. You can close this window and unplug this Mac. After a power cut it comes back by itself, with every output off."
  echo "You have to give the admin password once more, because the PLC's clock was corrected."
  exit 0
fi

# launch <web page password, "keep" or nothing>
launch() {
  printf '%s\n' "$PLCHMI_PW" "$1" | $SSH "cd $DIR && $PY hmi.py --on-plc --ip $IP" > "$WORK/out"
  STARTED=$?
  grep -v '^CODE ' "$WORK/out"
  return $STARTED
}
echo "Starting it..."
launch "$WEBPW" || exit 1
RUNNING=1
CODE=$(sed -n 's/^CODE //p' "$WORK/out")

if ! hmi_at "$IP" plc; then
  echo
  echo "The HMI runs on the PLC, but this Mac cannot reach $WEB, so the PLC's firewall is probably on."
  echo "Open https://$IP/wbm > Security > Firewall, and allow incoming TCP port 8152."
  exit 1
fi
echo
echo "The HMI now runs on the PLC. Open it from anything on the same network:"
echo
echo "    $WEB"
echo "    password: the admin password, or access code $CODE"
echo
echo "Keep this window open. The PLC stops the HMI, and everything it switched on, when this window closes."
echo "If only your browser cannot open it: System Settings > Privacy & Security > Local Network, and switch the browser on."

# The PLC ends everything a login started as soon as that login closes, so this one is held open.
# If the connection drops, that is written down and the HMI is started again, with every output off.
DROPS="$HOME/.plc-hmi/drops.log"
mkdir -p "$HOME/.plc-hmi"
note() { echo "$(date '+%b %d %H:%M:%S')  $1" | tee -a "$DROPS"; }
watch_plc() {
  while :; do
    $SSH "P=\$(cut -d' ' -f1 $DIR/hmi.pid) || exit 7; while kill -0 \$P 2>/dev/null; do sleep 3; done; exit 7" </dev/null >/dev/null 2>&1
    if [ $? -eq 7 ]; then note "The HMI on the PLC was stopped. Its log is $DIR/hmi.log on the PLC."; return; fi
    if port_open 22; then NOW="the PLC still answers"; else NOW="the PLC does not answer"; fi
    CARD=$(route -n get "$IP" 2>/dev/null | awk '/interface:/ {print $2}')
    [ -n "$CARD" ] && NOW="$NOW, Mac network port $CARD is $(ifconfig "$CARD" 2>/dev/null | awk '/status:/ {print $2}')"
    note "Lost the login on the PLC: $NOW. Trying again."
    until port_open 22; do sleep 3; done
    until launch "${WEBPW:+keep}"; do sleep 15; port_open 22 || note "The PLC does not answer."; done
    note "The HMI runs again, with every output off."
  done
}
[ -n "$NO_BROWSER" ] || env -u PLCHMI_PW python3 -m webbrowser "$WEB/#$CODE" >/dev/null 2>&1
command -v caffeinate >/dev/null && caffeinate -i -w $$ &
watch_plc &
WATCHER=$!
if [ -z "$CF" ]; then wait $WATCHER; RUNNING=; exit 0; fi

echo
if [ -f "$TUNNEL" ]; then
  echo "Now opening it to the internet at $(sed -n '1s/^# //p' "$TUNNEL")"
else
  echo "Now opening it to the internet. The address is the https://....trycloudflare.com line below."
  echo "That address is new every time. For a permanent one: --web-address"
fi
echo "This Mac has to stay awake, wired to the panel and online. Ctrl-C stops the web page and the HMI."
echo "Anyone signed in there can switch everything."
echo
if [ -f "$TUNNEL" ]; then env -u PLCHMI_PW "$CF" tunnel --no-autoupdate --config "$TUNNEL" run --url "$WEB"
else env -u PLCHMI_PW "$CF" tunnel --no-autoupdate --config /dev/null --url "$WEB"; fi
exit 0
