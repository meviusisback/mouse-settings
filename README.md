<div align="center">

# Mouse & Pointer Settings

**A graphical mouse and pointer configuration tool for Omarchy: cursor speed, one-click precision mode, scroll behavior, button remapping, synthetic button presses and live input testing — applied instantly to Hyprland.**

[![License: MIT](https://img.shields.io/github/license/meviusisback/mouse-settings)](LICENSE)
![Linux](https://img.shields.io/badge/linux-supported-1793d1)

![Mouse and pointer settings panel](preview.png)
![Mouse settings feature overview](infographic.png)

</div>

## Why

Mouse feel lives in Hyprland config files most people never want to hand-edit — sensitivity curves, scroll multipliers, side-button binds. This plugin turns all of it into sliders, cards and dropdowns: tune the pointer until it feels right, remap the extra buttons to things you actually use, and test every input live, with changes applying instantly and your manual config left alone.

## Features

- **Zero restart required** — changes apply instantly to Hyprland via runtime evaluation and persist across reboots.
- **One-click precision mode** — switch instantly between raw 1:1 flat input (gaming, CAD, pixel work) and dynamic acceleration, via the panel cards, a right-click on the top bar icon, or IPC. The bar icon's active highlight is solved against the bar's own surface, so Precision mode stays visible on a light bar as well as a dark one.
- **Customizable button remapping** — rebind side buttons and middle click to productivity actions (workspace switching, terminal launch, window management, move/resize, …); Super + drag and Super + wheel gestures configurable too.
- **Multiplier & natural scrolling** — scroll sensitivity from `0.2x` to `8.0x`, plus natural (touchpad/macOS-style) direction toggle.
- **Middle-button drag to scroll** — hold the middle button and move the mouse to scroll; applies immediately and persists across logins. While active, the middle button is reserved for drag-scrolling (middle-click paste/close-tab won't fire); Reset Defaults disables it. Turning it off reloads Hyprland to restore the device default.
- **Hardened writes** — atomic writes (`os.replace` + `fsync`), an advisory `fcntl.flock` that serialises cooperating writers when it can be taken (if the lock cannot be acquired the write still proceeds), contained write-through to a symlink's resolved target (allowed roots, same-basename `.lua` rule, ownership chain, refuses root), strict parameter allowlists.
- **Live input verification** — interactive test canvas confirms button presses, side keys and scroll direction immediately.
- **Simulate any button press** — emit real synthetic presses of Left, Right, Middle (274), Side Back (275) or Side Forward (276) from the Buttons tab or the CLI, to test remaps and Hyprland binds without the physical buttons (powered by `ydotool`).
- **Mouse battery indicator** — remaining percentage of your wireless mouse in the panel header and tooltip (via `upower`); hidden automatically when the mouse reports no battery. The status is polled every 3 s while the panel is open, once at shell startup, and after every change you apply from the panel, so the tooltip shows the reading from the last poll; the bar's Precision highlight follows Hyprland's `input:accel_profile` directly (a `hyprctl getoption` read every 3 s), so a change made from the CLI flips it too.
- **Smart device detection** — identifies your actual mouse even when keyboards and virtual devices appear in Hyprland's pointer list.

## Install

```bash
omarchy plugin add https://github.com/meviusisback/mouse-settings --enable
```

**Button simulation (optional):** synthetic presses rely on the user-space `ydotool` daemon (`ydotoold`) — install the `ydotool` package and keep its user service active.

**Dotfiles outside `$HOME` (optional):** if your `input.lua`/`bindings.lua` links into a dotfiles tree outside your home directory, set `MOUSE_CTL_ALLOWED_ROOT` to that tree's absolute path before Hyprland starts (e.g. in `hyprland.conf` via `env = MOUSE_CTL_ALLOWED_ROOT,/mnt/dotfiles/hypr`). The tree must be owned by you, not group/other-writable, and the same same-basename `.lua` rules apply inside it.

## Usage

Click the bar icon (`󰍽`, highlighted when Precision/Flat is active; tooltip shows device, profile and speed) to toggle the settings card; **right-click** flips instantly between Precision (Flat 1:1) and Dynamic acceleration.

Shell IPC:

**The Precision highlight is measured where it is drawn.** The bar icon's active mark is the theme's bar-active colour solved against the bar's own surface: when that colour would sit under 4.5:1 there (a pale bar, a theme whose active colour is close to its bar), it is mixed toward the bar's ink until it clears, keeping its hue. On a clear bar — one the bar reports as see-through, or whose fill alpha is below 0.99 — a plugin cannot sample what is really behind the bar, so the mark stays the bar's ink and a dash under the icon carries the state as a shape: the bar's own open-panel mark. The plugin cannot detect a glassy bar at all, because the bar reports it as opaque; there the mark is solved against the theme's bar colour and can be off over the blurred wallpaper, and the bar's own ink has the same blind spot. Nothing is hard-coded, so the mark follows every theme.

```bash
omarchy-shell meviusisback.mouse-settings toggle        # popup open/close
omarchy-shell meviusisback.mouse-settings toggleAccel  # Precision vs Dynamic
omarchy-shell meviusisback.mouse-settings open
omarchy-shell meviusisback.mouse-settings close
```

Direct CLI helper (`mouse_ctl.py`):

```bash
# Full JSON state of the mouse configuration
python3 ~/.config/omarchy/plugins/meviusisback.mouse-settings/mouse_ctl.py status

# Toggle acceleration profile / natural scroll directly
python3 ~/.config/omarchy/plugins/meviusisback.mouse-settings/mouse_ctl.py toggle-accel
python3 ~/.config/omarchy/plugins/meviusisback.mouse-settings/mouse_ctl.py toggle-natural-scroll

# Apply specific settings via JSON
python3 ~/.config/omarchy/plugins/meviusisback.mouse-settings/mouse_ctl.py apply --json-data '{
  "sensitivity": 0.2,
  "accel_profile": "flat",
  "natural_scroll": false,
  "scroll_factor": 1.4,
  "button_mappings": {
    "side_back": "prev_workspace",
    "side_forward": "next_workspace",
    "middle_click": "toggle_floating"
  }
}'

# Reset all mouse settings and button bindings to defaults
python3 ~/.config/omarchy/plugins/meviusisback.mouse-settings/mouse_ctl.py reset-defaults

# Simulate a physical mouse button press via ydotool
python3 ~/.config/omarchy/plugins/meviusisback.mouse-settings/mouse_ctl.py simulate-button --button side_back   # left|right|middle|side_back|side_forward
```

## Requirements

- Omarchy Linux with Hyprland (settings apply via runtime evaluation + `input.lua` / `bindings.lua`)
- `python3` (standard library — backend controller, atomic file I/O, notifications)
- `hyprctl` (ships with Hyprland — backend queries and the bar's Precision mark)
- `upower` — mouse battery indicator only
- `ydotool` package + active `ydotoold` user service — synthetic button presses only

## Configuration

Settings persist inside dedicated marker blocks in `~/.config/hypr/input.lua` and `~/.config/hypr/bindings.lua` (`-- [[ OMARCHY_MOUSE_SETTINGS_START ]]` … `_END`); all rules, comments and manual configuration outside the blocks are preserved:

```lua
-- [[ OMARCHY_MOUSE_SETTINGS_START ]]
hl.config({
  input = {
    sensitivity = 0.00,
    accel_profile = "flat",
    follow_mouse = 1,
    natural_scroll = false,
    touchpad = {
      natural_scroll = false,
    },
    left_handed = false,
    scroll_factor = 1.00,
    scroll_button = 0,
    scroll_button_lock = false,
    mouse_refocus = true,
  },
})
-- [[ OMARCHY_MOUSE_SETTINGS_END ]]
```

| Key | Meaning |
|---|---|
| `sensitivity` | Cursor speed, `-1.0` (slow) to `+1.0` (fast), step `0.05` |
| `accel_profile` | `flat` (Precision 1:1) or adaptive (Dynamic) |
| `natural_scroll` | Natural / mobile scroll direction |
| `scroll_factor` | Scroll step sensitivity, `0.2x`–`8.0x` |
| `left_handed` | Swap left/right click |
| `follow_mouse` | Focus follows cursor |
| `mouse_refocus` | Refocus the window under the cursor when the active one closes |
| `button_mappings` | `side_back`, `side_forward`, `middle_click` actions (prev/next workspace, Omarchy menu, terminal, focus move, move/resize window, …) |

Button event reference: `mouse:275` Side Back, `mouse:276` Side Forward, `mouse:274` Middle, `mouse:272/273` Super + drag, `mouse_up/down` Super + wheel.

## How it works

`mouse_ctl.py` is the backend: it applies settings to the live Hyprland session, persists them into the marker blocks with atomic writes (temp file + `fsync` + `os.replace` — the live path is never unlinked before the replacement exists, the rename is fd-relative so no path is re-resolved at commit time, and the directory is fsynced after the rename so the rename itself is durable; if that directory fsync fails the save still reports success but with `durable: false`). The lock on `~/.config/hypr/.mouse_ctl.lock` is advisory and best-effort, not an exclusive guarantee. The temp file is created in the resolved target's directory (via a held directory fd), so a dotfiles symlink pointing at another filesystem is written through to the real file in its own directory — the rename never crosses a mount boundary, so no `EXDEV` failure; note the temp file is a named file in that directory for the brief moment between creation and rename. If `input.lua`/`bindings.lua` is a symlink (dotfile manager, stow, chezmoi), the link is preserved and the write goes through to the resolved target — but only when the resolved target passes containment: it must be inside `~/.config/hypr`, or an existing regular `.lua` file with the same basename as the tracked config, in a directory chain up to `$HOME` owned by the invoking user and not group- or other-writable (`MOUSE_CTL_ALLOWED_ROOT` may admit one extra validated tree; `~/.bashrc` and other non-matching files are refused). File mode is preserved; ownership is never changed (the plugin refuses to run as root at all). An existing config that cannot be read safely (permission, I/O error, not a regular file, not valid UTF-8) aborts the save with an error and a non-zero exit — content is never replaced with an empty fallback. A write that fails for any reason (disk full, permissions, temp-file creation) is refused the same way: the previous config stays in place, nothing reports success, and no `hyprctl` eval or reload runs against a save that did not happen. Everything it reads back is finiteness-checked, clamped and matched against allowlists before it is used; subprocesses are spawned with argument vectors (no shell), and all dynamic strings render via QML `Text.PlainText`. `Panel.qml` is the interface (Motion / Scrolling / Buttons tabs, bar widget, test canvas); `Model.js` holds the label/tooltip formatting helpers.

## Removal

```bash
omarchy plugin remove meviusisback.mouse-settings
```

## License

MIT — see [LICENSE](LICENSE).
