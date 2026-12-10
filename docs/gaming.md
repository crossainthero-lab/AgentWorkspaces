# Experimental gaming input

Existing workspace GPU acceleration is unchanged. The new workspace-scoped
API input.game_step accepts keys, buttons, dx, dy, duration_ms. Named keys
include w, a, s, d, space, shift, ctrl; deltas are relative compositor units,
not camera angles, bounded to +/-4096. Hold duration is 1–1000 ms; zero is
allowed for motion-only steps. Temporary virtual input devices release all
inputs on completion or cancellation. The existing input permission and
manual takeover guard apply. No host device injection is used.

CLI example:

    agent-workspaces create games --gpu auto
    agent-workspaces launch games -- steam
    agent-workspaces game-step games --keys w d --dx 80 --duration-ms 300

Use a dedicated private workspace HOME and Steam library; do not reuse a
running host Steam profile. Steam installation/login/download may be needed.
Steam and Garry's Mod have not been tested.

MCP game_step example:

    {"keys":["w","shift"],"dx":50,"dy":-10,"duration_ms":350}

MCP returns a workspace screenshot by default, downscaled to 960 px wide
unless max_width is supplied. Set screenshot:false for control-only calls.
Screenshot authorization remains separate. The game must request pointer
constraints from labwc/XWayland; this does not force pointer lock or implement
GTK viewer pointer capture for human play. Verify actual FPS camera motion,
SDL/Steam compatibility, simultaneous input, isolation, takeover and frame
latency on a real workstation before claiming support. No live game tests
were run for this change.
