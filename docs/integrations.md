# Agent integrations

Claude Code, Codex, Google Antigravity and Hermes Agent reach the desktop through the `agent-workspaces` MCP server. Each agent is added on request, reversibly, through its own configuration.

```bash
agent-workspaces integrate claude-code install --dry-run   # print what would change, change nothing
agent-workspaces integrate claude-code install
agent-workspaces integrate claude-code status
agent-workspaces integrate claude-code uninstall
agent-workspaces integrate claude-code show                # print the rule text the agent is given
agent-workspaces integrate claude-code run "PROMPT"        # one run without installing anything
```

Agents: `claude-code`, `codex`, `antigravity`, `hermes`. `install` edits that agent's own configuration only, and `uninstall` reverses those edits. `integrate <agent> status` only reads.

## Per agent

| Agent | `install` does |
|---|---|
| Claude Code | `claude mcp add --scope user agent-workspaces -e AW_AGENT_KIND=claude-code -- <server>`; writes the skill file under `CLAUDE_CONFIG_DIR` |
| OpenAI Codex | `codex mcp add` plus an `[mcp_servers.agent-workspaces]` block; the skill under `CODEX_HOME` |
| Google Antigravity (`agy`) | `agy mcp add`, plus a managed block with the rule text in `~/.gemini/GEMINI.md` |
| Hermes Agent | a marked block in `~/.hermes/config.yaml` registers the server; a marked rule-text block in `~/.hermes/SOUL.md` |

The rule text is `aw/mcp.py: INSTRUCTIONS`. It is a request to the model, not an enforcement.

## Images

Tool results carry an MCP image block. Models that cannot see images use `describe_screen` (a configured vision backend) instead.

## Other agents

Any MCP client can run `agent-workspaces mcp` over stdio. An agent without MCP support can use the CLI (`screenshot`, `launch`, `click`, `type`, `key`).


### Codex with a local model server

Codex 0.174 can route to a local Responses server through the shim, which turns Codex's namespace tools into flat functions that the server understands. It also leaves out the ChatGPT account's connectors (`mcp__codex_apps*`): with several connected they can overflow a local model's context window on their own. Cloud models are not affected.

```bash
agent-workspaces integrate codex install --local-provider spark
agent-workspaces integrate codex uninstall        # also restores the provider's base_url
```

`spark` is the name of the `[model_providers.spark]` table in your Codex configuration. The shim (`agent-workspaces codex-shim`, loopback only, socket-activated) rewrites that provider's `base_url` to its own address and forwards to the server named in its configuration. `--local-provider` refuses a `base_url` written as a dotted key or an inline table, and refuses a second provider name until the first is uninstalled. `integrate codex install --local-provider` runs the provider's `auth.command` (as Codex does) to read the model list; the token is never printed.

To remove the local provider: `agent-workspaces integrate codex uninstall`. It restores the provider's original `base_url` (or leaves it alone if you changed it yourself) and removes the shim's units. `uninstall.sh` restores a shim-routed provider even without `--remove-integrations`, so Codex is not left pointing at a removed program.

Only `codex exec` was run with this setup (one local model, read-only sandbox). The shim's systemd units were not installed under a real `systemd --user`. See [limitations.md](limitations.md).
