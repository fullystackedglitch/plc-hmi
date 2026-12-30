#!/usr/bin/env python3
"""
Control panel for the AXL F DI16/1 1H and AXL F DO16/1 1H on an AXC F 2152.

    python3 hmi.py --ip 192.168.1.10     on a computer
    python3 hmi.py --sim                 no PLC, simulated
    hmi.py --on-plc / --stop             on the PLC itself (used by start.sh)
    hmi.py --service                     on the PLC, started by its scheduler (see service.py)

What each file does:
    page.html       what you see. Edit it and reload the page
    settings.py     what dev mode can change, and the default names of the PLC variables
    controller.py   the control loop: switching, momentary, everything-off rules
    plc_link.py     the connection to the PLC
    web.py          the web server
    on_plc.py       running in the background on the PLC
    service.py      running on the PLC without any computer: automatic start, clock, internet link

BENCH USE ONLY. This is not a safety function. The E-stop has to work without it.
"""
import argparse
import getpass
import os
import signal
import sys
import threading
import time
import warnings

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "vendor"))
warnings.simplefilter("ignore")

from controller import Controller, Monitor                  # noqa: E402
from plc_link import RscLink, SimLink, SimPlc               # noqa: E402
from settings import IN_VARS, OUT_VARS, Settings            # noqa: E402
from web import Access, App, Hub, make_server               # noqa: E402

VERSION = "2.6"
PORT = 8152
MAC_SETTINGS = os.path.join(os.path.expanduser("~"), ".plc-hmi", "settings.json")


def serve(a, password):
    """Run until told to quit. Returns the exit code: 0 done, 3 wrong password, 4 outputs may still be on."""
    if a.sim:
        plc = SimPlc(OUT_VARS, IN_VARS)
        open_link = lambda: SimLink(plc)
    else:
        hosts = ["127.0.0.1", a.ip] if a.child else [a.ip]
        open_link = lambda: RscLink(hosts, a.user, password)
    mode = "sim" if a.sim else "plc" if a.child else "computer"
    settings = Settings(os.path.join(HERE, "settings.json") if a.child else MAC_SETTINGS)
    hub = Hub()
    ctl = Controller(open_link, settings.now, hub, a.beat_fd)
    access = Access(os.path.join(HERE, "access.json")) if a.child else None
    app = App(settings, ctl, Monitor(open_link, ctl), hub, access)
    try:
        server = make_server(app, hub, mode, "0.0.0.0" if a.child else "127.0.0.1", a.port, VERSION,
                             {"ip": a.ip}, access)
    except OSError:
        print("Port %d is in use. Is an HMI, maybe an older one, still running in another Terminal window?" % a.port)
        print("Quit it there with Ctrl-C. Or use another port: bash start.sh %s --port 8153" % ("--sim" if a.sim else a.ip))
        return 1

    quit_now = threading.Event()
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        signal.signal(getattr(signal, name), lambda *_: quit_now.set())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ctl.start()
    app.monitor.start()

    if not a.child:
        url = "http://localhost:%d/" % a.port
        print("HMI: %s    Ctrl-C to quit (turns all outputs off)" % url)
        if not a.no_browser:
            import webbrowser          # not part of the Python on the PLC
            webbrowser.open(url)
    while not quit_now.wait(0.3):
        if ctl.fatal:
            print("Not retrying, because the PLC locks out repeated wrong passwords. Start again.")
            time.sleep(1)
            return 3
        if ctl.done.is_set():
            break
    result = ctl.stop()
    if not a.child:
        print()                                # after the ^C
    if result:
        print("All outputs off, and the PLC program has them back.")
    elif result is False:
        print("COULD NOT CONFIRM THAT THE OUTPUTS ARE OFF. Remove 24 V from the output module to be sure.")
        return 4
    return 0


def main():
    ap = argparse.ArgumentParser(description="Control panel for the 16 inputs and 16 outputs of an AXC F 2152")
    ap.add_argument("--ip", default="192.168.1.10")
    ap.add_argument("--user", default="admin")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--sim", action="store_true", help="simulate the PLC")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--on-plc", action="store_true", help="start in the background on the PLC")
    ap.add_argument("--service", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--set-web", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--stop", action="store_true", help="stop the one started with --on-plc")
    ap.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--beat-fd", type=int, help=argparse.SUPPRESS)
    a = ap.parse_args()

    if a.service:
        import service
        return service.run(a.ip, a.user, a.port)
    if a.set_web:
        import on_plc
        return on_plc.set_web(sys.stdin.readline().rstrip("\n"))
    if a.on_plc or a.stop:
        import on_plc
        return on_plc.stop() if a.stop else on_plc.start(a.ip, a.user, a.port)
    if a.child:
        password = sys.stdin.readline().rstrip("\n")
    elif a.sim:
        password = None
    else:
        password = os.environ.pop("PLC_PASSWORD", None) or getpass.getpass(
            "PLC password for %s (printed on the front of the controller unless changed): " % a.user)
    return serve(a, password)


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code or 0)                # background threads may be stuck in a dead connection
