"""
Everything dev mode can change: names, button types, keys, colors, data rows.

Kept in one JSON file. clean() turns any input into a valid set, so a damaged or
hand-edited file can never stop the program or put it in a state the screen cannot show.
"""
import copy
import json
import os
import re
import threading

LABELS = ["%d%d" % (row, col) for row in range(4) for col in range(4)]     # 00 .. 33

# Terminal 00 is OUT01 / IN01 ... terminal 33 is OUT16 / IN16 (data sheets 2688349, 2688310).
# These are the variable names in the project that is on the PLC now.
OUT_VARS = ["Arp.Plc.Eclr/do_1_OUT%02d" % n for n in range(1, 17)]
IN_VARS = ["Arp.Plc.Eclr/%s_IN%02d" % ("DI" if n < 4 else "di_1", n) for n in range(1, 17)]

TYPES = ("toggle", "momentary")
COLORS = ("amber", "green", "red", "blue", "white")
# What a data row can show besides a PLC variable: source -> (default label, unit)
SOURCES = {
    "state": ("PLC program", ""),
    "project": ("Project", ""),
    "cpu": ("CPU load", "%"),
    "mem": ("Memory used", "%"),
    "temp": ("Board temperature", "\u00b0C"),
    "humidity": ("Board humidity", "%"),
    "delay": ("Response time", "ms"),
    "progmem": ("Program memory used", "%"),
    "datamem": ("Data memory used", "%"),
    "firmware": ("Firmware", ""),
    "article": ("Controller", ""),
    "serial": ("Serial number", ""),
    "var": ("New value", ""),
}
START_ROWS = ("state", "project", "cpu", "mem", "temp", "firmware", "delay")
MAX_ROWS = 40
VAR = re.compile(r"[A-Za-z0-9_./\-\[\]\" ]{1,200}\Z")


def _text(v, limit):
    if not isinstance(v, str):
        return ""
    return " ".join("".join(c if c.isprintable() else " " for c in v).split())[:limit].strip()


def _num(v, low, high, default):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return default
    return min(high, max(low, v))


def _var(v, default):
    v = v.strip() if isinstance(v, str) else ""
    return v if VAR.match(v) else default


def _part(d, key):
    """d[key] as a list of dicts, whatever it really is."""
    items = d.get(key) if isinstance(d, dict) else None
    return [x if isinstance(x, dict) else {} for x in items] if isinstance(items, list) else []


def _sixteen(items, n=16):
    return (items + [{}] * n)[:n]


def clean(raw):
    raw = raw if isinstance(raw, dict) else {}
    # "look" 2: the name was changed for everyone once. After that, dev mode decides again.
    title = _text(raw.get("title"), 40) if raw.get("look") == 2 else ""
    out = {"title": title or "Control-FINAL-FINAL", "look": 2,
           "keys": raw.get("keys") is not False,
           "saved": int(_num(raw.get("saved"), 0, 1e14, 0))}
    used = set()
    outs = []
    for i, o in enumerate(_sixteen(_part(raw, "outputs"))):
        key = o.get("key", str(i) if i < 10 else "")
        if not (isinstance(key, str) and len(key) == 1 and key in "0123456789") or key in used:
            key = ""
        used.add(key)
        outs.append({
            "name": _text(o.get("name"), 40),
            "type": o.get("type") if o.get("type") in TYPES else "toggle",
            "min_on": round(_num(o.get("min_on"), 0, 10, 0.1), 2),
            "key": key,
            "color": o.get("color") if o.get("color") in COLORS else "amber",
            "hidden": o.get("hidden") is True,
            "var": _var(o.get("var"), OUT_VARS[i])})
    names = [o["var"] for o in outs]
    if len(set(names)) < 16:                      # two buttons on one output would fight
        for o, v in zip(outs, OUT_VARS):
            o["var"] = v
    out["outputs"] = outs
    out["inputs"] = [{
        "name": _text(d.get("name"), 40),
        "hidden": d.get("hidden") is True,
        "var": _var(d.get("var"), IN_VARS[i])} for i, d in enumerate(_sixteen(_part(raw, "inputs")))]
    out["rows"] = [{"name": _text(r.get("name"), 24), "hidden": r.get("hidden") is True}
                   for r in _sixteen(_part(raw, "rows"), 4)]
    rows = _part(raw, "data") if "data" in raw else [{"src": s} for s in START_ROWS]
    out["data"] = []
    for r in rows[:MAX_ROWS]:
        src = r.get("src") if isinstance(r.get("src"), str) and r.get("src") in SOURCES else "var"
        label, unit = SOURCES[src]
        out["data"].append({
            "src": src,
            "label": _text(r.get("label"), 40) or label,
            "var": _var(r.get("var"), "") if src == "var" else "",
            "unit": _text(r.get("unit"), 12) if "unit" in r else unit,
            "scale": _num(r.get("scale"), -1e12, 1e12, 1),
            "offset": _num(r.get("offset"), -1e12, 1e12, 0),
            "decimals": int(_num(r.get("decimals"), -1, 6, -1))})      # -1: as it comes
    return out


class Settings:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        raw = None
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            print("Could not read %s (%s). Starting with default names; the old file is kept as %s.bad" % (
                path, e, path))
            try:
                os.replace(path, path + ".bad")
            except OSError:
                pass
        self.now = clean(raw)

    def change(self, m):
        """Apply one change from a screen. Returns the new settings, or raises ValueError(text)."""
        with self._lock:
            new = copy.deepcopy(self.now)
            what, i, put = m.get("what"), m.get("i"), m.get("set")
            if what == "all":
                new = clean(m.get("cfg"))
            elif what == "reset":
                new = clean(None)
            elif what == "general":
                new.update({k: v for k, v in put.items() if k in ("title", "keys")})
            elif what in ("outputs", "inputs", "rows", "data"):
                part = new[what]
                if what == "data" and "add" in m:
                    if len(part) >= MAX_ROWS:
                        raise ValueError("The list is full")
                    part.append({"src": m["add"]})
                elif type(i) is not int or not 0 <= i < len(part):
                    raise ValueError("That item no longer exists")
                elif what == "data" and m.get("remove"):
                    del part[i]
                elif what == "data" and m.get("move") in (-1, 1):
                    j = i + m["move"]
                    if 0 <= j < len(part):
                        part[i], part[j] = part[j], part[i]
                elif isinstance(put, dict):
                    if what == "outputs" and put.get("key"):
                        for o in part:                       # a key belongs to one output
                            o["key"] = "" if o["key"] == put["key"] else o["key"]
                    if what == "data" and "src" in put:
                        part[i] = {"src": put["src"]}        # new source: its own label and unit
                    part[i].update(put)
                else:
                    raise ValueError("Nothing to change")
            else:
                raise ValueError("Unknown setting")
            new["saved"] = m.get("at")                       # the screen's clock: the PLC's is wrong
            new = clean(new)
            self._save(new)
            self.now = new
            return new

    def _save(self, cfg):
        folder = os.path.dirname(self.path)
        os.makedirs(folder, exist_ok=True)
        temp = self.path + ".new"
        try:
            with open(temp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=1, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, self.path)                      # never half a file
        except OSError as e:
            raise ValueError("Could not save (%s)" % e)
