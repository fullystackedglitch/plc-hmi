"""
Runs the HMI in the background on the PLC.

A supervisor process starts the HMI and watches it. If the HMI crashes or hangs, it is
started again, and starting always begins with every output off. The PLC password is only
ever held in memory, so after a power cut the HMI has to be started again from a computer.
"""
import json
import os
import select
import signal
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PID_FILE = os.path.join(HERE, "hmi.pid")
LOG_FILE = os.path.join(HERE, "hmi.log")
HANG_S = {b"0": 15, b"1": 6}      # silent this long = hung. b"1": outputs are on


def _ours(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return b"hmi.py" in f.read()
    except OSError:
        return False


def _pids():
    try:
        with open(PID_FILE) as f:
            return [p for p in map(int, f.read().split()) if _ours(p)]
    except (OSError, ValueError):
        return []


def _alive(port):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open("http://127.0.0.1:%d/alive" % port, timeout=3) as r:
            return json.load(r)
    except (OSError, ValueError):
        return None


def _log_tail(n):
    try:
        with open(LOG_FILE, errors="replace") as f:
            return f.read().splitlines()[-n:]
    except OSError:
        return []


def set_web(web, quiet=False):
    """The web page password: a new one, "keep" for the one of last time, or "" for no internet access."""
    from web import Access
    access = Access(os.path.join(HERE, "access.json"))
    if web == "keep" and not access.web_on:
        print("There is no earlier web page password on this PLC. Run it again and choose one.")
        return 1
    if web != "keep":
        access.set_web(web)
    if not quiet:
        print("CODE " + access.code)
    return 0


def start(ip, user, port):
    password = sys.stdin.readline().rstrip("\n")
    web = sys.stdin.readline().rstrip("\n")          # empty: no internet access. "keep": the password of last time
    if stop(quiet=True) == 4:
        print("The HMI that was already running could not confirm that the outputs are off.")
    if set_web(web, quiet=True):
        return 1
    if os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            _supervise(password, ip, user, port)
        os._exit(0)
    os.wait()
    state = None
    for _ in range(80):
        time.sleep(0.5)
        state = _alive(port)
        if state and state["online"]:
            with open(os.path.join(HERE, "access.json")) as f:
                print("CODE " + json.load(f)["code"])
            return 0
        if not state and _ >= 10 and not _pids():
            break
    if state:
        print("The HMI runs on the PLC but has no connection to the PLC program yet: " + state["message"])
        print("CODE " + json.load(open(os.path.join(HERE, "access.json")))["code"])
        return 0
    print("The HMI did not start on the PLC. Its log says:")
    print("\n".join("  " + line for line in _log_tail(12)))
    return 1


def stop(quiet=False):
    pids = _pids()
    if not pids:
        if not quiet:
            print("The HMI is not running on the PLC.")
        return 0
    os.kill(pids[0], signal.SIGTERM)
    for _ in range(60):
        time.sleep(0.25)
        if not _pids():
            break
    else:
        for p in pids:
            os.kill(p, signal.SIGKILL)
        print("The HMI did not answer and was killed. OUTPUTS MAY STILL BE ON.")
        return 4
    last = (_log_tail(1) or [""])[0]
    if not quiet or "COULD NOT" in last:
        print("Stopped. " + last)
    return 4 if "COULD NOT" in last else 0


def _supervise(password, ip, user, port):
    os.chdir(HERE)
    try:
        if os.path.getsize(LOG_FILE) > 200000:
            os.replace(LOG_FILE, LOG_FILE + ".old")
    except OSError:
        pass
    log = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.dup2(log, 1)
    os.dup2(log, 2)
    try:
        os.nice(5)                     # the PLC's own work comes first
    except OSError:
        pass
    child, stopping, code = None, [], 0

    def on_term(*_):
        stopping.append(1)
        if child:
            child.send_signal(signal.SIGTERM)

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    print("--- started", flush=True)
    while not stopping:
        beat_in, beat_out = os.pipe()
        os.set_blocking(beat_out, False)
        child = subprocess.Popen(
            [sys.executable, "-u", os.path.join(HERE, "hmi.py"), "--child", "--ip", ip, "--user", user,
             "--port", str(port), "--beat-fd", str(beat_out)], stdin=subprocess.PIPE, pass_fds=(beat_out,))
        os.close(beat_out)
        with open(PID_FILE, "w") as f:
            f.write("%d %d" % (os.getpid(), child.pid))
        child.stdin.write((password + "\n").encode())
        child.stdin.close()
        if stopping:
            child.send_signal(signal.SIGTERM)
        last = b"0"
        while True:
            ready, _, _ = select.select([beat_in], [], [], HANG_S[last])
            if not ready:
                print("The HMI hung and is started again.", flush=True)
                child.kill()
                break
            beats = os.read(beat_in, 1000)
            if not beats:
                break                  # it ended
            last = beats[-1:]
        os.close(beat_in)
        code = child.wait()
        if code in (0, 3, 4):
            break
        if os.path.getsize(LOG_FILE) > 500000:
            os.ftruncate(1, 0)         # crashing over and over must not fill the PLC's memory
        time.sleep(1)
    try:
        os.remove(PID_FILE)
    except OSError:
        pass
    os._exit(code if code in (3, 4) else 0)
