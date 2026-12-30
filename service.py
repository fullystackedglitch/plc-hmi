"""
Runs the HMI on the PLC without any computer.

The PLC's scheduler (cron) looks every minute whether this runs, and starts it if not: after a
power cut, a restart or a crash. It keeps two things going, the HMI and the internet link.
"start.sh --install" sets it up, "start.sh --uninstall" removes it.

Everything starts with all outputs off. In secret/, readable by the admin user only:
    password      the PLC password, which the HMI needs to log in to the PLC program
    tunnel.json   the key of the web address
"""
import email.utils
import fcntl
import http.client
import os
import signal
import subprocess
import sys
import time

import on_plc

HERE = os.path.dirname(os.path.abspath(__file__))
SECRET = os.path.join(HERE, "secret")
PAUSED = os.path.join(HERE, "service.paused")
PID_FILE = os.path.join(HERE, "service.pid")
LOG_FILE = os.path.join(HERE, "service.log")
BUILT = 1798588800                 # Dec 30 2026. A clock before this is wrong
WRONG_PASSWORD_S = 900             # the PLC locks out repeated wrong passwords


def say(text):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + text, flush=True)


def fix_clock(password):
    """
    Secure connections fail while the clock is years off, and this PLC can start that way. Its own time
    service is given two minutes first. Then the time comes from a web server's answer. True = clock usable.
    """
    if time.time() > BUILT:
        return True
    if time.monotonic() - fix_clock.since < fix_clock.patience:
        return False
    try:
        c = http.client.HTTPConnection("www.cloudflare.com", timeout=5)
        c.request("HEAD", "/")
        now = email.utils.parsedate_to_datetime(c.getresponse().getheader("Date")).timestamp()
    except (OSError, ValueError, TypeError, http.client.HTTPException):
        return False                   # no internet yet
    if not BUILT < now < BUILT + 10 * 365 * 86400:
        return False
    r = subprocess.run(["sudo", "-S", "-p", "", "/bin/date", "-u", "-s", "@%d" % now],
                       input=(password + "\n").encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    fix_clock.since, fix_clock.patience = time.monotonic(), 600      # not again and again
    say("The clock was wrong and has been set." if r.returncode == 0 else "The clock is wrong and could not be set.")
    return time.time() > BUILT


fix_clock.since, fix_clock.patience = time.monotonic(), 120


def run(ip, user, port):
    os.chdir(HERE)
    lock = open(os.path.join(HERE, "service.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0                       # already running
    if os.path.exists(PAUSED):
        return 0
    try:
        if os.path.getsize(LOG_FILE) > 200000:
            os.replace(LOG_FILE, LOG_FILE + ".old")
    except OSError:
        pass
    log = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(log, 1)
    os.dup2(log, 2)
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))
    with open(os.path.join(SECRET, "password")) as f:
        password = f.read().rstrip("\n")

    ending = []
    signal.signal(signal.SIGTERM, lambda *_: ending.append(1))
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    say("Started")
    hmi = link = None
    hmi_next = link_next = 0.0
    link_wait, link_since = 5, 0.0
    while not ending:
        now = time.monotonic()
        if hmi:
            pid, status = os.waitpid(hmi, os.WNOHANG)
            if pid:
                hmi, wrong = None, os.waitstatus_to_exitcode(status) == 3
                hmi_next = now + (WRONG_PASSWORD_S if wrong else 5)
                say("The PLC rejected the saved password. Run start.sh --install again." if wrong else "The HMI ended.")
        if link and link.poll() is not None:
            link, link_next = None, now + link_wait
            link_wait = min(link_wait * 2, 120)
            say("The internet link ended. Its messages are in link.log.")
        if link and now - link_since > 300:
            link_wait = 5
        if not hmi and now >= hmi_next:
            on_plc.stop(quiet=True)                         # never two at once
            hmi = os.fork()
            if hmi == 0:
                lock.close()
                os.setsid()
                on_plc._supervise(password, ip, user, port)     # does not return
        if not link and now >= link_next:
            if fix_clock(password):
                link_since, link = now, start_link(port)
            else:
                link_next = now + 5
        time.sleep(1)

    say("Stopping")
    if link:
        link.terminate()
    if hmi:
        os.kill(hmi, signal.SIGTERM)
        for _ in range(80):
            if os.waitpid(hmi, os.WNOHANG)[0]:
                break
            time.sleep(0.25)
        else:
            say("The HMI did not stop in time. OUTPUTS MAY STILL BE ON.")
            on_plc.stop(quiet=True)
    if link:
        try:
            link.wait(10)
        except subprocess.TimeoutExpired:
            link.kill()
    try:
        os.remove(PID_FILE)
    except OSError:
        pass
    return 0


def start_link(port):
    path = os.path.join(HERE, "link.log")
    try:
        if os.path.getsize(path) > 300000:
            os.replace(path, path + ".old")
    except OSError:
        pass
    env = {"HOME": HERE, "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "GOMEMLIMIT": "80MiB", "GOMAXPROCS": "1"}        # the PLC's own work comes first
    with open(path, "a") as out:
        return subprocess.Popen(
            [os.path.join(HERE, "cloudflared"), "tunnel", "--no-autoupdate", "--config", os.path.join(SECRET, "tunnel.yml"),
             "run", "--url", "http://127.0.0.1:%d" % port],
            stdin=subprocess.DEVNULL, stdout=out, stderr=out, env=env, preexec_fn=lambda: os.nice(10))
