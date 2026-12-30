# PLC HMI

A web control panel for a Phoenix Contact AXC F 2152 with one AXL F DI16/1 and one AXL F DO16/1 module.
Built by UATXcavators, a student tunnelling team. Runs on a Mac, or on the PLC by itself.

> **Bench use only. This is not a safety function.** The E-stop has to work without it.
> Anyone who can switch outputs over the internet cannot see who is near the machine.

## Try it without a PLC

    bash start.sh --sim

## With a PLC

    bash start.sh 192.168.1.10             # on this Mac
    bash start.sh --on-plc 192.168.1.10    # on the PLC, for anything on the same network

Use your own PLC's address. Scripts ask for passwords when they run; none are stored in this repository.

## On the internet

Needs `cloudflared` and a domain on Cloudflare.

    bash start.sh --web-address panel.example.com    # once
    bash start.sh --install 192.168.1.10             # runs on the PLC, also after a power cut
    bash start.sh --uninstall 192.168.1.10

- `/` shows the live panel to anyone. They cannot switch anything.
- `/admin` asks for the admin password and gives full control.
- **Guests** makes temporary codes that let someone switch outputs until the code ends.

If no page that may switch is open, every output goes off after about 2 seconds.

## Files

| File | What it does |
| --- | --- |
| `page.html` | The page |
| `web.py` | Web server, sign-in and guest codes |
| `controller.py` | Control loop: switching, momentary buttons, everything-off rules |
| `plc_link.py` | Connection to the PLC |
| `settings.py` | Names and types of the inputs and outputs |
| `on_plc.py`, `service.py` | Running on the PLC |
| `start.sh` | Starts and installs everything |

`access.json`, `settings.json` and `secret/` are made while it runs. They hold keys and are ignored by git.

## Included software

- `vendor/PyPlcnextRsc`: Phoenix Contact, MIT, with small changes (see its `LICENSE`)
- `plc-python.tar.gz`: Python for ARM, PSF License (inside the archive)
- `plc-cloudflared.gz`: Cloudflare's `cloudflared` for ARM, Apache License 2.0
