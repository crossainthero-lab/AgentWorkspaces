# Troubleshooting

**Workspace does not appear on the agent row.** Check that the extension is enabled (`gnome-extensions list --enabled`) and that you logged out and back in after installing it.

**An app opened on your desktop instead of the agent's.** The app handed its window to an already-running instance (see [limitations](limitations.md)). Close it there and launch it again from the agent workspace, or use a separate profile.

**`E_PAUSED`** The workspace is in manual takeover (`agent-workspaces pause`). Use `agent-workspaces resume NAME` to return control to the agent.

**`agent-workspaces list` shows nothing.** Start the daemon with `systemctl --user start agent-workspaces`, or run `agent-workspaces daemon` in the foreground to see its errors.
