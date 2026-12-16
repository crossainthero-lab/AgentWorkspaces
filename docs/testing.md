# Testing

Unit tests need no compositor. Integration tests start real daemons and real apps, and several need a GNOME Shell or labwc. Nothing here has been run for the 0.4.0 correction; see [STATUS.md](../STATUS.md).

## Unit tests (`tests/unit/`)

```bash
timeout 300 python3 -m unittest discover -s tests/unit -t .
```

`test_x11.py` covers the X11 path (`aw/x11.py`) without a compositor.

## Integration tests (`tests/integration/`)

| module | state |
|---|---|
| `common.py` | shared daemon fixture; test daemons must use a throw-away `XDG_DATA_HOME` |
| `test_relay_chrome_real.py` | the relay with Chrome, on a headless labwc upstream |

Test daemons must not run against your live session: set `AW_SHELL_BUS=unix:path=/nonexistent` and an isolated `XDG_DATA_HOME`.

## GNOME extension (isolated headless GNOME Shell)

From `gnome-extension/`. Each harness needs `gnome-shell`, `dbus-daemon`, `glib-compile-schemas` and python3-gi with GTK 4.

| command | what it checks |
|---|---|
| `python3 -I tests/run_native.py --out DIR` | the agent desktop with the real service and apps through the relay |
| `python3 -I tests/run_layers.py --out DIR` | the agent row: overview, popup, navigation, animation, two monitors |
| `python3 -I tests/run_relogin.py --out DIR` | logging out and in, and the lock screen |
| `python3 -I tests/run_isolated.py [--out DIR]` | the extension alone: settings after a crash, lock screen, disable, migration |
| `python3 -I tests/run_x11.py --out DIR [--satellite PATH] [--electron DIR]` | X11 apps on the agent desktop, with real apps in the isolated headless GNOME Shell |

Tiling Shell's `too much recursion` error after a re-enable is ignored by the harnesses only after a disable.

## Acceptance (`tests/acceptance/`)

Acceptance scripts and harness helpers. They have not been rerun for 0.4.0.
