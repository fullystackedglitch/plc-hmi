"""
The connection to the PLC.

RscLink   the real one: Phoenix Contact's own protocol (RSC over TLS, TCP port 41100)
SimLink   a stand-in, for trying the screen without a PLC

Outputs are forced. Forcing is the PLC's built-in override: the program on the PLC keeps
running but cannot change a forced output. release() hands the outputs back to it.
"""
import math
import time

RUN = 3                       # PlcState.Running, in the low 6 bits of the state word
CONNECT_TIMEOUT_S = 4         # also the longest any single request may take

# Names the PLC firmware uses for its own health values.
STATUS_IDS = {
    "cpu": "Status.Cpu.0.Load.Percent",
    "mem": "Status.Memory.Usage.Percent",
    "temp": "Status.Board.Temperature.Centigrade",
    "humidity": "Status.Board.Humidity",
    "progmem": "Status.ProgramMemoryIEC.Usage.Percent",
    "datamem": "Status.DataMemoryIEC.Usage.Percent",
}
INFO_IDS = {
    "firmware": "General.Firmware.Version",
    "article": "General.ArticleName",
    "serial": "General.SerialNumber",
}


def clock():
    """Seconds. Unlike time.monotonic(), it keeps counting while a Mac is asleep."""
    return time.clock_gettime(time.CLOCK_MONOTONIC)


class PlcError(Exception):
    """Something the user has to fix. The message is shown on the screen."""


class LoginError(PlcError):
    """Wrong password. Never retried, because the PLC locks out repeated failures."""


def simple(value):
    """Turn a PLC value into something that can be shown, or None."""
    if value is None or isinstance(value, (bool, int, str)):
        return value if not isinstance(value, str) else value[:200]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return None


class RscLink:
    def __init__(self, hosts, user, password):
        """hosts: addresses to try in turn, all of them the same PLC."""
        self._dev = None
        last = None
        for host in hosts:
            try:
                return self._connect(host, user, password)
            except LoginError:
                raise
            except Exception as e:
                last = e
        raise last

    def _connect(self, host, user, password):
        import socket
        import ssl
        from PyPlcnextRsc import Device, ExtraConfigure
        from PyPlcnextRsc.common.objects import RscVariant
        from PyPlcnextRsc.common.tag_type import RscType
        from PyPlcnextRsc.common.transport import rsc_sock
        from PyPlcnextRsc.Arp.Device.Interface.Services import IDeviceInfoService, IDeviceStatusService
        from PyPlcnextRsc.Arp.Plc.Domain.Services import IPlcInfoService, IPlcManagerService, PlcInfoId
        from PyPlcnextRsc.Arp.Plc.Gds.Services import ForceItem, IDataAccessService, IForceService

        # The library pins one cipher per firmware generation. Offer them all instead, so
        # any firmware can negotiate. The PLC certificate is self-signed, so not verified.
        def prepare(sock_self):
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            for ciphers in ("ALL:@SECLEVEL=0", "ALL"):
                try:
                    ctx.set_ciphers(ciphers)
                    break
                except ssl.SSLError:
                    pass
            sock_self._socket = ctx.wrap_socket(socket.socket(socket.AF_INET, socket.SOCK_STREAM))

        rsc_sock.PySSLSocket.prepareSocket = prepare

        config = ExtraConfigure()
        config.timeout = CONNECT_TIMEOUT_S
        self._dev = Device(host, config=config, secureInfoSupplier=lambda: (user, password))
        try:
            self._dev.connect()
        except Exception as e:
            self.close()
            if "Authentication failed" in str(e):
                raise LoginError("The PLC rejected the password for user %s. %s" % (user, e))
            raise
        self._bool = lambda on: RscVariant(bool(on), RscType.Bool)
        self._item = ForceItem
        self._data = IDataAccessService(self._dev)
        self._force = IForceService(self._dev)
        self._plc = IPlcManagerService(self._dev)
        self._status = IDeviceStatusService(self._dev)
        self._info = IDeviceInfoService(self._dev)
        self._project = lambda: IPlcInfoService(self._dev).GetInfo(PlcInfoId.ProjectName).GetValue()

    # ---- used for control

    def state(self):
        return int(self._plc.GetPlcState())

    def read(self, names):
        """[(value, error)] in the order of names. error is "" or the PLC's word for it."""
        if not names:
            return []
        out = []
        for item in self._data.Read(tuple(names)):
            err = item.Error.name
            out.append((item.Value.GetValue(), "") if err == "NONE" else (None, err))
        return out

    def forced(self):
        """{name: bool} of everything forced on the PLC right now."""
        return {i.VariableName: bool(i.ForceValue.GetValue()) for i in self._force.GetVariables()}

    def force(self, name, on):
        """"" or the PLC's word for what went wrong."""
        err = self._force.AddVariable(self._item(name, self._bool(on))).name
        return "" if err == "NONE" else err

    def release(self, names):
        for n in names:
            self._force.RemoveVariable(n)

    # ---- used for the data list only

    def _items(self, service, ids):
        return {k: simple(v.GetValue()) for k, v in zip(ids, service.GetItems(tuple(ids.values())))}

    def status(self):
        return self._items(self._status, STATUS_IDS)

    def info(self):
        out = self._items(self._info, INFO_IDS)
        out["project"] = simple(self._project())
        return out

    def close(self):
        client = getattr(self._dev, "_rscClient", None)
        for step in (lambda: self._dev.dispose(),
                     lambda: client._keep_alive_thread.stop(),
                     lambda: client.socketWrapper._socket.close()):
            try:
                step()
            except Exception:
                pass


class SimPlc:
    """The simulated PLC that every SimLink talks to. Input nn follows output nn."""

    def __init__(self, outputs, inputs):
        self.v = {n: False for n in outputs + inputs}
        self.loop = dict(zip(outputs, inputs))
        self.force = {}
        self.t0 = time.monotonic()
        self.state = RUN
        self.fail = False         # tests: every request fails
        self.delay = 0.0          # tests: every request takes this long

    def tick(self):
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise OSError("simulated link loss")
        for out, inp in self.loop.items():
            self.v[inp] = self.v[out] = self.force.get(out, False)
        t = time.monotonic() - self.t0
        self.v["Arp.Plc.Eclr/DemoPressure"] = round(120 + 35 * math.sin(t / 4), 2)
        return t


class SimLink:
    def __init__(self, plc):
        self.p = plc
        plc.tick()

    def state(self):
        self.p.tick()
        return self.p.state

    def read(self, names):
        self.p.tick()
        return [(self.p.v[n], "") if n in self.p.v else (None, "NotExists") for n in names]

    def forced(self):
        self.p.tick()
        return dict(self.p.force)

    def force(self, name, on):
        self.p.tick()
        if name not in self.p.v:
            return "NotExists"
        self.p.force[name] = bool(on)
        return ""

    def release(self, names):
        self.p.tick()
        for n in names:
            self.p.force.pop(n, None)

    def status(self):
        t = self.p.tick()
        return {"cpu": int(27 + 6 * math.sin(t / 5)), "mem": 48, "temp": int(41 + 2 * math.sin(t / 30)),
                "humidity": 22, "progmem": 3, "datamem": 5}

    def info(self):
        self.p.tick()
        return {"firmware": "Simulator", "article": "AXC F 2152", "serial": "0000000000", "project": "Simulator"}

    def close(self):
        pass
