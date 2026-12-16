# AgentWorkspaces local API (version 3)

The daemon (`agent-workspaces daemon`, started on demand by the CLI or by `agent-workspaces.service`) exposes a JSON API on a unix socket only your user can open. There is no login, token or approval: whoever can open the socket is you. The CLI, the MCP server and the GNOME extension use it; other programs can too.

* Socket: `$XDG_RUNTIME_DIR/agent-workspaces/api.sock` (directory 0700, socket 0600). Override the base directory with `AW_BASE_DIR`.
* Framing: one JSON object per line, UTF-8. Every message carries `"v": 3` (the daemon does not check it).
* Requests: `{"v":3,"id":7,"method":"workspace.list","params":{}}`. Replies: `{"v":3,"id":7,"ok":true,"result":{...}}` or `{"v":3,"id":7,"ok":false,"error":{"code":"E_NOT_FOUND","message":"..."}}`.
* A workspace is addressed by `workspace` = its **name** or **id**.

## Methods

### Meta

| method | notes |
|---|---|
| `hello` | returns `api_version`, daemon version |

### Workspaces

| method | notes |
|---|---|
| `workspace.acquire` | `{name?, width?, height?}`. Without `name` the daemon returns a workspace nobody else holds (it creates one when none is free). Starts it within the cap. Reply has `created`, `attached` (means "not created"), `also_yours`, `stopped` (names stopped to make room). A failed resize emits `workspace.warning` and does not fail the call. Error `E_LIMIT` restores the previous owner; any other start failure keeps the claim |
| `workspace.ensure_default` | creates or starts the default `agents` workspace (its own lock) |
| `workspace.get` / `workspace.status` | summary, usage, windows |
| `workspace.usage` | CPU and memory |
| `workspace.start` | returns `stopped` (a list) |
| `workspace.stop` | closes every app and job of the workspace |
| `workspace.rename` | `{workspace, name}` |
| `workspace.assign` | `{workspace, agent, label?}` (the user hands a workspace to another agent kind) |
| `workspace.pause` / `workspace.takeover` | manual takeover: agent input is rejected with `E_PAUSED` |
| `workspace.resume` | ends a takeover |
| `workspace.launch` | starts a program of yours whose window goes to the workspace |
| `workspace.enter` | switches your GNOME session to the agent desktop |
| `exec.run` / `exec.status` / `exec.kill` | a command as you, with your environment; `{workspace, argv, cwd?, env?, wait?}` |


### Screen, windows, input, clipboard

| method | notes |
|---|---|
| `screen.screenshot` | `path?` writes the PNG there (any path you can write); otherwise base64 in the reply |
| `screen.info` | output size and scale |
| `window.list` | ids, titles, app ids, geometry when known |
| `window.action` | focus, close, maximize, minimize, fullscreen and their opposites |
| `window.move` / `window.resize` / `window.set_geometry` | logical pixels; Wayland geometry is `unknown` until placed |
| `input.move` / `input.click` / `input.drag` / `input.type` / `input.key` / `input.scroll` | every one honours takeover (`E_PAUSED`) |
| `clipboard.get` / `clipboard.set` | text copied inside the agent's apps; your own clipboard is not touched |

### Events

| method | notes |
|---|---|
| `events.subscribe` | `{workspaces?, types?}`: events (`workspace.state`, `window.changed`, `workspace.activity`, ...) arrive as lines on the same connection |

## Error codes

Codes come from the code that raises them; `grep -rn '"E_' aw/` lists them all. The ones an agent or a client handles:

| code | meaning |
|---|---|
| `E_LIMIT` | the running cap (`AW_AGENT_MAX_WORKSPACES`, 12) is reached and nothing is idle |
| `E_PAUSED` | your takeover is on; input is rejected |
| `E_NOT_RUNNING` | the workspace exists but is not running (its relay is gone) |
| `E_START_FAILED` | the relay did not start |
| `E_DESTROY_FAILED` | the layer or directory could not be removed; the record is kept |
| `E_APP_EXITED` | a program exited non-zero quickly |
| `E_EXISTS` | a workspace of that name already exists |
| `E_UNSUPPORTED` | not available on this backend (clipboard on native GNOME) |
| `E_UNKNOWN_METHOD` | no such method, or removed |
| `E_ROUTING` | the compositor socket failed the identity check; nothing was sent |
| `E_TIMEOUT` | an operation did not finish in time |
| `E_IO`, `E_INTERNAL` | a file helper failed (`E_IO`), or an unexpected exception (`E_INTERNAL`). TypeError and ValueError map to `E_BAD_ARGS` |
