# Release notes

## 0.4.0: desktop workspace manager

AgentWorkspaces is corrected from a sandbox and security product into a desktop workspace manager. Agents run natively as you; each agent's app windows appear on that agent's GNOME Shell workspace through the extension and the per-workspace Wayland relay.

Removed: the labwc backend, contained environments, guard hooks, tokens, credentials and grants, browser profile grants, private audio, the GTK viewer, the bubblewrap sandbox and XWayland-per-workspace.

### Install

```sh
./install.sh
gnome-extension/install.sh
```

Log out and back in once, then `gnome-extensions enable agent-workspaces@agentworkspaces.dev`.

### Uninstall

```sh
gnome-extensions disable agent-workspaces@agentworkspaces.dev
gnome-extension/install.sh --uninstall
./uninstall.sh
```
