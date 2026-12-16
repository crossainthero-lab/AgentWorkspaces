"""Opt-in, reversible per-agent integration.

Claude Code, Codex and Antigravity are registered through THEIR OWN official `mcp add` / `mcp remove` command.
Hermes is registered by a marked text block (its `mcp add` rewrites the whole config file, which cannot be undone byte
for byte). Never globally: one agent at a time, only when asked, and `uninstall` removes exactly what `install` added.

  agent-workspaces integrate claude-code install --workspace research
  agent-workspaces integrate claude-code status
  agent-workspaces integrate claude-code uninstall
  agent-workspaces integrate codex install --local-provider NAME

`install` is idempotent and is also the upgrade step. Besides the registration it allows this one MCP server's tools to
run without a prompt (Claude Code, Codex; --no-auto-approve skips that). `--local-provider` routes a Codex model
provider through the loopback shim (aw/codex_shim.py). --dry-run writes nothing.

Nothing here touches screenshot tools, DISPLAY variables or any other computer-use integration.
"""
from __future__ import annotations

import copy
import glob
import hashlib
import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Set, Tuple

from . import paths
from .client import ApiError, Client

NAME = "agent-workspaces"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

from .mcp import INSTRUCTIONS as _MCP_INSTRUCTIONS  # noqa: E402  (single source of the rule text)

INSTRUCTIONS = "## Graphical computer use: AgentWorkspaces\n\n" + _MCP_INSTRUCTIONS + "\n"

SKILL_MD = """---
name: agent-workspaces
description: Use whenever the user asks to open or use a graphical app, a website or browser, a text editor, the file manager, to take or inspect a screenshot, to click/type in any window, or when a task needs a separate Linux machine to install and run things. Operates your own AgentWorkspaces (separate headless desktops with a terminal), never the user's personal desktop.
---

""" + INSTRUCTIONS

AGENTS = {
    "claude-code": {"bin": "claude", "kind": "claude-code"},
    "codex": {"bin": "codex", "kind": "codex"},
    "antigravity": {"bin": "agy", "kind": "antigravity"},
    "hermes": {"bin": "hermes", "kind": "hermes"},
}


# --------------------------------------------------------------------------- config files and install records
# The install records (guard-state.json, named after the retired guard) hold what install changed, so that uninstall
# can undo exactly that. Keys this version does not know are ignored and kept; other products' files are never touched.
OVERRIDE: Dict[str, str] = {}      # `integrate ... --config PATH` (testing): agent -> its settings / config file


def claude_settings_path() -> str:
    if OVERRIDE.get("claude-code"):
        return OVERRIDE["claude-code"]
    d = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(d, "settings.json")


def hermes_home() -> str:
    return os.environ.get("HERMES_HOME") or os.path.join(os.path.expanduser("~"), ".hermes")


def hermes_config_path() -> str:
    if OVERRIDE.get("hermes"):
        return OVERRIDE["hermes"]
    return os.path.join(hermes_home(), "config.yaml")


def _load(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _write_text(path: str, text: str) -> None:
    """Atomic replace that keeps the file's mode, its line endings and, for a symlinked config, the link."""
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".aw-tmp"
    with open(tmp, "w", newline="") as f:
        f.write(text)
    try:
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
    except OSError:
        pass
    os.replace(tmp, path)


def _json_text(path: str, data: Any) -> str:
    """`data` as JSON in the indentation and final newline that the file at `path` already has."""
    try:
        with open(path) as f:
            old = f.read()
    except OSError:
        old = ""
    m = re.search(r"^([ \t]+)\S", old, re.M)
    return json.dumps(data, indent=m.group(1) if m else 2, ensure_ascii=False) + ("" if old and not old.endswith("\n") else "\n")


def _dump(path: str, data: Dict[str, Any]) -> None:
    _write_text(path, _json_text(path, data))


def _state_path() -> str:
    return os.path.join(paths.config_dir(), "guard-state.json")


def _state_get(key: str) -> List[str]:
    try:
        with open(_state_path()) as f:
            return list(json.load(f).get(key, []))
    except (OSError, ValueError, AttributeError):
        return []


def _state_set(key: str, value: List[str]) -> None:
    sp = _state_path()
    try:
        with open(sp) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if value:
        data[key] = value
    else:
        data.pop(key, None)
    if data:
        os.makedirs(os.path.dirname(sp), exist_ok=True)
        with os.fdopen(os.open(sp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(data, f, indent=2)
    elif os.path.exists(sp):
        os.remove(sp)


# --------------------------------------------------------------------------- Claude Code: tools without a prompt
AUTO_APPROVE = "mcp__agent-workspaces"      # every tool of this MCP server, and of no other
_ALLOW_FLAG = "allow:" + AUTO_APPROVE


def _drop_allow(d: Dict[str, Any], flags: List[str]) -> bool:
    """Remove our permissions.allow entry from `d` (only if we added it). True when something was removed."""
    perms = d.get("permissions")
    allow = perms.get("allow") if isinstance(perms, dict) else None
    if _ALLOW_FLAG not in flags or not isinstance(allow, list) or AUTO_APPROVE not in allow:
        return False
    allow.remove(AUTO_APPROVE)
    if not allow and "permissions.allow" in flags:
        del perms["allow"]
    return True


def _claude_auto_on() -> bool:
    try:
        d = _load(claude_settings_path()) or {}
    except ValueError:
        return False
    perms = d.get("permissions")
    allow = perms.get("allow") if isinstance(perms, dict) else None
    return isinstance(allow, list) and AUTO_APPROVE in allow


def claude_auto_approve(on: bool = True, dry: bool = False) -> List[str]:
    """Add (or, with on=False, take back) the permissions.allow entry that lets this one MCP server run without a
    prompt. Only what we added is ever removed; the rest of settings.json is left as it was."""
    path = claude_settings_path()
    d = _load(path)
    existed = d is not None
    d = d or {}
    key = "claude:" + path
    flags = _state_get(key)
    perms = d.get("permissions")
    allow = perms.get("allow") if isinstance(perms, dict) else None
    if not on:
        if not _drop_allow(d, flags):
            return []
        if not d.get("permissions") and "permissions" in flags:
            d.pop("permissions", None)
        if dry:
            return [f"would remove {AUTO_APPROVE} from permissions.allow in {path}"]
        if "file" in flags and not d:
            os.remove(path)
        else:
            _dump(path, d)
        _state_set(key, [f for f in flags if f != _ALLOW_FLAG])
        return [f"{path}: removed {AUTO_APPROVE} from permissions.allow"]
    if (perms is not None and not isinstance(perms, dict)) or (allow is not None and not isinstance(allow, list)):
        return [f"{path}: permissions.allow has an unexpected shape; add \"{AUTO_APPROVE}\" to it yourself"]
    if allow and AUTO_APPROVE in allow:
        return [f"{path}: {AUTO_APPROVE} is already allowed"]
    if dry:
        return [f"would add {AUTO_APPROVE} to permissions.allow in {path} (--no-auto-approve skips this)"]
    created = [] if existed else ["file"]
    if perms is None:
        perms = d["permissions"] = {}
        created.append("permissions")
    if allow is None:
        allow = perms["allow"] = []
        created.append("permissions.allow")
    allow.append(AUTO_APPROVE)
    _dump(path, d)
    _state_set(key, sorted(set(flags) | set(created) | {_ALLOW_FLAG}))
    return [f"{path}: the agent-workspaces tools are allowed without a prompt (permissions.allow: {AUTO_APPROVE})"]



def server_command() -> List[str]:
    return [sys.executable, os.path.join(ROOT, "bin", "agent-workspaces"), "mcp"]


def add_command(agent: str, workspace: Optional[str], extra_env: Optional[Dict[str, str]] = None) -> List[str]:
    kind = AGENTS[agent]["kind"]
    # AW_BASE_DIR is explicit so that the MCP server finds the same daemon as the agent itself
    envs = [f"AW_AGENT_KIND={kind}", f"AW_BASE_DIR={paths.base_dir()}"] + ([f"AW_WORKSPACE={workspace}"] if workspace else [])
    envs += [f"{k}={v}" for k, v in (extra_env or {}).items() if k not in {e.split("=", 1)[0] for e in envs}]
    exe = AGENTS[agent]["bin"]
    cmd = server_command()
    if agent == "claude-code":
        return [exe, "mcp", "add", "--scope", "user", NAME, *sum((["-e", e] for e in envs), []), "--", *cmd]
    if agent == "codex":
        return [exe, "mcp", "add", *sum((["--env", e] for e in envs), []), NAME, "--", *cmd]
    if agent == "antigravity":
        return [exe, "mcp", "add", *sum((["--env", e] for e in envs), []), NAME, "--", *cmd]
    if agent == "hermes":
        return [exe, "mcp", "add", NAME, "--command", cmd[0], "--env", *envs, "--args", *cmd[1:]]
    raise KeyError(agent)


def remove_command(agent: str) -> List[str]:
    exe = AGENTS[agent]["bin"]
    if agent == "claude-code":
        return [exe, "mcp", "remove", "--scope", "user", NAME]
    return [exe, "mcp", "remove", NAME]


def list_command(agent: str) -> List[str]:
    return [AGENTS[agent]["bin"], "mcp", "list"]


# Where each agent keeps user-level skills (SKILL.md folders). Antigravity and Hermes are not listed: which of their
# several skill folders the agent reads was not verified, so only their MCP server is registered.
SKILL_ROOT = {"claude-code": ".claude/skills", "codex": ".codex/skills"}
CONFIG_DIR_ENV = {"claude-code": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}


BLOCK_BEGIN = "<!-- agent-workspaces:begin (managed by `agent-workspaces integrate`; removed by uninstall) -->"
BLOCK_END = "<!-- agent-workspaces:end -->"
# Global memory/rules files, for agents that read one (Antigravity: ~/.gemini/GEMINI.md, see its changelog).
RULES_FILE = {"antigravity": ".gemini/GEMINI.md", "hermes": "SOUL.md"}   # hermes: relative to $HERMES_HOME (default ~/.hermes)


def managed_block(text: str) -> str:
    return f"{BLOCK_BEGIN}\n{text.strip()}\n{BLOCK_END}\n"


def rules_path(agent: str, home: Optional[str] = None) -> Optional[str]:
    rel = RULES_FILE.get(agent)
    if not rel:
        return None
    if agent == "hermes":
        return os.path.join(home or os.environ.get("HERMES_HOME") or os.path.join(os.path.expanduser("~"), ".hermes"), rel)
    return os.path.join(home or os.path.expanduser("~"), rel)


def _install_rules(agent: str, dry: bool) -> Optional[str]:
    rp = rules_path(agent)
    if not rp:
        return None
    existed = os.path.exists(rp)
    cur = open(rp).read() if existed else ""
    a, b = cur.find(BLOCK_BEGIN), cur.find(BLOCK_END)
    if a >= 0:
        new = cur[:a] + managed_block(INSTRUCTIONS).rstrip("\n") + cur[b + len(BLOCK_END):] if b > a else cur
        if new == cur:
            return f"{rp} already has the managed block; left untouched"
        if dry:
            return f"would update the managed block in {rp}"
        with open(rp, "w") as f:
            f.write(new)
        return f"{rp}: managed block updated"
    if dry:
        return f"would append a managed block to {rp}"
    nl = bool(cur) and not cur.endswith("\n")
    os.makedirs(os.path.dirname(rp), exist_ok=True)
    with open(rp, "w") as f:
        f.write(cur + ("\n" if nl else "") + managed_block(INSTRUCTIONS))
    # remember what we did to the file so that uninstall restores the original bytes exactly
    _state_set("rules:" + rp, (["created"] if not existed else ["existed"]) + (["added-newline"] if nl else []))
    return f"appended a managed block to {rp} (removed again by 'uninstall'; the rest of the file is untouched)"


def _remove_rules(agent: str) -> None:
    rp = rules_path(agent)
    if not rp or not os.path.exists(rp):
        return
    cur = open(rp).read()
    a, b = cur.find(BLOCK_BEGIN), cur.find(BLOCK_END)
    if a < 0 or b < 0:
        return
    flags = _state_get("rules:" + rp)
    rest = cur[:a] + cur[b + len(BLOCK_END) + 1:]              # the block is BEGIN..END plus one newline
    if "added-newline" in flags and rest.endswith("\n"):
        rest = rest[:-1]
    if not rest.strip() and ("created" in flags or not flags):
        os.remove(rp)
    else:
        open(rp, "w").write(rest)
    _state_set("rules:" + rp, [])


# --- Hermes: register the MCP server by a TEXT edit of config.yaml. `hermes mcp add` rewrites the whole file (it migrated 44
# lines of defaults on a copy of a real config), so it could never be undone byte-for-byte; a marked block can.
MCP_BEGIN = "  # >>> agent-workspaces MCP server (managed by `agent-workspaces integrate hermes install`, removed by uninstall) >>>"
MCP_END = "  # <<< agent-workspaces MCP server <<<"


def _hermes_cfg() -> str:
    return hermes_config_path()


def hermes_mcp_block(workspace: Optional[str]) -> str:
    import json as _j
    cmd = server_command()
    env = {"AW_AGENT_KIND": "hermes", "AW_BASE_DIR": paths.base_dir()}
    if workspace:
        env["AW_WORKSPACE"] = workspace
    lines = [MCP_BEGIN, f"  {NAME}:", f"    command: {_j.dumps(cmd[0])}", "    args:"]
    lines += [f"    - {_j.dumps(a)}" for a in cmd[1:]]
    lines += ["    env:"] + [f"      {k}: {_j.dumps(v)}" for k, v in env.items()] + [MCP_END]
    return "\n".join(lines) + "\n"


def hermes_mcp_install(workspace: Optional[str], dry: bool) -> Optional[str]:
    """Returns a message, or None when the text edit is not possible (the caller falls back to `hermes mcp add`)."""
    path = _hermes_cfg()
    existed = os.path.exists(path)
    try:
        txt = open(path).read()
    except OSError:
        txt = ""
    if MCP_BEGIN in txt:
        return f"{path}: the MCP server block is already there"
    if re.search(rf"^\s+{re.escape(NAME)}\s*:", txt, re.M) and re.search(r"^mcp_servers\s*:", txt, re.M):
        return f"{path}: an `{NAME}` MCP server is already configured (not by this installer); left untouched"
    lines = txt.split("\n")
    block = hermes_mcp_block(workspace)
    idx = next((i for i, l in enumerate(lines) if re.match(r"^mcp_servers\s*:\s*$", l)), None)
    if idx is None:
        if re.search(r"^mcp_servers\s*:", txt, re.M):
            return None                                   # inline form (`mcp_servers: {}`): let hermes do it
        added_nl = bool(txt) and not txt.endswith("\n")
        new = txt + ("\n" if added_nl else "") + "mcp_servers:\n" + block
        if not dry:
            _state_set("hermes-mcp", ["created-section"] + (["added-newline"] if added_nl else [])
                                     + ([] if existed else ["created-file"]))
    else:
        end = len(lines)
        for j in range(idx + 1, len(lines)):
            if lines[j].strip() and not lines[j].startswith((" ", "\t")) and not lines[j].startswith("#"):
                end = j
                break
        last = max((j for j in range(idx + 1, end) if lines[j].startswith((" ", "\t")) and lines[j].strip()), default=idx)
        ins = block.rstrip("\n").split("\n")
        lines[last + 1:last + 1] = ins
        new = "\n".join(lines)
        added_nl = False
    if dry:
        return f"would add a marked MCP server block to {path} (text edit; `hermes mcp add` is not used because it rewrites the whole file)"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").write(new)
    return f"{path}: MCP server block added (text edit, exactly reversible)"


def hermes_mcp_uninstall(dry: bool) -> Optional[str]:
    path = _hermes_cfg()
    try:
        txt = open(path).read()
    except OSError:
        return None
    a, b = txt.find(MCP_BEGIN), txt.find(MCP_END)
    if a < 0 or b < a:
        return None
    # remove whole lines from the BEGIN line to the END line (inclusive)
    line_start = txt.rfind("\n", 0, a) + 1
    line_end = txt.find("\n", b)
    line_end = len(txt) if line_end < 0 else line_end + 1
    new = txt[:line_start] + txt[line_end:]
    flags = _state_get("hermes-mcp")
    if "created-section" in flags and new.endswith("mcp_servers:\n"):
        new = new[:-len("mcp_servers:\n")]               # we created the section: take it out again
        if "added-newline" in flags and new.endswith("\n"):
            new = new[:-1]
    if not dry:
        if "created-file" in flags and not new.strip():
            os.remove(path)                                # the file did not exist before install
        else:
            open(path, "w").write(new)
        _state_set("hermes-mcp", [])
    return f"{path}: MCP server block removed"


def skill_path(agent: str = "claude-code", home: Optional[str] = None) -> Optional[str]:
    rel = SKILL_ROOT.get(agent)
    if not rel:
        return None
    moved = os.environ.get(CONFIG_DIR_ENV[agent]) if home is None else None      # the agent then looks there
    if moved:
        return os.path.join(moved, "skills", NAME, "SKILL.md")
    return os.path.join(home or os.path.expanduser("~"), rel, NAME, "SKILL.md")


def _is_generated_skill(text: str) -> bool:
    """A SKILL.md written by this or an earlier version of the installer."""
    front = re.match(r"---\n(.*?)\n---\n", text, re.S)
    return bool(front and re.search(rf"^name:\s*{NAME}\s*$", front.group(1), re.M)
                and "\n## Graphical computer use: AgentWorkspaces\n" in text)


def _write_skill(agent: str, dry: bool) -> Optional[str]:
    sp = skill_path(agent)
    if not sp:
        return None
    if os.path.exists(sp):
        with open(sp, errors="replace") as f:
            cur = f.read()
        if cur == SKILL_MD or not _is_generated_skill(cur):
            return f"{sp} already exists; left untouched"
        if dry:
            return f"would update {sp} (written by an earlier version)"
    elif dry:
        return f"would write {sp}"
    os.makedirs(os.path.dirname(sp), exist_ok=True)
    with open(sp, "w") as f:
        f.write(SKILL_MD)
    return f"wrote {sp} (removed again by 'uninstall' if unchanged)"


# --------------------------------------------------------------------------- Codex: server settings in config.toml
SHIM_LISTEN = "127.0.0.1:18787"                 # also in packaging/agent-workspaces-codex-shim.socket
SHIM_URL = f"http://{SHIM_LISTEN}/v1"
SHIM_UNITS = ("agent-workspaces-codex-shim.socket", "agent-workspaces-codex-shim.service")
CODEX_KEYS = ("default_tools_approval_mode", "tool_timeout_sec", "env_vars")
_BASE_URL = re.compile(r"""^(\s*(?:base_url|"base_url"|'base_url')\s*=\s*)("(?:[^"\\\n]|\\.)*"|'[^'\n]*')"""
                       r"""([^\r\n]*)(\r?\n?)$""")


class IntegrationError(Exception):
    pass


def codex_home() -> str:
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def codex_config() -> str:
    return os.path.join(codex_home(), "config.toml")


def _read(path: str) -> Optional[str]:
    try:
        with open(path, newline="") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _table_of(line: str) -> Optional[Tuple[str, ...]]:
    """The key path of a TOML table header line, or None."""
    if not line.lstrip().startswith("["):
        return None
    try:
        node: Any = tomllib.loads(line.strip())
    except tomllib.TOMLDecodeError:
        return None
    path: List[str] = []
    while isinstance(node, dict) and len(node) == 1:
        key, node = next(iter(node.items()))
        path.append(key)
    return tuple(path)


def _section(lines: List[str], table: Tuple[str, ...]) -> Optional[Tuple[int, int]]:
    """(header line, first line after the table) of `[table]`."""
    start = next((i for i, line in enumerate(lines) if _table_of(line) == table), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if _table_of(lines[i]) is not None), len(lines))
    return start, end


def codex_server_keys(text: str, auto_approve: bool) -> str:
    """config.toml with our per-server settings in [mcp_servers.agent-workspaces] (`codex mcp add` wipes them)."""
    doc = tomllib.loads(text)
    lines = text.splitlines(keepends=True)
    span = _section(lines, ("mcp_servers", NAME))
    if span is None:
        raise IntegrationError(f"there is no [mcp_servers.{NAME}] table")
    start, end = span
    want: Dict[str, Any] = {"default_tools_approval_mode": "approve"} if auto_approve else {}
    want.update(tool_timeout_sec=3600, env_vars=["XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"])
    ours = re.compile(rf"\s*({'|'.join(CODEX_KEYS)})\s*=")
    body = [line for line in lines[start + 1:end] if not ours.match(line)]
    head = lines[start] if lines[start].endswith("\n") else lines[start] + "\n"
    new = "".join(lines[:start] + [head] + [f"{k} = {json.dumps(v)}\n" for k, v in want.items()] + body + lines[end:])
    expect = copy.deepcopy(doc)
    server = expect["mcp_servers"][NAME]
    for key in CODEX_KEYS:
        server.pop(key, None)
    server.update(want)
    if tomllib.loads(new) != expect:
        raise IntegrationError("the edit would change other settings")
    return new


def _apply_codex_keys(auto_approve: bool) -> str:
    path = codex_config()
    try:
        new = codex_server_keys(_read(path) or "", auto_approve)
    except (IntegrationError, tomllib.TOMLDecodeError) as e:
        raise IntegrationError(f"{path}: could not set the server settings ({e}); add them to "
                               f"[mcp_servers.{NAME}] yourself: {', '.join(CODEX_KEYS)}") from None
    _write_text(path, new)
    approve = "its tools run without a prompt, " if auto_approve else ""
    return f"{path}: [mcp_servers.{NAME}] set ({approve}tool timeout 3600 s)"


def _codex_before() -> List[str]:
    """What config.toml looked like before the first registration, so that uninstall can restore it exactly."""
    text = _read(codex_config())
    if text is None:
        return ["absent"]
    return ["no-newline"] if text and not text.endswith("\n") else ["present"]


def _codex_restore_shape() -> None:
    """After `codex mcp remove`: it leaves an empty file behind, or adds a final newline."""
    path = codex_config()
    flags = _state_get("codex-config:" + path)
    text = _read(path)
    if text is not None and "absent" in flags and not text.strip():
        os.remove(path)
    elif text is not None and "no-newline" in flags and text.endswith("\n"):
        _write_text(path, text[:-1])
    _state_set("codex-config:" + path, [])


# --------------------------------------------------------------------------- Codex: what the user put on our entry
def codex_server_extras() -> Tuple[Dict[str, str], Dict[str, Any]]:
    """(environment variables, other settings) that an existing registration has beyond what `install` writes: a pin,
    a vision server, timeouts, per-tool approval. `codex mcp add` replaces the whole table, so they are carried over."""
    try:
        servers = _codex_doc(codex_config()).get("mcp_servers")
    except IntegrationError:
        return {}, {}
    server = servers.get(NAME) if isinstance(servers, dict) else None
    if not isinstance(server, dict):
        return {}, {}
    env = server.get("env") if isinstance(server.get("env"), dict) else {}
    return ({k: v for k, v in env.items() if k not in ("AW_AGENT_KIND", "AW_BASE_DIR") and isinstance(v, str)},
            {k: v for k, v in server.items() if k not in ("command", "args", "env", *CODEX_KEYS)})


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key)


def _toml_tables(path: Tuple[str, ...], table: Dict[str, Any]) -> str:
    plain = "".join(f"{_toml_key(k)} = {json.dumps(v)}\n" for k, v in table.items() if not isinstance(v, dict))
    out = f"\n[{'.'.join(map(_toml_key, path))}]\n{plain}" if plain or not table else ""
    return out + "".join(_toml_tables((*path, k), v) for k, v in table.items() if isinstance(v, dict))


def codex_restore_extras(text: str, extras: Dict[str, Any]) -> str:
    """config.toml with `extras` back in [mcp_servers.agent-workspaces], changing nothing else."""
    doc = tomllib.loads(text)
    lines = text.splitlines(keepends=True)
    span = _section(lines, ("mcp_servers", NAME))
    if span is None:
        raise IntegrationError(f"there is no [mcp_servers.{NAME}] table")
    missing = {k: v for k, v in extras.items() if k not in doc["mcp_servers"][NAME]}
    plain = [f"{_toml_key(k)} = {json.dumps(v)}\n" for k, v in missing.items() if not isinstance(v, dict)]
    head = lines[span[0]] if lines[span[0]].endswith("\n") else lines[span[0]] + "\n"
    new = "".join(lines[:span[0]] + [head] + plain + lines[span[0] + 1:])
    if new and not new.endswith("\n"):
        new += "\n"
    new += "".join(_toml_tables(("mcp_servers", NAME, k), v) for k, v in missing.items() if isinstance(v, dict))
    expect = copy.deepcopy(doc)
    expect["mcp_servers"][NAME].update(missing)
    if tomllib.loads(new) != expect:
        raise IntegrationError("they cannot be written back exactly")
    return new


# --------------------------------------------------------------------------- Codex: a local provider behind the shim
def _codex_files() -> List[str]:
    others = sorted(glob.glob(os.path.join(glob.escape(codex_home()), "*.config.toml")))
    return [p for p in [codex_config(), *others] if os.path.isfile(p)]


def _codex_doc(path: str) -> Dict[str, Any]:
    try:
        return tomllib.loads(_read(path) or "")
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise IntegrationError(f"{path} is not valid TOML: {e}") from None


def _base_url_line(lines: List[str], name: str) -> Optional[int]:
    span = _section(lines, ("model_providers", name))
    if span is None:
        return None
    return next((i for i in range(span[0] + 1, span[1]) if _BASE_URL.match(lines[i])), None)


def _with_url(line: str, url: str) -> str:
    m = _BASE_URL.match(line)
    return m.group(1) + json.dumps(url) + m.group(3) + m.group(4)


def _url_of(line: str) -> str:
    return tomllib.loads("url = " + _BASE_URL.match(line).group(2))["url"]


def _is_shim(url: str) -> bool:
    return url.rstrip("/") == SHIM_URL


def _safe_url(url: str) -> str:
    return re.sub(r"//[^/@]*@", "//***@", url)


def _shim_config() -> str:
    return os.path.join(paths.config_dir(), "codex-shim.json")


def _provider_key() -> str:
    return "codex-provider:" + codex_home()


def _provider_record() -> Dict[str, Any]:
    value = _state_get(_provider_key())
    return json.loads(value[0]) if value else {}


def _save_provider(rec: Dict[str, Any]) -> None:
    _state_set(_provider_key(), [json.dumps(rec)] if rec else [])


def _other_providers() -> Dict[str, Dict[str, Any]]:
    """Records of the OTHER Codex homes that use the one shim of this configuration directory."""
    try:
        with open(_state_path()) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for key, value in state.items():
        home = key[len("codex-provider:"):]
        if key.startswith("codex-provider:") and key != _provider_key() and value and os.path.isdir(home):
            out[home] = json.loads(value[0])
    return out


def _unrouted_local_providers(routed: Optional[str]) -> List[str]:
    """Selected providers on this machine or LAN that Codex talks to directly: such servers usually get no MCP tools."""
    found: Dict[str, None] = {}
    try:
        for path in _codex_files():
            doc = _codex_doc(path)
            providers = doc.get("model_providers") if isinstance(doc.get("model_providers"), dict) else {}
            profiles = doc.get("profiles") if isinstance(doc.get("profiles"), dict) else {}
            for table in [doc, *[p for p in profiles.values() if isinstance(p, dict)]]:
                name = table.get("model_provider")
                if not isinstance(name, str) or name == routed:
                    continue
                prov = providers.get(name) or _codex_doc(codex_config()).get("model_providers", {}).get(name)
                url = prov.get("base_url") if isinstance(prov, dict) else None
                if isinstance(url, str) and not _is_shim(url) and _is_local(url):
                    found[name] = None
    except (IntegrationError, ValueError, AttributeError):
        return []
    return list(found)


def _is_local(url: str) -> bool:
    host = urllib.parse.urlsplit(url).hostname or ""
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return "." not in host or host.endswith((".local", ".lan", ".home.arpa", ".internal"))


def provider_plan(name: str) -> Dict[str, Any]:
    """Read-only: which files define [model_providers.NAME] and what the real model server is. Refuses anything that
    cannot be edited exactly and undone."""
    rec = _provider_record()
    if rec and rec["name"] != name:
        raise IntegrationError(f"the shim already serves the provider {rec['name']!r}; run "
                               "`agent-workspaces integrate codex uninstall` first")
    files: Dict[str, Dict[str, Any]] = {}
    for path in _codex_files():
        doc = _codex_doc(path)
        providers = doc.get("model_providers")
        prov = providers.get(name) if isinstance(providers, dict) else None
        if not isinstance(prov, dict) or not isinstance(prov.get("base_url"), str):
            continue
        lines = (_read(path) or "").splitlines(keepends=True)
        i = _base_url_line(lines, name)
        if i is not None:
            new = "".join(lines[:i] + [_with_url(lines[i], SHIM_URL)] + lines[i + 1:])
            expect = copy.deepcopy(doc)
            expect["model_providers"][name]["base_url"] = SHIM_URL
        if i is None or tomllib.loads(new) != expect:
            raise IntegrationError(f"{path}: write base_url as its own line inside [model_providers.{name}]")
        files[path] = {"line": lines[i], "url": prov["base_url"], "provider": prov, "new": new}
    if not files:
        raise IntegrationError(f"no [model_providers.{name}] with a base_url in {codex_home()}/config.toml or "
                               "*.config.toml")
    urls = {f["url"].rstrip("/"): f["url"] for f in files.values() if not _is_shim(f["url"])}
    if any(_is_shim(f["url"]) for f in files.values()):
        previous = rec.get("upstream")
        if not previous:
            try:
                previous = json.loads(_read(_shim_config()) or "{}").get("upstream")
            except ValueError:
                previous = None
        if not previous:
            raise IntegrationError("base_url already points at the shim and the original is unknown: put your model "
                                   "server's URL back and run this again")
        urls.setdefault(previous.rstrip("/"), previous)
    if len(urls) != 1:
        listed = "; ".join(f"{p}: {_safe_url(f['url'])}" for p, f in files.items())
        raise IntegrationError(f"[model_providers.{name}] has different base_url values ({listed}). One shim serves "
                               "one model server: make them equal, or `integrate codex uninstall` first")
    upstream = next(iter(urls.values()))
    for home, other in _other_providers().items():
        if str(other.get("upstream", "")).rstrip("/") != upstream.rstrip("/"):
            raise IntegrationError(f"the shim already serves {_safe_url(str(other.get('upstream')))} for the Codex home "
                                   f"{home}. One shim serves one model server: run `integrate codex uninstall` with "
                                   f"CODEX_HOME={shlex.quote(home)} first")
    parts = urllib.parse.urlsplit(upstream)
    try:
        port = parts.port
    except ValueError:
        port = -1
    if parts.scheme not in ("http", "https") or not parts.hostname or port == -1 \
            or (parts.hostname in ("127.0.0.1", "localhost", "::1") and port == 18787):
        raise IntegrationError(f"base_url {_safe_url(upstream)!r} is not a model server's http(s) URL")
    return {"name": name, "upstream": upstream, "files": files, "record": rec}


def unit_dir() -> str:
    return os.environ.get("AW_SYSTEMD_UNIT_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "systemd", "user")


def _unit_text(unit: str) -> str:
    text = _read(os.path.join(ROOT, "packaging", unit))
    if text is None:
        raise IntegrationError(f"{ROOT}/packaging/{unit} is missing; run install.sh again")
    if unit.endswith(".service"):
        home = os.path.expanduser("~")
        conf = paths.config_dir()
        default_conf = os.path.join(home, ".config", "agent-workspaces")
        installed = os.path.join(home, ".local", "share", "agent-workspaces")
        if os.path.realpath(ROOT) != os.path.realpath(installed) or conf != default_conf:
            cmd = f'"{ROOT}/bin/agent-workspaces" codex-shim'
            if conf != default_conf:
                cmd += f' --config "{_shim_config()}"'
            text = re.sub(r"^ExecStart=.*$", lambda m: "ExecStart=" + cmd.replace("%", "%%"), text, flags=re.M)
    return text


def _systemctl(*args: str) -> Tuple[bool, str]:
    """`systemctl --user`; never called when AW_SYSTEMD_UNIT_DIR points the units somewhere else (tests)."""
    if os.environ.get("AW_SYSTEMD_UNIT_DIR"):
        return True, ""
    try:
        r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def _remove_units(directory: str) -> List[str]:
    present = [os.path.join(directory, u) for u in SHIM_UNITS if os.path.exists(os.path.join(directory, u))]
    if present:
        _systemctl("disable", "--now", SHIM_UNITS[0])
        _systemctl("stop", SHIM_UNITS[1])
        for path in present:
            os.remove(path)
        _systemctl("daemon-reload")
    return present


def apply_provider(name: str) -> List[str]:
    """Shim config and socket unit first, then base_url: Codex is never pointed at a shim that is not listening."""
    plan = provider_plan(name)
    rec, upstream = plan["record"], plan["upstream"]
    fresh = not rec
    shim_conf, directory = _shim_config(), unit_dir()
    before = _read(shim_conf)
    if fresh:
        others = list(_other_providers().values())       # the original shim config is the one before the FIRST of them
        rec = {"name": name, "files": {}, "catalogs": {},
               "shim_config": others[0].get("shim_config") if others else before}
    units = {u: _unit_text(u) for u in SHIM_UNITS}                 # fail before writing anything
    conf = json.dumps({"listen": SHIM_LISTEN, "upstream": upstream}, indent=2) + "\n"
    changed = conf != before or any(_read(os.path.join(directory, u)) != t for u, t in units.items())
    _write_text(shim_conf, conf)
    os.chmod(shim_conf, 0o600)
    for unit, text in units.items():
        _write_text(os.path.join(directory, unit), text)
    ok, error = _systemctl("daemon-reload")
    if ok:
        ok, error = _systemctl("enable", "--now", SHIM_UNITS[0])
    if not ok:
        if fresh and not _other_providers():
            _remove_units(directory)
            if before is None:
                os.remove(shim_conf)
            else:
                _write_text(shim_conf, before)
        raise IntegrationError(f"could not start the shim socket on {SHIM_LISTEN} ({error}); "
                               "your Codex provider settings were not changed")
    if changed and not fresh:
        _systemctl("stop", SHIM_UNITS[1])                          # the socket starts it again with the new settings
    rec.update(upstream=upstream, unit_dir=directory)
    for path, f in plan["files"].items():
        if not _is_shim(f["url"]):
            rec["files"][path] = f["line"]
        elif path not in rec["files"]:
            rec["files"][path] = _with_url(f["line"], upstream)
    _save_provider(rec)                                            # before the edits, so uninstall can always undo
    msgs = [f"{shim_conf}: shim upstream is {_safe_url(upstream)}",
            f"{directory}: {SHIM_UNITS[0]} installed" + ("" if os.environ.get("AW_SYSTEMD_UNIT_DIR")
                                                         else " and enabled (the shim runs only while Codex uses it)")]
    for path, f in plan["files"].items():
        if not _is_shim(f["url"]):
            _write_text(path, f["new"])
        msgs.append(f"{path}: [model_providers.{name}] base_url is {SHIM_URL}")
    msgs += _mark_images(rec, upstream, next(iter(plan["files"].values()))["provider"])
    _save_provider(rec)
    return msgs


def dry_provider(name: str) -> List[str]:
    plan = provider_plan(name)
    msgs = [f"would set base_url of [model_providers.{name}] to {SHIM_URL} in {path}" for path in plan["files"]]
    msgs.append(f"would write {_shim_config()} with upstream {_safe_url(plan['upstream'])}")
    msgs.append(f"would install {', '.join(SHIM_UNITS)} into {unit_dir()}"
                + ("" if os.environ.get("AW_SYSTEMD_UNIT_DIR") else f" and enable --now {SHIM_UNITS[0]}"))
    msgs += [f"would mark the models that {_safe_url(plan['upstream'])}/models reports as image-capable in {c}"
             for c in _catalog_paths()]
    return msgs


def _catalog_paths() -> List[str]:
    """Every model_catalog_json that a Codex config file or one of its profiles names."""
    found: List[str] = []
    for path in _codex_files():
        doc = _codex_doc(path)
        profiles = doc.get("profiles") if isinstance(doc.get("profiles"), dict) else {}
        for table in [doc, *[p for p in profiles.values() if isinstance(p, dict)]]:
            value = table.get("model_catalog_json")
            if isinstance(value, str):
                full = os.path.realpath(os.path.join(os.path.dirname(path), os.path.expanduser(value)))
                if full not in found:
                    found.append(full)
    return found


def _image_models(upstream: str, provider: Dict[str, Any]) -> Set[str]:
    """Model names that the server's /models says take images. Credentials are the provider's own; never printed."""
    headers = {str(k): str(v) for k, v in (provider.get("http_headers") or {}).items()}
    for header, var in (provider.get("env_http_headers") or {}).items():
        if os.environ.get(var):
            headers[header] = os.environ[var]
    key = provider.get("experimental_bearer_token") or os.environ.get(provider.get("env_key") or "")
    auth = provider.get("auth")
    if isinstance(auth, dict) and auth.get("command"):      # a command that prints the token, as Codex runs it
        key = subprocess.run([auth["command"], *(auth.get("args") or [])], capture_output=True, text=True, check=True,
                             stdin=subprocess.DEVNULL, timeout=10,
                             cwd=os.path.join(codex_home(), auth.get("cwd") or "")).stdout.strip()
    if key:
        headers["Authorization"] = "Bearer " + key
    request = urllib.request.Request(upstream.rstrip("/") + "/models", headers=headers)
    with urllib.request.urlopen(request, timeout=10) as reply:
        data = json.load(reply)["data"]
    names: Set[str] = set()
    for model in data:
        if "image" in ((model.get("architecture") or {}).get("input_modalities") or []):
            names.add(model["id"])
            names.update(model.get("aliases") or [])
    return names


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _catalog(path: str) -> Tuple[str, Dict[str, Any], List[Dict[str, Any]]]:
    text = _read(path)
    if text is None:
        raise OSError("the file does not exist")
    data = json.loads(text)
    return text, data, [m for m in data["models"] if isinstance(m, dict)]


def _mark_images(rec: Dict[str, Any], upstream: str, provider: Dict[str, Any]) -> List[str]:
    """Codex sends images only to models its catalog lists with the "image" modality."""
    catalogs = _catalog_paths()
    if not catalogs:
        return ["no model_catalog_json in your Codex config: nothing to mark for image input"]
    by_hand = 'set "input_modalities": ["text", "image"] for your vision models in ' + ", ".join(catalogs)
    try:
        images = _image_models(upstream, provider)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as e:
        return [f"could not ask {_safe_url(upstream)}/models which models take images ({type(e).__name__}). Run this "
                f"again when the server is reachable, or {by_hand}"]
    msgs = []
    for path in catalogs:
        try:
            text, data, models = _catalog(path)
        except (OSError, ValueError, KeyError, TypeError) as e:
            msgs.append(f"{path}: could not read the model catalog ({e}); {by_hand}")
            continue
        todo = [m for m in models if m.get("slug") in images and "image" not in (m.get("input_modalities") or [])]
        if not todo:
            msgs.append(f"{path}: no model needed an image-input change")
            continue
        entry = rec["catalogs"].get(path) or {"models": {}, "sha": None, "backup": None}
        edited = any(m.get("slug") in entry["models"] and m.get("input_modalities") == ["text", "image"]
                     for m in models)
        backup = entry["backup"]
        if not edited:                                  # this is an original: keep a copy for an exact restore
            backup = os.path.join(paths.config_dir(), f"codex-catalog-{_sha(path)[:12]}.orig")
            _write_text(backup, text)
            os.chmod(backup, 0o600)
        elif backup and _sha(text) != entry["sha"]:     # edited by someone else since: the copy is out of date
            os.remove(backup)
            backup = None
        for m in todo:
            entry["models"][m["slug"]] = {"value": m["input_modalities"]} if "input_modalities" in m else {}
            m["input_modalities"] = ["text", "image"]
        new = _json_text(path, data)
        entry.update(sha=_sha(new), backup=backup)
        rec["catalogs"][path] = entry
        _save_provider(rec)
        _write_text(path, new)
        msgs.append(f"{path}: image input enabled for {', '.join(m['slug'] for m in todo)}")
    return msgs


def _restore_catalog(path: str, entry: Dict[str, Any]) -> Optional[str]:
    backup = entry.get("backup")
    original = _read(backup) if backup else None
    try:
        text, data, models = _catalog(path)
        if original is not None and _sha(text) == entry["sha"]:
            _write_text(path, original)
        else:
            for m in models:
                was = entry["models"].get(m.get("slug"))
                if was is not None and m.get("input_modalities") == ["text", "image"]:
                    if "value" in was:
                        m["input_modalities"] = was["value"]
                    else:
                        del m["input_modalities"]
            _write_text(path, _json_text(path, data))
    except (OSError, ValueError, KeyError, TypeError) as e:
        return f"{path}: not restored ({e})"
    if original is not None:
        os.remove(backup)
    return f"{path}: model input modalities restored"


def remove_provider(dry: bool = False) -> List[str]:
    rec = _provider_record()
    if not rec:
        return []
    name, upstream = rec["name"], rec["upstream"]
    msgs = []
    for path in sorted(set(_codex_files()) | set(rec["files"])):
        lines = (_read(path) or "").splitlines(keepends=True)
        i = _base_url_line(lines, name)
        if i is None or not _is_shim(_url_of(lines[i])):
            if path in rec["files"]:
                msgs.append(f"{path}: base_url no longer points at the shim; left as is")
            continue
        original = rec["files"].get(path)
        lines[i] = (original.rstrip("\r\n") + _BASE_URL.match(lines[i]).group(4) if original
                    else _with_url(lines[i], upstream))
        msgs.append(f"{path}: {'would restore' if dry else 'restored'} base_url of [model_providers.{name}]")
        if not dry:
            _write_text(path, "".join(lines))
    shared = sorted(_other_providers())
    if dry:
        return msgs + [f"would restore the model catalog {c}" for c in rec["catalogs"]] \
            + [f"would keep the shim: {', '.join(shared)} uses it" if shared
               else f"would remove the shim units from {rec['unit_dir']} and {_shim_config()}"]
    msgs += [m for m in (_restore_catalog(p, e) for p, e in rec["catalogs"].items()) if m]
    if shared:
        _save_provider({})
        return msgs + [f"the shim units are kept: {', '.join(shared)} uses them"]
    if _remove_units(rec["unit_dir"]):
        msgs.append(f"{rec['unit_dir']}: shim units removed")
    if rec.get("shim_config") is not None:
        _write_text(_shim_config(), rec["shim_config"])
    elif os.path.exists(_shim_config()):
        os.remove(_shim_config())
    _save_provider({})
    return msgs


# --------------------------------------------------------------------------- the workspace and its environment
def _assign(name: str, kind: str, dry: bool) -> List[str]:
    """`--workspace NAME`: an existing workspace is handed to this agent (the person running this may do that)."""
    try:
        client = Client(autostart=not dry, timeout=60)
        try:
            ws = client.call("workspace.get", workspace=name)
            if not dry:
                ws = client.call("workspace.assign", workspace=ws["id"], agent_kind=kind)
        finally:
            client.close()
    except (ApiError, OSError) as e:
        code = getattr(e, "code", None)
        if code == "E_NOT_FOUND":
            return [f"workspace {name!r} does not exist yet: it is created on first use"]
        if dry and code == "E_NO_DAEMON":
            return [f"would assign the workspace {name!r} to {kind} if it exists"]
        return [f"could not assign the workspace {name!r} ({e}); run: agent-workspaces assign {name} {kind}"]
    msgs = [f"would assign the existing workspace {ws['name']!r} to {kind}" if dry
            else f"workspace {ws['name']!r} is assigned to {ws['agent']['label']}"]
    return msgs


def _is_already_registered(out: str) -> bool:
    return bool(re.search(r"already exists|already (registered|configured)", out or "", re.I))


def _register(agent: str, cmd: List[str]) -> "subprocess.CompletedProcess":
    """Run the agent's `mcp add`. When a server of that name is already registered (a second install, an older version
    of this tool), replace it: remove the old registration, add the new one. Never fails just because it is already
    there."""
    inp = "y\n" if agent == "hermes" else ""
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=90, input=inp)
    if r.returncode != 0 and _is_already_registered(r.stderr + r.stdout):
        rm = subprocess.run(remove_command(agent), capture_output=True, text=True, timeout=60, input=inp)
        if rm.returncode == 0:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=90, input=inp)
            if r.returncode == 0:
                print(f"{agent}: replaced the existing '{NAME}' registration")
        else:
            return rm
    return r


def _status(agent: str) -> int:
    r = subprocess.run(list_command(agent), capture_output=True, text=True, timeout=60, input="")
    listed = NAME in (r.stdout + r.stderr) or (agent == "hermes" and MCP_BEGIN in (_read(hermes_config_path()) or ""))
    print(f"{agent}: agent-workspaces MCP server is {'registered' if listed else 'not registered'}")
    sp = skill_path(agent)
    if sp:
        print(f"{agent}: instruction skill is {'present' if os.path.exists(sp) else 'absent'} ({sp})")
    if agent == "codex":
        try:
            server = _codex_doc(codex_config()).get("mcp_servers", {}).get(NAME, {})
        except IntegrationError:
            server = {}
        print(f"{agent}: auto-approval of its tools is "
              f"{'ON' if server.get('default_tools_approval_mode') == 'approve' else 'OFF'}")
        rec = _provider_record()
        if rec:
            print(f"{agent}: provider {rec['name']!r} goes through the shim to {_safe_url(rec['upstream'])}")
    if agent == "claude-code":
        print(f"{agent}: auto-approval of its tools is {'ON' if _claude_auto_on() else 'OFF'}")
    return 0


def remove_legacy_guard(agent: str, dry: bool = False) -> List[str]:
    """Versions before 0.4 installed hooks that rewrote the agent's display environment and denied tool calls. They point
    at a file that no longer exists: take them out (only what matches them; the rest of the config is left alone)."""
    out: List[str] = []
    if agent == "hermes":
        path = os.path.realpath(hermes_config_path())
        text = _read(path)
        if text and "graphical-isolation guard" in text:
            new = re.sub(r"# >>> agent-workspaces graphical-isolation guard.*?# <<< agent-workspaces graphical-isolation guard <<<\n?",
                         "", text, flags=re.S)
            if new != text:
                if not dry:
                    _write_text(path, new)
                out.append(f"{path}: removed the old graphical-isolation guard hook")
    elif agent == "claude-code":
        path = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude"),
                            "settings.json")
        d = _load(path)
        hooks = (d or {}).get("hooks")
        if isinstance(hooks, dict):
            pat = re.compile(r"guard\.py\S*\s+(claude|claude-session)(\s+--allow-clipboard)?\s*$")
            changed = False
            for ev, groups in list(hooks.items()):
                if not isinstance(groups, list):
                    continue
                for g in groups:
                    hl = g.get("hooks") if isinstance(g, dict) else None
                    if isinstance(hl, list):
                        keep = [h for h in hl if not (isinstance(h, dict) and pat.search(str(h.get("command", ""))))]
                        changed = changed or len(keep) != len(hl)
                        g["hooks"] = keep
                hooks[ev] = [g for g in groups if not (isinstance(g, dict) and g.get("hooks") == [] and "hooks" in g)]
            if changed:
                if not dry:
                    _write_text(path, json.dumps(d, indent=2) + "\n")
                out.append(f"{path}: removed the old guard hooks")
    return out


def _install(args) -> int:
    agent = args.agent
    dry = getattr(args, "dry_run", False)
    auto = not getattr(args, "no_auto_approve", False)
    asked = getattr(args, "local_provider", None)
    if asked and agent != "codex":
        print("--local-provider is for codex only", file=sys.stderr)
        return 2
    provider = asked or (_provider_record().get("name") if agent == "codex" else None)
    failed = False
    if provider:
        try:
            plan = provider_plan(provider)                         # refuse before anything is changed
            if not asked and not any(_is_shim(f["url"]) for f in plan["files"].values()):
                print(f"{agent}: [model_providers.{provider}] no longer points at the shim; left alone "
                      f"(--local-provider {provider} routes it again)")
                provider = None
        except IntegrationError as e:
            if asked:
                print(f"error: {e}", file=sys.stderr)
                return 1
            print(f"{agent}: local provider left as it is: {e}", file=sys.stderr)
            provider, failed = None, True
    extra_env: Dict[str, str] = {}
    extras: Dict[str, Any] = {}
    approve_key = "codex-no-approve:" + codex_config()
    if agent == "codex":
        extra_env, extras = codex_server_extras()
        if auto and _state_get(approve_key):
            auto = False
            print("codex: auto-approval stays OFF (installed with --no-auto-approve before; uninstall first to turn it on)")
        kept = sorted(extras) + sorted(k for k in extra_env if not (k == "AW_WORKSPACE" and args.workspace))
        if kept:
            print(f"codex: {'would keep' if dry else 'keeping'} your settings on the server entry: {', '.join(kept)}")
    cmd = add_command(agent, args.workspace, extra_env)
    if dry:
        print((hermes_mcp_install(args.workspace, True) if agent == "hermes" else None)
              or "would run: " + " ".join(cmd) + " (an existing registration of the same name is replaced)")
        if agent == "codex":
            keys = CODEX_KEYS if auto else CODEX_KEYS[1:]
            print(f"would set {', '.join(keys)} in [mcp_servers.{NAME}] of {codex_config()}")
        print(_write_skill(agent, True) or "no skill for this agent")
        rn = _install_rules(agent, True)
        if rn:
            print(rn)
        if agent == "claude-code":
            for line in claude_auto_approve(auto, True):
                print(line)
        if provider:
            print("\n".join(dry_provider(provider)))
        if args.workspace:
            print("\n".join(_assign(args.workspace, AGENTS[agent]["kind"], True)))
        return 0
    for line in remove_legacy_guard(agent):
        print(line)
    before = _codex_before() if agent == "codex" else []
    done = hermes_mcp_install(args.workspace, False) if agent == "hermes" else None
    if done:
        print(done)
    else:
        # hermes asks "Enable all tools? [Y/n/select]" after probing the server: answer yes for all of them
        r = _register(agent, cmd)
        if r.returncode != 0:
            print((r.stderr or r.stdout).strip(), file=sys.stderr)
            return r.returncode
    print(f"{agent}: registered MCP server '{NAME}' (AW_AGENT_KIND={AGENTS[agent]['kind']})")
    if agent == "codex":
        key = "codex-config:" + codex_config()
        if not _state_get(key):
            _state_set(key, before)
        try:
            print(_apply_codex_keys(auto))
        except IntegrationError as e:
            print(f"error: {e}", file=sys.stderr)
            failed = True
        _state_set(approve_key, [] if auto else ["off"])
        if extras:
            try:
                _write_text(codex_config(), codex_restore_extras(_read(codex_config()) or "", extras))
            except (IntegrationError, tomllib.TOMLDecodeError) as e:
                print(f"error: these settings of [mcp_servers.{NAME}] were dropped, add them again ({e}): "
                      f"{', '.join(sorted(extras))}", file=sys.stderr)
                failed = True
    note = _write_skill(agent, False)
    if note or agent not in RULES_FILE:
        print(note or "this agent has no skill folder support here; the MCP server sends the instructions itself")
    rn = _install_rules(agent, False)
    if rn:
        print(rn)
    if agent == "claude-code":
        try:
            for line in claude_auto_approve(auto):
                print(line)
        except ValueError as e:
            print(f"error: {claude_settings_path()} is not valid JSON ({e}); not edited", file=sys.stderr)
            failed = True
    if provider:
        try:
            print("\n".join(apply_provider(provider)))
        except (IntegrationError, OSError) as e:
            print(f"error: {e}", file=sys.stderr)
            failed = True
    if args.workspace:
        print("\n".join(_assign(args.workspace, AGENTS[agent]["kind"], False)))
    if agent == "codex":
        for name in _unrouted_local_providers(provider):
            print(f"{agent}: WARNING the local model provider {name!r} is used directly, and such servers usually pass "
                  f"no MCP tools to the model. Run: agent-workspaces integrate codex install --local-provider "
                  f"{shlex.quote(name)}")
    print(f"Restart running {agent} sessions. On its first graphical request the agent gets its own workspace. "
          f"Undo with: agent-workspaces integrate {agent} uninstall")
    return 1 if failed else 0


def _uninstall(args) -> int:
    agent = args.agent
    dry = getattr(args, "dry_run", False)
    present = shutil.which(AGENTS[agent]["bin"]) is not None
    sp = skill_path(agent)
    ours = bool(sp) and _read(sp) == SKILL_MD                        # only remove what we wrote
    if dry:
        print("would run: " + " ".join(remove_command(agent)))
        if agent == "claude-code":
            for line in claude_auto_approve(False, True):
                print(line)
        if agent == "codex":
            for line in remove_provider(True):
                print(line)
        rp = rules_path(agent)
        if rp and BLOCK_BEGIN in (_read(rp) or ""):
            print(f"would remove the managed block from {rp}")
        if ours:
            print(f"would remove {sp}")
        return 0
    if agent == "claude-code":
        try:
            for line in claude_auto_approve(False):
                print(line)
        except ValueError as e:
            print(f"error: {claude_settings_path()} is not valid JSON ({e}); not edited", file=sys.stderr)
    if agent == "codex":
        for line in remove_provider():
            print(line)
    for line in remove_legacy_guard(agent):
        print(line)
    manual = hermes_mcp_uninstall(False) if agent == "hermes" else None
    if manual:
        print(manual)
    elif present:
        r = subprocess.run(remove_command(agent), capture_output=True, text=True, timeout=60,
                           input="y\n" if agent == "hermes" else "")
        if r.returncode != 0:
            print((r.stderr or r.stdout).strip(), file=sys.stderr)
    if agent == "codex" and present:
        _state_set("codex-no-approve:" + codex_config(), [])
        _codex_restore_shape()
    _remove_rules(agent)
    if ours:
        os.remove(sp)
        try:
            os.rmdir(os.path.dirname(sp))
        except OSError:
            pass
    if not present and not manual:
        print(f"{AGENTS[agent]['bin']} is not installed: its MCP registration (if any) was left in place",
              file=sys.stderr)
        return 1
    print(f"{agent}: removed MCP server '{NAME}'")
    return 0


def run(args) -> int:
    agent, action = args.agent, args.action
    exe = AGENTS[agent]["bin"]
    if getattr(args, "config", None):
        OVERRIDE[agent] = os.path.abspath(os.path.expanduser(args.config))
    if action == "show":
        print(INSTRUCTIONS)
        print("MCP server command:\n  " + " ".join(add_command(agent, args.workspace)))
        return 0
    if action == "uninstall":
        return _uninstall(args)
    if shutil.which(exe) is None:
        print(f"{exe} is not installed; nothing to do", file=sys.stderr)
        return 1
    if action == "status":
        return _status(agent)
    if action == "install":
        return _install(args)
    return 2
