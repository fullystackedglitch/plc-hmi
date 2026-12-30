"""
The control loop. Controller is the only code that switches outputs, and it runs in one
thread, so every click is carried out in order.

What it guarantees while it is running and connected:
  * connecting (or reconnecting) starts with every output off
  * no screen heard from for SCREEN_TIMEOUT_S  -> every output off
  * a momentary output goes off when its button is released, or when the screen that
    holds it goes silent for HOLD_TIMEOUT_S
  * "All off" cancels held buttons too; they have to be released and pressed again
  * a click that got stuck for STALE_S is dropped, not carried out late

It cannot switch anything off once it has lost the PLC itself. That is why the program can
also run on the PLC (start.sh --on-plc), where that link does not leave the controller.
This is a bench HMI, not a safety function.
"""
import os
import queue
import threading
import time

from plc_link import RUN, LoginError, PlcError, clock, simple
from settings import LABELS

POLL_S = 0.1              # outputs and inputs are read back this often
SCREEN_TIMEOUT_S = 2.0
HOLD_TIMEOUT_S = 0.7      # a held button is confirmed every 0.15 s
STALE_S = 1.0
RETRY_S = 2.0

WHY = {
    "NotExists": "the PLC has no variable with this name",
    "TypeMismatch": "that variable is not an on/off (BOOL) variable",
    "NotAuthorized": "this PLC user is not allowed to do that",
    "CurrentlyUnavailable": "the PLC project is still starting",
    "PortNameSyntaxError": "that is not a valid variable name",
    "PortNameSemanticError": "the PLC has no variable with this name",
    "NotSupported": "the PLC cannot force this variable",
}


def why(err):
    return WHY.get(err, "the PLC answered " + err)


class Controller(threading.Thread):
    def __init__(self, open_link, cfg, hub, beat_fd=None):
        super().__init__(daemon=True, name="controller")
        self._open, self._hub, self._beat_fd = open_link, hub, beat_fd
        self.rev, self.cfg = 0, cfg
        self._q = queue.Queue()
        self._holds, self._hold_lock = {}, threading.Lock()   # (screen, key) -> [channel, last confirmed]
        self._until = {}          # momentary channel -> earliest time it may go off
        self._link = None
        self._names = [o["var"] for o in cfg["outputs"]]      # the variables forced right now
        self.online = False
        self.fatal = False
        self.message = "Connecting to the PLC"
        self.note = ""
        self.out = [None] * 16    # read back from the PLC; None = not known
        self.inp = [None] * 16
        self.bad = [""] * 16      # why an output cannot be used
        self.plc_state = None
        self.call_ms = 0.0
        self.fresh = 0.0          # when the values above were last confirmed
        self.data = lambda: {}    # set by Monitor
        self._sent = None
        self._next_state = self._next_beat = 0.0
        self._last_beat = b""
        hub.age_of = self._age
        self.done = threading.Event()
        self.result = None        # after stop(): True = confirmed off, False = not confirmed, None = never online

    # ---------------------------------------------------- called from other threads

    def submit(self, kind, screen, *args):
        self._q.put((kind, clock(), screen) + args)

    def confirm(self, screen, keys):
        """The screen says these buttons are still held. Only keeps a press alive, never starts one."""
        now = clock()
        with self._hold_lock:
            for k in keys:
                hold = self._holds.get((screen, k))
                if hold and now - hold[1] <= HOLD_TIMEOUT_S:
                    hold[1] = now

    def stop(self, timeout=12):
        self.submit("stop", None)
        if not self.done.wait(timeout):        # stuck in a dead connection
            return False if self.online or any(self.out) else None
        return self.result

    # ---------------------------------------------------- the loop

    def run(self):
        next_poll = next_try = 0.0
        while True:
            now = clock()
            wait = (next_poll if self.online else next_try) - now
            if self._until:
                wait = min(wait, 0.02)
            try:
                cmd = self._q.get(timeout=min(0.25, max(0.0, wait)))
            except queue.Empty:
                cmd = None
            if cmd and cmd[0] == "stop":
                return self._finish()
            if self.online:
                self._guard(self._timers)          # first, so a silence is noticed before a new click
            if cmd:
                self._guard(lambda: self._do(*cmd))
                if self.online:
                    self._guard(self._timers)
            now = clock()
            if self.online and now >= next_poll:
                self._guard(self._poll)
                took = clock() - now
                next_poll = now + took + min(0.4, max(POLL_S, 3 * took))      # easy on the PLC's own processor
            elif not self.online and not self.fatal and now >= next_try:
                self._connect()
                next_try = clock() + RETRY_S
            elif self.fatal:
                next_try = now + 1
            self._publish()
            self._beat()

    def _beat(self):
        now, beat = clock(), b"1" if self.online and any(self.out) else b"0"
        if self._beat_fd is None or now < self._next_beat and beat == self._last_beat:
            return
        self._next_beat, self._last_beat = now + 1, beat
        try:
            os.write(self._beat_fd, beat)
        except BlockingIOError:
            pass
        except OSError:                        # the supervisor is gone: do not run unwatched
            self._beat_fd = None
            self.submit("stop", None)

    def _guard(self, action):
        try:
            action()
        except Exception as e:
            self._drop(e)

    def _publish(self):
        data = self.data()
        snap = {"t": "s", "rev": self.rev, "online": self.online, "message": self.message, "note": self.note,
                "out": self.out, "in": self.inp, "bad": self.bad, "data": data, "ms": round(self.call_ms, 1)}
        if snap != self._sent:
            self._sent = dict(snap, out=list(self.out), bad=list(self.bad))
            self._hub.publish(snap)

    def _age(self):
        return clock() - self.fresh if self.online else 0.0

    # ---------------------------------------------------- link up, link down

    def _connect(self):
        had_on = any(self.out)
        try:
            self._link = self._open()
            self._bring_up()
            self.online, self.message = True, "Connected"
            if had_on:
                self.note = "The connection to the PLC came back, and all outputs were switched off."
            self._poll()
            print("Connected, PLC program running")
        except Exception as e:
            self._drop(e)

    def _bring_up(self):
        """Take over the 16 outputs, all off."""
        self._forget_presses()
        self._check_running()
        before, self._names = self._names, [o["var"] for o in self.cfg["outputs"]]
        gone = [n for n in before if n not in self._names]
        for n in gone:                         # outputs that were pointed at other variables
            self._link.force(n, False)
        self._link.release(gone)
        errors = [err for _, err in self._link.read(self._names)]
        if all(errors):
            raise PlcError("The PLC project is still starting" if "CurrentlyUnavailable" in errors else
                           "The PLC has none of the output variables. Is the project PCWE loaded and running?")
        for ch, name in enumerate(self._names):
            err = errors[ch] or self._link.force(name, False)
            self.bad[ch] = why(err) if err else ""
        self._read_outputs(first=True)

    def _drop(self, e):
        if isinstance(e, PlcError):
            text = str(e)
        else:
            text = "No connection to the PLC (%s)" % (e or type(e).__name__)
        if text != self.message:
            print(text)
        self.online, self.message = False, text
        self.fatal = self.fatal or isinstance(e, LoginError)
        self.plc_state = None
        self.inp = [None] * 16
        self._forget_presses()
        link, self._link = self._link, None
        if link:                               # closing a dead link can block for seconds
            threading.Thread(target=link.close, daemon=True).start()

    def _check_running(self):
        t = clock()
        self.plc_state = self._link.state()
        self.call_ms = (clock() - t) * 1000
        if self.plc_state & 0x3F != RUN:
            raise PlcError("The PLC is not running its program, so it does not drive outputs. Check its RUN light")

    # ---------------------------------------------------- reading

    def _read_outputs(self, first=False):
        forced = self._link.forced()
        lost = [LABELS[ch] for ch, n in enumerate(self._names) if not self.bad[ch] and n not in forced]
        if lost and first:
            raise PlcError("The PLC does not keep outputs forced: " + ", ".join(lost))
        if lost:                               # its project was reloaded, or someone removed the forces
            self._bring_up()
            self.note = "The PLC let go of the outputs (was its project reloaded?), so all of them were switched off."
            return
        self.out = [None if self.bad[ch] else forced[n] for ch, n in enumerate(self._names)]

    def _poll(self):
        self._read_outputs()
        got = self._link.read([d["var"] for d in self.cfg["inputs"]])
        self.inp = [None if err or not isinstance(v, (bool, int)) else bool(v) for v, err in got]
        if clock() >= self._next_state:
            self._next_state = clock() + 0.5
            self._check_running()
        self.fresh = clock()

    # ---------------------------------------------------- switching

    def _switch(self, want):
        for ch, on in sorted(want.items(), key=lambda x: x[1]):       # offs first
            if not self.bad[ch]:
                err = self._link.force(self._names[ch], on)
                if err:
                    raise PlcError("The PLC refused to switch %s: %s" % (LABELS[ch], why(err)))
        self._read_outputs()
        self._publish()

    def _all_off(self):
        self._forget_presses()
        # the ones that are on go first
        for ch in sorted(range(16), key=lambda c: self.out[c] is False):
            if not self.bad[ch]:
                self._link.force(self._names[ch], False)
        self._read_outputs()
        if any(self.out):
            raise PlcError("The PLC did not switch everything off. Cut 24 V to the output module")
        self._publish()

    def _forget_presses(self):
        with self._hold_lock:
            self._holds.clear()
        self._until.clear()

    def _do(self, kind, t0, screen, *args):
        if kind == "cfg":
            return self._apply(*args)
        if kind == "gone":
            with self._hold_lock:
                for k in [k for k in self._holds if k[0] is screen]:
                    del self._holds[k]
            return
        if kind == "release":
            with self._hold_lock:
                self._holds.pop((screen, args[0]), None)
            return
        if not self.online:
            return self._hub.tell(screen, "Nothing was switched: no connection to the PLC.")
        if kind == "off":
            self.note = ""
            return self._all_off()
        if kind != "set" and kind != "row" and kind != "press":
            return
        on = kind == "press" or args[1]
        if on and clock() - t0 > STALE_S:
            return self._hub.tell(screen, "The PLC was slow to answer, so that click was ignored. Click again.")
        outs = self.cfg["outputs"]
        self.note = ""
        if kind == "press":
            key, ch = args
            if outs[ch]["type"] != "momentary" or outs[ch]["hidden"] or self.bad[ch]:
                return
            now = clock()
            with self._hold_lock:
                self._holds[(screen, key)] = [ch, now]
            if not self.out[ch]:
                self._until[ch] = now + outs[ch]["min_on"]
                self._switch({ch: True})
            return
        channels = [args[0]] if kind == "set" else range(args[0] * 4, args[0] * 4 + 4)
        want = {ch: on for ch in channels
                if outs[ch]["type"] == "toggle" and not (outs[ch]["hidden"] and on) and not self.bad[ch]}
        if want:
            self._switch(want)

    def _timers(self):
        now = clock()
        silent = self._hub.missed or now - self._hub.heard > SCREEN_TIMEOUT_S
        self._hub.missed = False
        if silent and any(self.out):
            self._all_off()
            self.note = "All outputs were switched off, because no screen was connected."
            print("No screen connected: all outputs off")
            return
        if not self._until:
            return
        with self._hold_lock:
            for k in [k for k, h in self._holds.items() if now - h[1] > HOLD_TIMEOUT_S]:
                del self._holds[k]
            held = {h[0] for h in self._holds.values()}
        off = {ch: False for ch, t in self._until.items() if ch not in held and now >= t}
        if off:
            for ch in off:
                del self._until[ch]
            self._switch(off)

    def _apply(self, rev, new):
        old, self.cfg, self.rev = self.cfg, new, rev
        if not self.online:
            return
        if [o["var"] for o in new["outputs"]] != self._names:
            self._all_off()
            self._bring_up()
            return
        off = {ch: False for ch, (a, b) in enumerate(zip(old["outputs"], new["outputs"]))
               if self.out[ch] and (a["type"] != b["type"] or (b["hidden"] and not a["hidden"]))}
        if off:
            with self._hold_lock:
                for k in [k for k, h in self._holds.items() if h[0] in off]:
                    del self._holds[k]
            for ch in off:
                self._until.pop(ch, None)
            self._switch(off)

    def _finish(self):
        was_on = self.online or any(self.out)
        ok = False
        try:
            if self.online:
                self._all_off()
                self._link.release(self._names)
                ok = not set(self._names) & set(self._link.forced())
        except Exception as e:
            print(e)
        self.online = False
        self.result = ok if was_on else None
        if self._link:
            self._link.close()
        self.done.set()


class Monitor(threading.Thread):
    """
    Reads what is only for display (PLC health, extra variables) over a connection of its
    own, so that nothing it runs into can disturb switching.
    """

    def __init__(self, open_link, ctl):
        super().__init__(daemon=True, name="monitor")
        self._open, self._ctl = open_link, ctl
        self._ask = queue.Queue()
        self._system, self._vars = {}, {}
        self._strikes, self._trying = {}, None
        ctl.data = self.rows

    def rows(self):
        """One [value, error] per data row on the screen."""
        ctl, out = self._ctl, []
        for r in ctl.cfg["data"]:
            src = r["src"]
            if src == "state":
                out.append([_state_text(ctl.plc_state), ""])
            elif src == "var":
                out.append(list(self._vars.get(r["var"], (None, ""))) if r["var"] else [None, "no variable chosen"])
            else:
                out.append([self._system.get(src), ""])
        return out

    def check(self, name, timeout=6):
        """(value, error) of one variable. Used before an output or input is pointed at it."""
        answer = queue.Queue(1)
        self._ask.put((name, answer))
        try:
            return answer.get(timeout=timeout)
        except queue.Empty:
            return None, "no answer"

    def run(self):
        while True:
            if not self._ctl.online:
                self._system, self._vars = {}, {}
                time.sleep(0.2)
                continue
            link = None
            try:
                link = self._open()
                self._watch(link)
            except LoginError:
                return
            except Exception:
                if self._trying:
                    self._strikes[self._trying] = self._strikes.get(self._trying, 0) + 1
            finally:
                if link:
                    link.close()
            self._trying = None
            time.sleep(1)

    def _once(self, what, action):
        """Run something that might break the connection. After two failures it is left alone."""
        if self._strikes.get(what, 0) >= 2:
            return None
        self._trying = what
        result = action()
        self._trying = None
        self._strikes.pop(what, None)
        return result

    def _read_one(self, link, name):
        got = self._once("var " + name, lambda: link.read([name]))
        if got is None:
            return None, "this kind of variable cannot be shown"
        value, err = got[0]
        if err:
            return None, why(err)
        shown = simple(value)
        return (None, "not a single value. Name one member of it") if shown is None and value is not None else (shown, "")

    def _watch(self, link):
        system = dict(self._once("info", link.info) or {})
        known, next_status = set(), 0.0
        while self._ctl.online:
            t = clock()
            if t >= next_status:
                system.update(self._once("status", link.status) or {})
                self._system = dict(system)
                next_status = t + 2
            names = list(dict.fromkeys(r["var"] for r in self._ctl.cfg["data"] if r["var"]))
            fresh = {}
            for n in names:
                if n not in known:
                    fresh[n] = self._read_one(link, n)
                    if not fresh[n][1]:
                        known.add(n)
            batch = [n for n in names if n in known and n not in fresh]
            for n, (value, err) in zip(batch, link.read(batch)):
                fresh[n] = (None, why(err)) if err else (simple(value), "")
            self._vars = fresh
            pause = max(0.4, 3 * (clock() - t))
            try:
                name, answer = self._ask.get(timeout=pause)
                answer.put(self._read_one(link, name))
            except queue.Empty:
                pass


def _state_text(state):
    if state is None:
        return None
    text = {1: "Ready", 2: "Stopped", 3: "Running", 4: "Halted"}.get(state & 0x3F, "Not started")
    for bit, word in ((9, "fatal error"), (7, "error"), (6, "warning"), (10, "stopped by watchdog")):
        if state >> bit & 1:
            return text + ", " + word
    return text
