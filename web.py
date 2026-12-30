"""
The web server behind the screen: one page, and one WebSocket per open page.

Only the standard library, so it runs on any Python 3.9 or newer with nothing to install.
"""
import base64
import collections
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from controller import SCREEN_TIMEOUT_S, WHY
from plc_link import clock
from settings import COLORS, IN_VARS, LABELS, OUT_VARS, SOURCES

HERE = os.path.dirname(os.path.abspath(__file__))
PING_S = 0.5
MAX_MESSAGE = 256 * 1024
# Open pages of each kind. Counted apart, so watchers can never crowd out a guest, the admin or the panel.
MAX_SCREENS = {"panel": 12, "admin": 8, "guest": 8, "viewer": 10}
GUEST_MINUTES = (15, 60, 240, 1440)
MAX_CODES = 10
CODE_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"      # none that look alike
MAX_DEVICES = 50              # remembered; the oldest is forgotten first
SIGNED_IN_S = 12 * 3600        # then a device asks for the password again


class Screen:
    """
    One open page. Its own thread sends, so a stalled phone never holds up the control loop.
    role: panel (the panel's own network), admin (gave the password), guest (gave a code that still
    runs) or viewer (anyone else on the internet: only looks).
    """

    def __init__(self, hub, sock, role="panel", device=None, grant=None):
        self._hub, self._sock, self.role, self.device, self.grant = hub, sock, role, device, grant
        self.remote, self.web_said, self.could = role != "panel", None, False
        self._budget, self._budget_at = 0, 0.0
        self.heard = clock()
        self.alive = True
        self._out = collections.deque()
        self._wake = threading.Event()

    def send(self, message):
        self._out.append(json.dumps(message))
        self._wake.set()
        if len(self._out) > 1000:                       # it asks, but never reads the answers
            self.kill()

    def _too_much(self, size):
        """Strangers can open this page, so what they send is kept small. A normal page sends 1 message and 2 pongs a second."""
        if self.role != "viewer":
            return False
        now = clock()
        if now - self._budget_at > 5:
            self._budget, self._budget_at = 0, now
        self._budget += 1
        return size > 1024 or self._budget > 100

    def poke(self):
        self._wake.set()

    def kill(self):
        self.alive = False
        self._wake.set()
        try:
            self._sock.shutdown(socket.SHUT_RDWR)       # also frees a blocked send or receive
        except OSError:
            pass

    def _frame(self, opcode, data=b""):
        n = len(data)
        head = bytes([0x80 | opcode])
        head += bytes([n]) if n < 126 else struct.pack(">BH", 126, n) if n < 65536 else struct.pack(">BQ", 127, n)
        self._sock.sendall(head + data)

    def write_loop(self):
        shown, sent_at, next_ping = None, 0.0, 0.0
        try:
            while self.alive:
                while self._out:
                    self._frame(1, self._out.popleft().encode())
                now = clock()
                latest = self._hub.latest
                if latest is not shown or now - sent_at >= PING_S:
                    self._frame(1, ('%s,"age":%.2f}' % (latest, self._hub.age_of())).encode())
                    shown, sent_at = latest, now
                if now >= next_ping:
                    self._frame(9)                      # the browser itself answers this, even in a background tab
                    next_ping = now + PING_S
                self._wake.wait(0.2)
                self._wake.clear()
        except OSError:
            pass
        self.kill()

    def read_loop(self, rfile, on_message):
        parts = b""
        while self.alive:
            head = rfile.read(2)
            if len(head) < 2:
                return
            last, opcode, n = head[0] & 0x80, head[0] & 0x0F, head[1] & 0x7F
            if n == 126:
                n = struct.unpack(">H", rfile.read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", rfile.read(8))[0]
            if not head[1] & 0x80 or len(parts) + n > MAX_MESSAGE or self._too_much(len(parts) + n):
                return
            mask = rfile.read(4)
            data = rfile.read(n)
            if len(data) < n:
                return
            if n:
                key = (mask * (n // 4 + 1))[:n]
                data = (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")
            self.heard = clock()
            self._hub.touch(self)
            if opcode == 8:
                return
            if opcode in (0, 1, 2):
                parts += data
                if last:
                    message, parts = json.loads(parts), b""
                    if isinstance(message, dict):
                        on_message(self, message)


def page_id():
    """Changes when page.html does, so open pages know to reload."""
    with open(os.path.join(HERE, "page.html"), "rb") as f:
        return hashlib.sha1(f.read()).hexdigest()[:12]


class Hub:
    """All open pages."""

    def __init__(self):
        self._screens, self._lock = set(), threading.Lock()
        self.latest = '{"t":"s","online":false,"message":"Starting","note":"","rev":-1'
        self.heard = clock()                   # when any page was last heard from
        self.missed = False                             # there was a silence, even if it is over by now
        self.age_of = lambda: 0.0
        self.may = lambda screen: not screen.remote     # set by App: may this page switch things?
        self.each_sweep = lambda: None
        threading.Thread(target=self._sweep, daemon=True).start()

    def touch(self, screen):
        # Someone who is blocked from switching does not count: outputs must not stay on because of them.
        if not self.may(screen):
            return
        now = clock()
        if now - self.heard > SCREEN_TIMEOUT_S:
            self.missed = True
        self.heard = now

    def add(self, screen):
        with self._lock:
            if sum(s.role == screen.role for s in self._screens) >= MAX_SCREENS[screen.role]:
                return False
            self._screens.add(screen)
            return True

    def drop(self, screen):
        with self._lock:
            self._screens.discard(screen)

    def _all(self):
        with self._lock:
            return list(self._screens)

    def screens(self):
        return self._all()

    def publish(self, snapshot):
        self.latest = json.dumps(snapshot)[:-1]
        for s in self._all():
            s.poke()

    def tell(self, screen, text):
        if screen:
            screen.send({"t": "note", "text": text})

    def _sweep(self):
        while True:
            time.sleep(0.25)
            now = clock()
            for s in self._all():
                if now - s.heard > SCREEN_TIMEOUT_S:
                    s.kill()
            self.each_sweep()


class App:
    """Turns messages from a page into work for the controller and the settings."""

    def __init__(self, settings, ctl, monitor, hub, access=None):
        self.access = access
        self.settings, self.ctl, self.monitor, self.hub = settings, ctl, monitor, hub
        self._rev, self._edit_lock = 0, threading.Lock()
        self._web_lock = threading.Lock()
        hub.may, hub.each_sweep = self.may, self._watch_web

    # ---- pages that are open over the internet

    def may(self, screen):
        """May this page switch outputs right now?"""
        if screen.role == "panel":
            return True
        if self.access.blocked:
            return False
        return screen.role == "admin" or (
            screen.role == "guest" and self.access.guest_left(screen.grant) > 0
            and (self.access.guests_alone or self._host()))

    def _host(self):
        """Is a page of the admin or of the panel open?"""
        return any(s.role in ("panel", "admin") for s in self.hub.screens())

    def _web_state(self, screen):
        state = {"t": "web", "on": not (self.access and self.access.blocked), "role": screen.role, "can": self.may(screen)}
        if screen.role == "guest":
            state["left"] = math.ceil(self.access.guest_left(screen.grant) / 60)
        elif self.access and screen.role in ("panel", "admin"):
            screens = self.hub.screens()
            state["viewers"] = sum(s.role == "viewer" for s in screens)
            state["alone"] = self.access.guests_alone
            state["codes"] = [dict(c, open=sum(s.grant == c["id"] for s in screens)) for c in self.access.codes()]
            if screen.role == "panel":
                state["open"] = sum(s.role == "admin" for s in screens)
                state["devices"] = self.access.device_list()
        return state

    def _watch_web(self):
        with self._web_lock:
            for s in self.hub.screens():
                if s.role == "guest" and self.access.guest_left(s.grant) <= 0:
                    s.role, s.grant = "viewer", None
                    self.hub.tell(s, "Your code has ended. You can still watch.")
                can = self.may(s)
                if s.could and not can:
                    self.ctl.submit("gone", s)                  # lets go of the buttons it was holding
                s.could = can
                state = self._web_state(s)
                if s.web_said != state:
                    s.web_said = state
                    s.send(state)

    def _web_admin(self, screen, kind, m):
        """Guest codes: the admin and the panel. The rest only from the panel's own network."""
        if not self.access or screen.role not in ("panel", "admin"):
            return
        if kind == "guest" and type(m.get("minutes")) is int and m["minutes"] in GUEST_MINUTES:
            if not self.access.add_code(m["minutes"]):
                self.hub.tell(screen, "There are %d codes already. Remove one first." % MAX_CODES)
        elif kind == "unguest":
            self.access.drop_code(m.get("id"))
        elif kind == "unguestall":
            self.access.drop_code(None)
            self._watch_web()
            self.ctl.submit("off", screen)
        elif kind == "alone" and type(m.get("on")) is bool:
            self.access.guests_alone = m["on"]
        elif screen.role != "panel":
            return
        elif kind == "block" and type(m.get("on")) is bool:
            self.access.set_blocked(m["on"])
        elif kind == "forget":
            self.access.forget(m.get("id"))
            for s in self.hub.screens():
                if s.role == "admin" and s.device == m.get("id"):
                    s.kill()
        self._watch_web()

    def greet(self, screen):
        with self._edit_lock:
            screen.send({"t": "cfg", "rev": self._rev, "cfg": self._shown(screen, self.settings.now), "page": page_id()})
        self._watch_web()

    @staticmethod
    def _shown(screen, cfg):
        """Guests and viewers do not get to see which PLC variables are behind the buttons."""
        if screen.role in ("panel", "admin"):
            return cfg
        return dict(cfg, **{k: [dict(x, var="") for x in cfg[k]] for k in ("outputs", "inputs", "data")})

    def on_message(self, screen, m):
        kind, ctl = m.get("t"), self.ctl
        if kind in ("block", "forget", "guest", "unguest", "unguestall", "alone"):
            return self._web_admin(screen, kind, m)
        if kind == "edit" and screen.role not in ("panel", "admin"):
            return self._answer(screen, m, "Only the admin can change this")
        if kind not in ("p", "release") and not self.may(screen):
            if kind == "edit":
                self._answer(screen, m, "Internet control is blocked at the panel")
            elif kind != "held":
                self.hub.tell(screen, "Nothing was switched: " + (
                    "internet control is blocked at the panel." if self.access.blocked else
                    "the admin's page is not open." if screen.role == "guest" else "you need a code."))
            return
        if kind == "held":
            keys = m.get("k")
            ctl.confirm(screen, [k for k in keys if isinstance(k, str)] if isinstance(keys, list) else [])
        elif kind == "p":
            screen.send({"t": "p", "c": m.get("c")})
        elif kind == "off":
            ctl.submit("off", screen)
        elif kind == "release":
            ctl.submit("release", screen, str(m.get("k")))
        elif kind == "press" and _index(m.get("ch"), 16):
            ctl.submit("press", screen, str(m.get("k")), m["ch"])
        elif kind == "set" and _index(m.get("ch"), 16) and type(m.get("on")) is bool:
            ctl.submit("set", screen, m["ch"], m["on"])
        elif kind == "row" and _index(m.get("row"), 4) and type(m.get("on")) is bool:
            ctl.submit("row", screen, m["row"], m["on"])
        elif kind == "edit":
            put = m.get("set") if isinstance(m.get("set"), dict) else {}
            if m.get("what") in ("outputs", "inputs") and "var" in put and _index(m.get("i"), 16):
                # Asking the PLC takes a moment, and "All off" must not wait for it.
                threading.Thread(target=self._point, args=(screen, m, put["var"]), daemon=True).start()
            else:
                self._edit(screen, m)

    def _point(self, screen, m, name):
        """Point an output or input at another PLC variable, if that is an on/off variable."""
        if not isinstance(name, str) or not name.strip():
            name = (OUT_VARS if m["what"] == "outputs" else IN_VARS)[m["i"]]     # empty: back to the usual one
            m["set"]["var"] = name
        if m["what"] == "outputs" and any(o["var"] == name.strip() and i != m["i"]
                                          for i, o in enumerate(self.settings.now["outputs"])):
            return self._answer(screen, m, "Another output already uses that variable")
        value, err = self.monitor.check(name.strip()) if self.ctl.online else (None, "no answer")
        if err == "no answer":
            return self._answer(screen, m, "The PLC has to be connected to change this")
        if err or type(value) is not bool:
            return self._answer(screen, m, "Not changed: " + (err or WHY["TypeMismatch"]))
        self._edit(screen, m)

    def _edit(self, screen, m):
        with self._edit_lock:
            try:
                cfg = self.settings.change(m)
            except ValueError as e:
                return self._answer(screen, m, str(e))
            except (TypeError, KeyError, AttributeError):
                return self._answer(screen, m, "That change was not understood")
            self._rev += 1
            for s in self.hub.screens():
                s.send({"t": "cfg", "rev": self._rev, "cfg": self._shown(s, cfg)})
            self.ctl.submit("cfg", None, self._rev, cfg)
        self._answer(screen, m, "")

    def _answer(self, screen, m, problem):
        screen.send({"t": "saved", "n": m.get("n"), "problem": problem})


def _index(v, n):
    return type(v) is int and 0 <= v < n


class Access:
    """The access code for a server that others on the network can reach."""

    def __init__(self, path):
        self._path = path
        self._fails, self._locked_until, self._lock = 0, 0.0, threading.Lock()
        try:
            with open(path) as f:
                d = json.load(f)
            self.code, self._key = str(d["code"]), str(d["key"])
            self._web, self._devices = d.get("web"), list(d.get("devices", []))
            self.blocked = bool(d.get("blocked"))
        except (OSError, ValueError, KeyError, TypeError):
            self.code, self._key = "%06d" % secrets.randbelow(10 ** 6), secrets.token_hex(16)
            self._web, self._devices, self.blocked = None, [], False
            self._save()
        self._remote_fails, self._hashing = collections.deque(), threading.Lock()
        # Guest codes are kept in memory only: they run on a clock nobody can set, and end with a restart.
        self._codes, self._code_fails, self.guests_alone = {}, collections.deque(), False
        self.cookie = hashlib.sha256((self._key + self.code).encode()).hexdigest()

    def _save(self):
        new = self._path + ".new"              # a power cut while saving must not lose the devices
        fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"code": self.code, "key": self._key, "web": self._web, "devices": self._devices,
                       "blocked": self.blocked}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(new, self._path)

    # ---- the internet: one password. Devices that gave it are remembered, so they can be listed and
    # ---- signed out. No password set = no access at all

    def set_web(self, password):
        """A new password signs everyone out. Devices stay listed."""
        with self._lock:
            if password:
                salt = secrets.token_hex(16)
                self._web = {"salt": salt, "hash": self._hash(password, salt)}
            else:
                self._web = None
            self._save()

    @staticmethod
    def _hash(password, salt):
        return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 60000).hex()

    @property
    def web_on(self):
        return bool(self._web)

    def set_blocked(self, on):
        with self._lock:
            self.blocked = on
            self._save()

    # ---- guests: a code that runs out. It can be used by several people

    def add_code(self, minutes):
        with self._lock:
            self._tidy()
            if len(self._codes) >= MAX_CODES:
                return False
            self._codes[secrets.token_hex(4)] = {
                "code": "".join(secrets.choice(CODE_LETTERS) for _ in range(8)),
                "secret": secrets.token_urlsafe(32), "until": clock() + minutes * 60}
            return True

    def drop_code(self, which):
        """None: all of them."""
        with self._lock:
            if which is None:
                self._codes.clear()
            elif isinstance(which, str):
                self._codes.pop(which, None)

    def _tidy(self):
        now = clock()
        self._codes = {i: c for i, c in self._codes.items() if c["until"] > now}

    def codes(self):
        with self._lock:
            self._tidy()
            now = clock()
            return [{"id": i, "code": c["code"][:4] + "-" + c["code"][4:], "left": math.ceil((c["until"] - now) / 60)}
                    for i, c in self._codes.items()]

    def guest_left(self, grant):
        """Seconds."""
        with self._lock:
            c = self._codes.get(grant)
            return max(0.0, c["until"] - clock()) if c else 0.0

    def guest_of(self, cookies):
        """The id of the code this visitor gave, if it still runs."""
        grant, _, secret = cookies.get("plcguest", "").partition(".")
        with self._lock:
            c = self._codes.get(grant)
            return grant if c and c["until"] > clock() and hmac.compare_digest(c["secret"].encode(), secret.encode()) else None

    def guest_in(self, code, address):
        """
        ((cookie, seconds), "") or (None, "wrong" / "wait"). Apart from the password's counters, so guessing
        codes never locks the admin out. 31^8 codes at 60 tries a minute: nobody guesses one in a day.
        """
        code = re.sub(r"[^A-Z0-9]", "", code.upper())
        with self._lock:
            now, fails = clock(), self._code_fails
            while fails and now - fails[0][0] > 60:
                fails.popleft()
            if len(fails) >= 60 or sum(a == address for _, a in fails) >= 8:
                return None, "wait"
            for i, c in self._codes.items():
                if c["until"] > now and hmac.compare_digest(c["code"].encode(), code.encode()):
                    return (i + "." + c["secret"], int(c["until"] - now) + 1), ""
            fails.append((now, address))
            return None, "wrong"

    def device_list(self):
        with self._lock:
            return [{k: d[k] for k in ("id", "name", "added")} for d in self._devices]

    def forget(self, device):
        with self._lock:
            self._devices = [d for d in self._devices if d["id"] != device]
            self._save()

    def device_of(self, cookies):
        """The id of the registered device these cookies belong to, or None."""
        device, _, secret = cookies.get("plcdev", "").partition(".")
        digest = hashlib.sha256(secret.encode()).hexdigest()
        with self._lock:
            return next((d["id"] for d in self._devices
                         if d["id"] == device and hmac.compare_digest(d["hash"], digest)), None)

    def _sign(self, device, until):
        return hmac.new((self._key + self._web["hash"]).encode(), ("%s.%s" % (device, until)).encode(), "sha256").hexdigest()

    def signed_in(self, cookies):
        """The device id if this device is registered and has given the password in the last 12 hours."""
        device = self._web and self.device_of(cookies)
        until, _, mark = cookies.get("plcweb", "").partition(".")
        if not device or not until.isdigit() or not 0 < int(until) - time.time() <= SIGNED_IN_S:
            return None
        return device if hmac.compare_digest(self._sign(device, until).encode(), mark.encode()) else None

    def right_password(self, password):
        with self._hashing:                             # one at a time, to protect the PLC's processor
            return bool(self._web) and hmac.compare_digest(self._hash(password, self._web["salt"]), self._web["hash"])

    def sign_in(self, cookies, password, address, name):
        """
        ({cookie: (value, seconds)}, "") or (None, "wrong" / "wait"). A minute allows 5 tries from a device that
        signed in before, 5 from any other address, and 30 from all of those together. So strangers who
        guess cannot lock out a device that has been in before.
        """
        device = self.device_of(cookies)
        who = ("device", device) if device else ("address", address)
        with self._lock:
            now, fails = clock(), self._remote_fails
            while fails and now - fails[0][0] > 60:
                fails.popleft()
            if sum(w == who for _, w in fails) >= 5 or (
                    not device and sum(w[0] == "address" for _, w in fails) >= 30):
                return None, "wait"
            mine = (now, who)                           # taken back below if it was right
            fails.append(mine)
        if not self.right_password(password):
            return None, "wrong"
        out = {}
        with self._lock:
            if mine in self._remote_fails:
                self._remote_fails.remove(mine)
            if not device:
                device, secret = secrets.token_hex(6), secrets.token_urlsafe(32)
                self._devices = self._devices[-(MAX_DEVICES - 1):] + [
                    {"id": device, "hash": hashlib.sha256(secret.encode()).hexdigest(), "name": name, "added": int(time.time())}]
                self._save()
                out["plcdev"] = (device + "." + secret, 31536000)
            until = str(int(time.time()) + SIGNED_IN_S)
            out["plcweb"] = (until + "." + self._sign(device, until), SIGNED_IN_S)
        return out, ""

    def try_code(self, code):
        """True, False, or "wait" after five wrong ones."""
        with self._lock:
            now = clock()
            if now < self._locked_until:
                return "wait"
            # On the panel's own network the web page password works too, so people need only one.
            if hmac.compare_digest(str(code).strip().encode(), self.code.encode()) or self.right_password(str(code)):
                self._fails = 0
                return True
            self._fails += 1
            if self._fails >= 5:
                self._fails, self._locked_until = 0, now + 30
            return False


CODE_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Control-FINAL-FINAL · UATXcavators</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#d9dcdb;color:#1f2526;
 font:17px/1.4 "Helvetica Neue",-apple-system,Arial,sans-serif}
form{width:min(88vw,340px)}h1{margin:0 0 22px;font-size:28px;line-height:1.1}label{display:block;font-weight:600;margin-bottom:8px}
input,button{box-sizing:border-box;width:100%;font:inherit;padding:14px;border-radius:8px;border:2px solid #2c3133}
input{background:#fff;font-size:24px;letter-spacing:.12em}button{margin-top:10px;background:#2c3133;color:#fff;font-weight:600}
p{min-height:1.4em;color:#b3261e}:focus-visible{outline:3px solid #2f7de1;outline-offset:2px}
</style></head><body><form><h1>UATXcavators</h1><label for="c">Password, or access code</label>
<input id="c" type="password" autocomplete="current-password" maxlength="200" autofocus><button>Open the panel</button>
<p role="alert" id="m"></p>
</form><script>
const c=document.getElementById("c"),m=document.getElementById("m"),f=document.forms[0];
async function go(e){e&&e.preventDefault();m.textContent="";
 const r=await fetch("/code",{method:"POST",body:c.value}).catch(()=>null);
 if(r&&r.ok){history.replaceState(null,"","/");location.reload();return}
 m.textContent=!r?"No answer. Check the network.":r.status==429?"Too many wrong tries. Wait 30 seconds."
  :"That is not the password or the code.";c.select()}
f.onsubmit=go;const h=location.hash.slice(1);if(/^[0-9]{6}$/.test(h)){c.value=h;go()}
</script></body></html>"""


SIGN_IN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Control-FINAL-FINAL · UATXcavators</title>
<meta name="viewport" content="width=device-width,initial-scale=1">STYLE</head><body><form><h1>UATXcavators</h1>
<label for="p">Admin password</label><input id="p" type="password" autocomplete="current-password" maxlength="200">
<button>Sign in</button><p role="alert" id="m"></p><a href="/">Back to the panel</a></form><script>
const p=document.getElementById("p"),m=document.getElementById("m");
p.focus();
document.forms[0].onsubmit=async e=>{e.preventDefault();m.textContent="";
 const r=await fetch("/signin",{method:"POST",body:JSON.stringify({password:p.value})}).catch(()=>null);
 if(r&&r.ok){location.replace("/");return}
 m.textContent=!r?"No answer. Check the network.":r.status==429?"Too many tries. Wait a minute."
  :"That is not the password.";p.select()}
</script></body></html>""".replace("STYLE", CODE_PAGE[CODE_PAGE.index("<style>"):CODE_PAGE.index("</head>")].replace(
    "</style>", "#p{letter-spacing:0}a{color:inherit}</style>"))


def device_name(agent):
    """Something a person recognises in the list of devices."""
    what = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Macintosh", "Mac"),
                                ("Windows", "Windows PC"), ("Linux", "Linux PC")) if k in agent), "Device")
    app = next((n for k, n in (("Edg", "Edge"), ("Firefox", "Firefox"), ("FxiOS", "Firefox"), ("CriOS", "Chrome"),
                               ("Chrome", "Chrome"), ("Safari", "Safari")) if k in agent), "")
    return what + (", " + app if app else "")


def is_remote(headers):
    """
    Did this come through the internet tunnel? Anything that is not plainly from the panel's own
    network counts as remote. Cloudflare sets the Cf- headers itself, so a visitor cannot leave them out.
    """
    if any(h.lower().startswith(("cf-", "x-forwarded-", "forwarded", "cdn-loop")) for h in headers.keys()):
        return True
    name = (headers.get("Host") or "").rsplit(":", 1)[0]
    if name == "localhost":
        return False
    try:
        ipaddress.ip_address(name)
        return False
    except ValueError:
        return True


def make_server(app, hub, mode, address, port, version, boot, access=None):
    """
    access None: only this computer can connect (address 127.0.0.1), and the page carries a token.
    access set:  open to the network, and a device has to give the access code once.
    """
    token = secrets.token_urlsafe(16)
    local_names = ("127.0.0.1:%d" % port, "localhost:%d" % port)

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, *args):
            pass

        def _reply(self, code, body=b"", ctype="text/plain; charset=utf-8", **headers):
            body = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in headers.items():
                self.send_header(k.replace("_", "-"), v)
            self.end_headers()
            self.wfile.write(body)

        def _remote(self):
            return access is not None and is_remote(self.headers)

        def _cookies(self):
            pairs = (c.strip().partition("=") for c in (self.headers.get("Cookie") or "").split(";"))
            return {k: v for k, _, v in pairs}

        def _known(self):
            """Does this request come from a device that may use the panel?"""
            if access is None:
                return self.headers.get("Host") in local_names
            if self._remote():
                return True                             # anyone may look: _role says what else
            jar = self.headers.get("Cookie") or ""
            cookie = "plchmi=" + access.cookie
            return any(hmac.compare_digest(c.strip().encode(), cookie.encode())
                       for c in jar.split(";"))

        def _role(self):
            """(role, admin's device, guest's code)"""
            if not self._remote():
                return "panel", None, None
            jar = self._cookies()
            device = access.signed_in(jar)
            grant = None if device else access.guest_of(jar)
            return "admin" if device else "guest" if grant else "viewer", device, grant

        def _same_page(self):
            """Not another web site that is open in the same browser."""
            return self.headers.get("Origin") == ("https://" if self._remote() else "http://") + (self.headers.get("Host") or "")

        def do_GET(self):
            path, _, query = self.path.partition("?")
            remote = self._remote()
            if remote and not access.web_on:
                return self._reply(403, "Internet access is off")
            if path == "/alive":
                state = {"app": "plc-hmi", "version": version, "mode": mode, "online": app.ctl.online,
                         "message": app.ctl.message}
                return self._reply(200, json.dumps(state), "application/json")
            if not self._known():
                if access is None:
                    return self._reply(403, "Open http://localhost:%d instead" % port)
                return self._reply(200 if path == "/" else 403, CODE_PAGE, "text/html; charset=utf-8")
            role = self._role()[0]
            if path == "/admin" and remote and role != "admin":
                return self._reply(200, SIGN_IN_PAGE, "text/html; charset=utf-8")
            if path == "/admin":
                return self._reply(302, Location="/")
            if path == "/":
                with open(os.path.join(HERE, "page.html"), encoding="utf-8") as f:
                    page = f.read()
                data = dict({} if remote else boot, mode=mode, page=page_id(), token="" if access else token,
                            remote=remote, role=role, web=bool(access and access.web_on), labels=LABELS,
                            colors=COLORS, sources={k: v[0] for k, v in SOURCES.items()})
                return self._reply(200, page.replace("/*BOOT*/null", json.dumps(data).replace("<", "\\u003c")),
                                   "text/html; charset=utf-8")
            if path == "/settings.json" and role in ("panel", "admin"):
                return self._reply(200, json.dumps(app.settings.now, indent=1), "application/json",
                                   Content_Disposition='attachment; filename="plc-hmi-settings.json"')
            if path == "/ws":
                if not self._same_page() or (access is None and query != "k=" + token):
                    return self._reply(403)
                return self._websocket()
            self._reply(404)

        def _sign_in(self):
            """/signin: the admin's password. /guest: a code. /signout: forget either."""
            size, field = self.headers.get("Content-Length") or "0", {"/signin": "password", "/guest": "code"}.get(self.path)
            if not size.isdigit() or int(size) > 2000 or not self._same_page() or not access.web_on:
                return self._reply(403)
            address = self.headers.get("Cf-Connecting-Ip") or ""
            if self.path == "/signout":
                got, problem = {"plcweb": ("", 0), "plcguest": ("", 0)}, ""
            elif not field:
                return self._reply(403)
            else:
                try:
                    given = str(json.loads(self.rfile.read(int(size)))[field])
                except (ValueError, KeyError, TypeError, IndexError):
                    return self._reply(403)
                if field == "code":
                    cookie, problem = access.guest_in(given, address)
                    got = cookie and {"plcguest": cookie}
                else:
                    got, problem = access.sign_in(self._cookies(), given, address,
                                                  device_name(self.headers.get("User-Agent") or ""))
            if not got:
                return self._reply(429 if problem == "wait" else 403)
            self.send_response(204)
            for k, (v, seconds) in got.items():
                self.send_header("Set-Cookie", "%s=%s; Max-Age=%d; Path=/; HttpOnly; Secure; SameSite=Strict" % (k, v, seconds))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def do_POST(self):
            if access is not None and self._remote():
                return self._sign_in()
            if self.path != "/code" or access is None or not self._same_page():
                return self._reply(403)
            n = int(self.headers.get("Content-Length") or 0)
            ok = access.try_code(self.rfile.read(min(n, 800)).decode("utf-8", "replace"))
            if ok is True:
                return self._reply(204, Set_Cookie="plchmi=%s; Max-Age=31536000; Path=/; HttpOnly; SameSite=Strict"
                                                   % access.cookie)
            time.sleep(0.5)
            self._reply(429 if ok == "wait" else 403)

        def _websocket(self):
            key = self.headers.get("Sec-WebSocket-Key")
            if not key or (self.headers.get("Upgrade") or "").lower() != "websocket":
                return self._reply(400)
            answer = base64.b64encode(hashlib.sha1(
                (key.strip() + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            self.close_connection = True
            self.connection.settimeout(None)
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                              "Sec-WebSocket-Accept: %s\r\n\r\n" % answer).encode())
            screen = Screen(hub, self.connection, *self._role())
            if not hub.add(screen):
                screen._frame(1, b'{"t":"full"}')
                return
            hub.touch(screen)
            app.greet(screen)
            threading.Thread(target=screen.write_loop, daemon=True).start()
            try:
                screen.read_loop(self.rfile, app.on_message)
            except (OSError, ValueError, struct.error):
                pass
            finally:
                hub.drop(screen)
                screen.kill()
                app.ctl.submit("gone", screen)

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 32

        def handle_error(self, request, client_address):
            pass                                    # a page that closed mid-request is not news

    return Server((address, port), Handler)
