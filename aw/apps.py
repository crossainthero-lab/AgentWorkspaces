"""Discover launchable graphical applications (freedesktop .desktop entries) so an agent can answer
"open my browser / a text editor / the file manager" without the user supplying a command.

Pure functions, no daemon access. The result is only a list of argv arrays; launching goes through the
daemon (`workspace.launch`), which starts the program as the user in the agent's own workspace.
"""
from __future__ import annotations

import os
import re
import shlex
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

# Words an agent (or a user) uses, mapped to desktop-entry categories / MIME types.
ROLES = {
    "browser": ("WebBrowser",),
    "web browser": ("WebBrowser",),
    "internet": ("WebBrowser",),
    "editor": ("TextEditor",),
    "text editor": ("TextEditor",),
    "notepad": ("TextEditor",),
    "files": ("FileManager",),
    "file manager": ("FileManager",),
    "file browser": ("FileManager",),
    "calculator": ("Calculator",),
    "terminal": ("TerminalEmulator",),
    "image viewer": ("Viewer",),
}
ROLE_ALIAS = {"web browser": "browser", "internet": "browser", "editor": "text editor", "notepad": "text editor",
              "files": "file manager", "file browser": "file manager"}
# Well-known defaults win over exotic matches (e.g. a privacy browser fork, an emulator front end).
PREFERRED = {
    "browser": ("google-chrome", "chromium", "firefox"),
    "text editor": ("org.gnome.texteditor", "gnome-text-editor", "gedit", "org.gnome.gedit", "kate", "mousepad"),
    "file manager": ("org.gnome.nautilus", "nautilus", "nemo", "thunar", "dolphin"),
    "calculator": ("org.gnome.calculator", "gnome-calculator", "kcalc"),
}
CHROMIUM_FLAGS = ["--ozone-platform=wayland", "--no-first-run", "--no-default-browser-check"]
FIELD_CODE = re.compile(r"%[a-zA-Z%]")


def _dirs() -> List[str]:
    home = os.path.expanduser("~")
    data = os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
    dirs = (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    return [os.path.join(d, "applications") for d in [data, *dirs] if d]


def parse_desktop_text(app_id: str, text: str) -> Optional[Dict]:
    """The launchable application described by the contents of a .desktop file, or None."""
    entry: Dict[str, str] = {}
    section = None
    for line in text.split("\n"):
        line = line.strip()
        if line.startswith("["):
            section = line
            continue
        if section != "[Desktop Entry]" or "=" not in line or line.startswith("#"):
            continue
        k, _, v = line.partition("=")
        if "[" not in k:                       # skip localised keys
            entry[k.strip()] = v.strip()
    if entry.get("Type") != "Application" or entry.get("NoDisplay") == "true" or entry.get("Hidden") == "true":
        return None
    if entry.get("Terminal") == "true" or not entry.get("Exec") or not entry.get("Name"):
        return None
    try:
        argv = [a for a in shlex.split(FIELD_CODE.sub("", entry["Exec"])) if a]
    except ValueError:
        return None
    if not argv:
        return None
    return {"id": app_id, "name": entry["Name"], "argv": argv,
            "categories": [c for c in entry.get("Categories", "").split(";") if c],
            "comment": entry.get("Comment", ""), "icon": entry.get("Icon", ""), "mime": [m for m in entry.get("MimeType", "").split(";") if m]}


def list_apps_from(entries: Iterable[Tuple[str, str]], deny: Optional[List[str]] = None) -> List[Dict]:
    """Apps from (id, file contents) pairs in order of precedence: the first entry of an id wins, even when it hides
    the application. `deny` is a list of substrings matched against id, name and argv[0]."""
    deny = [d.strip().lower() for d in (deny if deny is not None else
                                        os.environ.get("AW_APP_DENY", "").split(",")) if d.strip()]
    seen, out = set(), []
    for app_id, text in entries:
        if app_id in seen:
            continue
        seen.add(app_id)
        e = parse_desktop_text(app_id, text)
        if not e:
            continue
        hay = " ".join([e["id"], e["name"], e["argv"][0]]).lower()
        if any(x in hay for x in deny):
            continue
        out.append(e)
    return out


def _read_entries(dirs: List[str]) -> Iterator[Tuple[str, str]]:
    for d in dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            if not n.endswith(".desktop"):
                continue
            try:
                with open(os.path.join(d, n), encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                text = ""
            yield n[:-len(".desktop")], text


def list_apps(deny: Optional[List[str]] = None, dirs: Optional[List[str]] = None) -> List[Dict]:
    """All launchable apps of the host."""
    return list_apps_from(_read_entries(dirs or _dirs()), deny)


def find_app(query: str, apps: Optional[List[Dict]] = None) -> Optional[Dict]:
    """Resolve 'browser', 'Text Editor', 'nautilus', 'org.gnome.TextEditor' to one app, or None."""
    apps = apps if apps is not None else list_apps()
    q = query.strip().lower()
    if not q:
        return None
    for key in (lambda a: a["id"].lower(), lambda a: a["name"].lower(), lambda a: os.path.basename(a["argv"][0]).lower()):
        hit = [a for a in apps if key(a) == q]
        if hit:
            return hit[0]
    q = ROLE_ALIAS.get(q, q)
    plain = [a for a in apps if not any(x.startswith(("--app=", "--profile-directory")) for x in a["argv"])]
    for want in PREFERRED.get(q, ()):
        for key in (lambda a: a["id"].lower(), lambda a: os.path.basename(a["argv"][0]).lower()):
            for a in plain:
                if key(a) == want:
                    return a
    cats = ROLES.get(q)
    if cats:
        hit = [a for a in apps if any(c in a["categories"] for c in cats)]
        # prefer well-known default apps over exotic ones: shortest name first, stable otherwise
        hit.sort(key=lambda a: (len(a["name"]), a["name"]))
        if hit:
            return hit[0]
    hit = [a for a in apps if q in a["name"].lower()] or [a for a in apps if q in a["id"].lower()]
    return hit[0] if len(hit) == 1 else (sorted(hit, key=lambda a: len(a["name"]))[0] if hit else None)


def launch_argv(app: Dict) -> List[str]:
    """argv to start `app`. Chromium-family browsers get the flags that make them Wayland-native and skip the
    first-run dialogs; they still use the user's own profile."""
    argv = list(app["argv"])
    if os.path.basename(argv[0]) in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        argv += [f for f in CHROMIUM_FLAGS if f not in argv]
    return argv
