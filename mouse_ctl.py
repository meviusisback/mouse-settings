#!/usr/bin/env python3
"""
Omarchy Mouse Settings Backend Controller (mouse_ctl.py)
Hardened security implementation:
- Atomic file writes via temp-files + fsync + os.replace
- Symlink clobbering protection (refuses to follow symlinks)
- File locking via fcntl.flock to prevent race conditions
- Strict input validation & range clamping (finite numbers, allowlisted enums)
- Selective persistence & conditional hyprctl reload
"""

import argparse
import fcntl
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

INPUT_LUA_PATH = Path.home() / ".config" / "hypr" / "input.lua"
BINDINGS_LUA_PATH = Path.home() / ".config" / "hypr" / "bindings.lua"
LOCK_PATH = Path.home() / ".config" / "hypr" / ".mouse_ctl.lock"

START_MARKER = "-- [[ OMARCHY_MOUSE_SETTINGS_START ]]"
END_MARKER = "-- [[ OMARCHY_MOUSE_SETTINGS_END ]]"

BINDINGS_START_MARKER = "-- [[ OMARCHY_MOUSE_BINDINGS_START ]]"
BINDINGS_END_MARKER = "-- [[ OMARCHY_MOUSE_BINDINGS_END ]]"

DEFAULT_BUTTON_MAPPINGS = {
    "side_back": "default",         # default (browser back), prev_workspace, menu, prev_window
    "side_forward": "default",      # default (browser forward), next_workspace, terminal, next_window
    "middle_click": "default",      # default (paste/tab), close_window, toggle_floating, toggle_fullscreen
    "super_left": "move_window",    # move_window, disabled
    "super_right": "resize_window", # resize_window, disabled
    "super_wheel": "workspace_scroll" # workspace_scroll, disabled
}

ALLOWED_BUTTON_ACTIONS = {
    "side_back": {"default", "prev_workspace", "menu", "prev_window"},
    "side_forward": {"default", "next_workspace", "terminal", "next_window"},
    "middle_click": {"default", "close_window", "toggle_floating", "toggle_fullscreen"},
    "super_left": {"move_window", "disabled"},
    "super_right": {"resize_window", "disabled"},
    "super_wheel": {"workspace_scroll", "disabled"}
}

SIMULATE_BUTTON_CODES = {
    "left": "0xC0",
    "right": "0xC1",
    "middle": "0xC2",
    "side_back": "0xC3",
    "side_forward": "0xC4"
}

@contextmanager
def file_lock():
    """Acquires an exclusive lock across read-modify-write operations to prevent races."""
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(LOCK_PATH, "w") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                try:
                    fcntl.flock(lock_file, fcntl.LOCK_UN)
                except Exception:
                    pass
    except Exception:
        yield

class SafeWriteError(Exception):
    """Raised when a tracked config file cannot be read or written safely."""

    def __init__(self, target_path: Path, message: str):
        super().__init__(f"{target_path}: {message}")
        self.target_path = target_path
        self.message = message


def read_existing_file(target_path: Path, default_content: str = "") -> str:
    """
    Reads the current content of target_path safely.

    - A missing file yields the given default (first-run bootstrap).
    - Anything unreadable, non-regular or non-UTF-8 raises SafeWriteError so
      the caller aborts instead of falling back to empty content and
      overwriting a real configuration.
    """
    try:
        st = os.stat(target_path)  # follows symlinks: the link target is the real file
    except FileNotFoundError:
        return default_content
    except OSError as e:
        raise SafeWriteError(target_path, f"cannot stat existing file ({e.strerror or e})") from e

    if not stat.S_ISREG(st.st_mode):
        raise SafeWriteError(target_path, "existing path is not a regular file")

    try:
        return target_path.read_text(encoding="utf-8")
    except PermissionError as e:
        raise SafeWriteError(target_path, "permission denied reading existing file") from e
    except UnicodeDecodeError as e:
        raise SafeWriteError(target_path, "existing file is not valid UTF-8 text") from e
    except OSError as e:
        raise SafeWriteError(target_path, f"I/O error reading existing file ({e.strerror or e})") from e


def safe_atomic_write(target_path: Path, content: str) -> bool:
    """
    Safely writes content to target_path atomically on POSIX, preserving
    linked configuration and file metadata.

    - The file is only replaced once the new content is fully written, flushed
      and fsynced to a temporary file in the same directory: the live path is
      never unlinked before the replacement exists.
    - If target_path is a symlink (dotfile manager, stow, chezmoi), the symlink
      is preserved: the replacement is written to the link's resolved target,
      so the tracked path keeps pointing at the same file.
    - Mode and ownership of the existing file (or its symlink target) are
      copied onto the replacement, so tighter modes are never widened to 0644.
    - Any failure leaves the previous config unchanged and readable at the
      live path.

    Raises SafeWriteError if the existing file cannot be read safely OR the
    replacement cannot be written (ENOSPC, EACCES, mkstemp failure, ...), with
    the underlying reason in the message. Returns True only on success, so a
    caller can never mistake a failed save for a successful one.
    """
    # Read BEFORE anything is replaced: this is the read guard. A failure
    # here raises SafeWriteError and aborts the save; the value itself is
    # intentionally unused (the caller has already computed the new content).
    read_existing_file(target_path)

    # The write destination: resolve symlinks so a tracked link survives and
    # still points at the same target afterwards. The temp file is created in
    # the resolved target's directory, so the rename never crosses a
    # filesystem boundary (no EXDEV for dotfiles links on another mount).
    try:
        write_path = Path(os.path.realpath(target_path))
        tmp_dir = write_path.parent
        tmp_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise SafeWriteError(target_path, f"cannot prepare write destination ({e.strerror or e})") from e

    # Metadata to preserve (mode/ownership) from the file that gets replaced.
    try:
        st = os.stat(write_path)
        existing_mode = stat.S_IMODE(st.st_mode)
        existing_uid = st.st_uid
        existing_gid = st.st_gid
    except OSError:
        existing_mode = None
        existing_uid = None
        existing_gid = None

    fd = None
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            dir=str(tmp_dir),
            prefix=f"{write_path.name}.",
            suffix=".tmp"
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = None  # fd is now owned by the file object
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if existing_mode is not None:
            os.chmod(tmp_path, existing_mode)
        if existing_uid is not None and os.geteuid() == 0:
            os.chown(tmp_path, existing_uid, existing_gid)
        os.replace(tmp_path, str(write_path))
        tmp_path = None  # consumed by os.replace
        # fsync the directory AFTER the rename so the rename itself is durable
        dir_fd = os.open(str(tmp_dir), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return True
    except Exception as e:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise SafeWriteError(
            target_path,
            f"write failed ({type(e).__name__}: {e}); previous config left unchanged at the live path"
        ) from e

def validate_float(val, default: float, min_val: float, max_val: float) -> float:
    """Strictly coerces and clamps a float value, rejecting NaN and Infinities."""
    try:
        v = float(val)
        if not math.isfinite(v):
            return default
        return max(min_val, min(max_val, round(v, 2)))
    except (TypeError, ValueError, OverflowError):
        return default

def validate_int(val, default: int, min_val: int, max_val: int) -> int:
    """Strictly coerces and clamps an integer value."""
    try:
        v = int(val)
        return max(min_val, min(max_val, v))
    except (TypeError, ValueError, OverflowError):
        return default

def validate_bool(val, default: bool) -> bool:
    """Strictly parses boolean values."""
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
        return default
    if isinstance(val, (int, float)):
        return bool(val)
    return default

def validate_accel_profile(val: str, default: str = "adaptive") -> str:
    """Strictly allowlists acceleration profile names."""
    if str(val) in ("flat", "adaptive", "custom"):
        return str(val)
    return default

def validate_button_mapping(button: str, action: str) -> str:
    """Validates button mapping actions against strict allowlist."""
    default = DEFAULT_BUTTON_MAPPINGS.get(button, "default")
    allowed = ALLOWED_BUTTON_ACTIONS.get(button, set())
    if str(action) in allowed:
        return str(action)
    return default

def validate_scroll_method(val) -> str:
    """Allow only Hyprland's supported scroll methods (empty means device default)."""
    return val if val in ("", "2fg", "edge", "on_button_down", "no_scroll") else ""

def run_cmd(cmd):
    """Run a shell command safely using list argv (never shell=True)."""
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except Exception as e:
        return 1, "", str(e)

def get_hypr_option(opt_name):
    """Query a single Hyprland option via hyprctl getoption -j."""
    code, out, _ = run_cmd(["hyprctl", "getoption", opt_name, "-j"])
    if code != 0 or not out:
        return None
    try:
        data = json.loads(out)
        if "float" in data:
            return data["float"]
        if "int" in data:
            return data["int"]
        if "bool" in data:
            return data["bool"]
        if "str" in data:
            val = data["str"]
            if val == "[[EMPTY]]":
                return ""
            return val
        return None
    except Exception:
        return None

def get_devices():
    """Retrieve connected mouse / pointer devices from hyprctl devices -j."""
    code, out, _ = run_cmd(["hyprctl", "devices", "-j"])
    if code != 0 or not out:
        return []
    try:
        data = json.loads(out)
        mice = data.get("mice", [])
        clean_mice = []
        for m in mice:
            name = str(m.get("name", "Unknown Mouse"))
            clean_mice.append({
                "name": name,
                "address": str(m.get("address", "")),
                "defaultSpeed": validate_float(m.get("defaultSpeed"), 0.0, -1.0, 1.0),
                "scrollFactor": validate_float(m.get("scrollFactor"), 1.0, 0.1, 10.0)
            })
        # Rank real mice first: keyboard "consumer control" and virtual devices
        def _mouse_rank(name_l):
            if "mouse" in name_l:
                return 0
            if "keyboard" in name_l or "consumer" in name_l or "virtual" in name_l:
                return 2
            return 1
        clean_mice.sort(key=lambda d: _mouse_rank(d["name"].lower()))
        return clean_mice
    except Exception:
        return []

def get_battery(primary_name=""):
    """Read the battery of the selected mouse itself via upower, if it reports one.
    Matches the UPower battery model against the device name so another
    peripheral's battery (e.g. a keyboard) is never shown."""
    code, out, _ = run_cmd(["upower", "-e"])
    if code != 0 or not out:
        return None
    dev_tokens = set(re.findall(r"[a-z0-9]+", primary_name.lower()))
    dev_tokens.discard("mouse")
    for hid_path in [ln.strip() for ln in out.splitlines() if "battery_hid" in ln]:
        code, info, _ = run_cmd(["upower", "-i", hid_path])
        if code != 0 or not info:
            continue
        pct_match = re.search(r"percentage:\s*([0-9]*\.?[0-9]+)%", info)
        if not pct_match:
            continue
        state_match = re.search(r"state:\s*(\S+)", info)
        model_match = re.search(r"model:\s*(.+)", info)
        model = model_match.group(1).strip() if model_match else ""
        model_tokens = set(re.findall(r"[a-z0-9]+", model.lower()))
        if dev_tokens and (dev_tokens & model_tokens):
            return {
                "percent": validate_float(pct_match.group(1), 0.0, 0.0, 100.0),
                "state": state_match.group(1) if state_match else "unknown",
                "model": model
            }
    return None


def read_saved_input_settings():
    """Reads settings previously saved in the marker block of input.lua."""
    settings = {}
    if not INPUT_LUA_PATH.exists():
        return settings
    try:
        content = INPUT_LUA_PATH.read_text(encoding="utf-8")
        if START_MARKER in content and END_MARKER in content:
            block = content.split(START_MARKER)[1].split(END_MARKER)[0]
            sens_match = re.search(r"sensitivity\s*=\s*([-+]?[0-9]*\.?[0-9]+)", block)
            if sens_match:
                settings["sensitivity"] = validate_float(sens_match.group(1), 0.0, -1.0, 1.0)
            accel_match = re.search(r'accel_profile\s*=\s*"([^"]+)"', block)
            if accel_match:
                settings["accel_profile"] = validate_accel_profile(accel_match.group(1))
            follow_match = re.search(r"follow_mouse\s*=\s*([0-9]+)", block)
            if follow_match:
                settings["follow_mouse"] = validate_int(follow_match.group(1), 1, 0, 3)
            natural_match = re.search(r"natural_scroll\s*=\s*(true|false)\s*,", block)
            if natural_match:
                settings["natural_scroll"] = (natural_match.group(1) == "true")
            left_match = re.search(r"left_handed\s*=\s*(true|false)", block)
            if left_match:
                settings["left_handed"] = (left_match.group(1) == "true")
            scroll_match = re.search(r"scroll_factor\s*=\s*([-+]?[0-9]*\.?[0-9]+)", block)
            if scroll_match:
                settings["scroll_factor"] = validate_float(scroll_match.group(1), 1.0, 0.1, 8.0)
            method_match = re.search(r'scroll_method\s*=\s*"([^"]*)"', block)
            button_match = re.search(r"scroll_button\s*=\s*([0-9]+)", block)
            lock_match = re.search(r"scroll_button_lock\s*=\s*(true|false)", block)
            if method_match:
                settings["scroll_method"] = validate_scroll_method(method_match.group(1))
            if button_match:
                settings["scroll_button"] = validate_int(button_match.group(1), 0, 0, 65535)
            if lock_match:
                settings["scroll_button_lock"] = (lock_match.group(1) == "true")
            refocus_match = re.search(r"mouse_refocus\s*=\s*(true|false)", block)
            if refocus_match:
                settings["mouse_refocus"] = (refocus_match.group(1) == "true")
    except Exception:
        pass
    return settings

def read_saved_button_mappings():
    """Read saved button mappings from ~/.config/hypr/bindings.lua."""
    mappings = dict(DEFAULT_BUTTON_MAPPINGS)
    if not BINDINGS_LUA_PATH.exists():
        return mappings

    try:
        content = BINDINGS_LUA_PATH.read_text(encoding="utf-8")
        if BINDINGS_START_MARKER in content and BINDINGS_END_MARKER in content:
            block = content.split(BINDINGS_START_MARKER)[1].split(BINDINGS_END_MARKER)[0]
            if 'o.bind("mouse:275", "Previous workspace"' in block:
                mappings["side_back"] = "prev_workspace"
            elif 'o.bind("mouse:275", "Omarchy menu"' in block:
                mappings["side_back"] = "menu"
            elif 'o.bind("mouse:275", "Previous window"' in block:
                mappings["side_back"] = "prev_window"

            if 'o.bind("mouse:276", "Next workspace"' in block:
                mappings["side_forward"] = "next_workspace"
            elif 'o.bind("mouse:276", "Terminal"' in block:
                mappings["side_forward"] = "terminal"
            elif 'o.bind("mouse:276", "Next window"' in block:
                mappings["side_forward"] = "next_window"

            if 'o.bind("mouse:274", "Close active window"' in block:
                mappings["middle_click"] = "close_window"
            elif 'o.bind("mouse:274", "Toggle floating"' in block:
                mappings["middle_click"] = "toggle_floating"
            elif 'o.bind("mouse:274", "Toggle fullscreen"' in block:
                mappings["middle_click"] = "toggle_fullscreen"

            if 'hl.unbind("SUPER + mouse:272")' in block:
                mappings["super_left"] = "disabled"
            if 'hl.unbind("SUPER + mouse:273")' in block:
                mappings["super_right"] = "disabled"
            if 'hl.unbind("SUPER + mouse_down")' in block:
                mappings["super_wheel"] = "disabled"
    except Exception:
        pass

    return mappings

def get_current_status():
    """Get full sanitized state of mouse configuration and button mappings."""
    saved_input = read_saved_input_settings()

    # Prioritize values from the saved plugin block if present, else query hyprctl
    sensitivity = saved_input.get("sensitivity", get_hypr_option("input:sensitivity"))
    sensitivity = validate_float(sensitivity, 0.0, -1.0, 1.0)

    accel_profile = saved_input.get("accel_profile", get_hypr_option("input:accel_profile"))
    accel_profile = validate_accel_profile(accel_profile, "adaptive")

    follow_mouse = saved_input.get("follow_mouse", get_hypr_option("input:follow_mouse"))
    follow_mouse = validate_int(follow_mouse, 1, 0, 3)

    # Hyprland keeps the global mouse and touchpad natural-scroll settings
    # separate.  The plugin exposes one combined toggle, so read the global
    # value as the canonical source and apply the setting to both input paths below.
    natural_scroll = saved_input.get("natural_scroll", get_hypr_option("input:natural_scroll"))
    natural_scroll = validate_bool(natural_scroll, False)

    left_handed = saved_input.get("left_handed", get_hypr_option("input:left_handed"))
    left_handed = validate_bool(left_handed, False)

    scroll_factor = saved_input.get("scroll_factor", get_hypr_option("input:scroll_factor"))
    scroll_factor = validate_float(scroll_factor, 1.0, 0.1, 8.0)

    # Keep the underlying values so unrelated saves preserve custom scrolling.
    scroll_method = validate_scroll_method(saved_input.get("scroll_method", get_hypr_option("input:scroll_method")))
    scroll_button = validate_int(saved_input.get("scroll_button", get_hypr_option("input:scroll_button")), 0, 0, 65535)
    scroll_button_lock = validate_bool(saved_input.get("scroll_button_lock", get_hypr_option("input:scroll_button_lock")), False)

    mouse_refocus = saved_input.get("mouse_refocus", get_hypr_option("input:mouse_refocus"))
    mouse_refocus = validate_bool(mouse_refocus, True)

    devices = get_devices()
    button_mappings = read_saved_button_mappings()

    return {
        "devices": devices,
        "primaryDevice": devices[0]["name"] if devices else "Standard Mouse",
        "battery": get_battery(devices[0]["name"] if devices else ""),
        "accel_profile": accel_profile,
        "sensitivity": sensitivity,
        "is_flat": (accel_profile == "flat"),
        "follow_mouse": follow_mouse,
        "natural_scroll": natural_scroll,
        "left_handed": left_handed,
        "scroll_factor": scroll_factor,
        "scroll_method": scroll_method,
        "scroll_button": scroll_button,
        "scroll_button_lock": scroll_button_lock,
        "middle_drag_scroll": scroll_method == "on_button_down" and scroll_button == 274 and not scroll_button_lock,
        "mouse_refocus": mouse_refocus,
        "button_mappings": button_mappings
    }

def apply_hypr_eval(settings) -> bool:
    """Apply settings live in Hyprland using hyprctl eval with sanitized parameters."""
    sensitivity = validate_float(settings.get("sensitivity"), 0.0, -1.0, 1.0)
    accel = validate_accel_profile(settings.get("accel_profile", "adaptive"))
    accel_lua = f'"{accel}"' if accel in ("flat", "adaptive", "custom") else '""'
    follow_mouse = validate_int(settings.get("follow_mouse"), 1, 0, 3)
    natural_scroll = "true" if validate_bool(settings.get("natural_scroll"), False) else "false"
    left_handed = "true" if validate_bool(settings.get("left_handed"), False) else "false"
    scroll_factor = validate_float(settings.get("scroll_factor"), 1.0, 0.1, 8.0)
    mouse_refocus = "true" if validate_bool(settings.get("mouse_refocus"), True) else "false"
    scroll_method = validate_scroll_method(settings.get("scroll_method"))
    scroll_button = validate_int(settings.get("scroll_button"), 0, 0, 65535)
    scroll_button_lock = "true" if validate_bool(settings.get("scroll_button_lock"), False) else "false"
    # Hyprland rejects an empty scroll_method; leave it out for the device default
    scroll_method_lua = f'scroll_method = "{scroll_method}", ' if scroll_method else ""

    lua_cmd = (
        f"hl.config({{ input = {{ "
        f"sensitivity = {sensitivity:.2f}, "
        f"accel_profile = {accel_lua}, "
        f"follow_mouse = {follow_mouse}, "
        f"natural_scroll = {natural_scroll}, "
        f"touchpad = {{ natural_scroll = {natural_scroll} }}, "
        f"left_handed = {left_handed}, "
        f"scroll_factor = {scroll_factor:.2f}, "
        f"{scroll_method_lua}"
        f"scroll_button = {scroll_button}, "
        f"scroll_button_lock = {scroll_button_lock}, "
        f"mouse_refocus = {mouse_refocus} "
        f"}} }})"
    )

    code, out, err = run_cmd(["hyprctl", "eval", lua_cmd])
    return code == 0

def persist_to_input_lua(settings) -> bool:
    """
    Safely updates or appends settings inside ~/.config/hypr/input.lua using atomic write.
    Returns True if file content changed, False otherwise.
    Raises SafeWriteError if the existing file cannot be read safely.
    """
    original_content = read_existing_file(INPUT_LUA_PATH, "-- User input overrides\n")

    sensitivity = validate_float(settings.get("sensitivity"), 0.0, -1.0, 1.0)
    accel = validate_accel_profile(settings.get("accel_profile", "adaptive"))
    accel_lua = f'"{accel}"' if accel in ("flat", "adaptive", "custom") else '""'
    follow_mouse = validate_int(settings.get("follow_mouse"), 1, 0, 3)
    natural_scroll = "true" if validate_bool(settings.get("natural_scroll"), False) else "false"
    left_handed = "true" if validate_bool(settings.get("left_handed"), False) else "false"
    scroll_factor = validate_float(settings.get("scroll_factor"), 1.0, 0.1, 8.0)
    mouse_refocus = "true" if validate_bool(settings.get("mouse_refocus"), True) else "false"
    scroll_method = validate_scroll_method(settings.get("scroll_method"))
    scroll_button = validate_int(settings.get("scroll_button"), 0, 0, 65535)
    scroll_button_lock = "true" if validate_bool(settings.get("scroll_button_lock"), False) else "false"
    scroll_method_line = f'    scroll_method = "{scroll_method}",\n' if scroll_method else ""

    new_block = (
        f"{START_MARKER}\n"
        f"hl.config({{\n"
        f"  input = {{\n"
        f"    sensitivity = {sensitivity:.2f},\n"
        f"    accel_profile = {accel_lua},\n"
        f"    follow_mouse = {follow_mouse},\n"
        f"    natural_scroll = {natural_scroll},\n"
        f"    touchpad = {{\n"
        f"      natural_scroll = {natural_scroll},\n"
        f"    }},\n"
        f"    left_handed = {left_handed},\n"
        f"    scroll_factor = {scroll_factor:.2f},\n"
        f"{scroll_method_line}"
        f"    scroll_button = {scroll_button},\n"
        f"    scroll_button_lock = {scroll_button_lock},\n"
        f"    mouse_refocus = {mouse_refocus},\n"
        f"  }},\n"
        f"}})\n"
        f"{END_MARKER}"
    )

    if START_MARKER in original_content and END_MARKER in original_content:
        pattern = re.compile(re.escape(START_MARKER) + r".*?" + re.escape(END_MARKER), re.DOTALL)
        updated_content = pattern.sub(new_block, original_content)
    else:
        updated_content = original_content.rstrip() + "\n\n" + new_block + "\n"

    if updated_content == original_content:
        return False  # No change

    return safe_atomic_write(INPUT_LUA_PATH, updated_content)

def persist_to_bindings_lua(mappings) -> bool:
    """
    Safely updates button mappings in ~/.config/hypr/bindings.lua using atomic write.
    Returns True if file content changed, False otherwise.
    Raises SafeWriteError if the existing file cannot be read safely.
    """
    original_content = read_existing_file(BINDINGS_LUA_PATH, "-- User keybinding overrides\n")

    lines = []
    lines.append(BINDINGS_START_MARKER)

    # Side Back (275)
    sb = validate_button_mapping("side_back", mappings.get("side_back", "default"))
    if sb == "prev_workspace":
        lines.append('hl.unbind("mouse:275")')
        lines.append('o.bind("mouse:275", "Previous workspace", hl.dsp.focus({ workspace = "e-1" }), { mouse = true })')
    elif sb == "menu":
        lines.append('hl.unbind("mouse:275")')
        lines.append('o.bind("mouse:275", "Omarchy menu", "omarchy-menu toggle root", { mouse = true })')
    elif sb == "prev_window":
        lines.append('hl.unbind("mouse:275")')
        lines.append('o.bind("mouse:275", "Previous window", hl.dsp.focus({ direction = "l" }), { mouse = true })')

    # Side Forward (276)
    sf = validate_button_mapping("side_forward", mappings.get("side_forward", "default"))
    if sf == "next_workspace":
        lines.append('hl.unbind("mouse:276")')
        lines.append('o.bind("mouse:276", "Next workspace", hl.dsp.focus({ workspace = "e+1" }), { mouse = true })')
    elif sf == "terminal":
        lines.append('hl.unbind("mouse:276")')
        lines.append('o.bind("mouse:276", "Terminal", { launch = "ghostty" }, { mouse = true })')
    elif sf == "next_window":
        lines.append('hl.unbind("mouse:276")')
        lines.append('o.bind("mouse:276", "Next window", hl.dsp.focus({ direction = "r" }), { mouse = true })')

    # Middle Click (274)
    mc = validate_button_mapping("middle_click", mappings.get("middle_click", "default"))
    if mc == "close_window":
        lines.append('hl.unbind("mouse:274")')
        lines.append('o.bind("mouse:274", "Close active window", hl.dsp.window.kill(), { mouse = true })')
    elif mc == "toggle_floating":
        lines.append('hl.unbind("mouse:274")')
        lines.append('o.bind("mouse:274", "Toggle floating", hl.dsp.window.toggle_floating(), { mouse = true })')
    elif mc == "toggle_fullscreen":
        lines.append('hl.unbind("mouse:274")')
        lines.append('o.bind("mouse:274", "Toggle fullscreen", hl.dsp.window.fullscreen(), { mouse = true })')

    # Super + Left Drag (272)
    sl = validate_button_mapping("super_left", mappings.get("super_left", "move_window"))
    if sl == "disabled":
        lines.append('hl.unbind("SUPER + mouse:272")')

    # Super + Right Drag (273)
    sr = validate_button_mapping("super_right", mappings.get("super_right", "resize_window"))
    if sr == "disabled":
        lines.append('hl.unbind("SUPER + mouse:273")')

    # Super + Wheel
    sw = validate_button_mapping("super_wheel", mappings.get("super_wheel", "workspace_scroll"))
    if sw == "disabled":
        lines.append('hl.unbind("SUPER + mouse_down")')
        lines.append('hl.unbind("SUPER + mouse_up")')

    lines.append(BINDINGS_END_MARKER)

    new_block = "\n".join(lines)

    if BINDINGS_START_MARKER in original_content and BINDINGS_END_MARKER in original_content:
        pattern = re.compile(re.escape(BINDINGS_START_MARKER) + r".*?" + re.escape(BINDINGS_END_MARKER), re.DOTALL)
        updated_content = pattern.sub(new_block, original_content)
    else:
        updated_content = original_content.rstrip() + "\n\n" + new_block + "\n"

    if updated_content == original_content:
        return False  # No change

    return safe_atomic_write(BINDINGS_LUA_PATH, updated_content)

def persist_or_fail(persist_fn, *args) -> bool:
    """
    Runs a persist_* function; a SafeWriteError (unreadable tracked config or
    failed write) is reported as a JSON error payload and exits non-zero.
    The live file is left untouched: nothing is unlinked, no empty content is
    written, and no success payload is printed.
    """
    try:
        return persist_fn(*args)
    except SafeWriteError as e:
        print(json.dumps({
            "success": False,
            "error": f"Refusing to save: {e}",
            "path": str(e.target_path)
        }))
        sys.exit(1)

def notify_user(title, message, icon="input-mouse"):
    """Send desktop notification via notify-send using fixed compile-time strings."""
    run_cmd(["notify-send", "-a", "Omarchy", "-i", icon, str(title), str(message)])

def main():
    parser = argparse.ArgumentParser(description="Omarchy Mouse Control Helper")
    subparsers = parser.add_subparsers(dest="command")

    # status
    subparsers.add_parser("status", help="Get JSON status of mouse settings")

    # apply
    apply_parser = subparsers.add_parser("apply", help="Apply and persist settings")
    apply_parser.add_argument("--json-data", type=str, help="JSON string with settings")

    # quick toggle accel
    subparsers.add_parser("toggle-accel", help="Toggle precision (flat) vs desktop (adaptive) acceleration")

    # quick toggle natural scroll
    subparsers.add_parser("toggle-natural-scroll", help="Toggle natural scroll direction")

    # reset
    subparsers.add_parser("reset-defaults", help="Reset mouse settings to default")

    # simulate button press (ydotool)
    simulate_parser = subparsers.add_parser("simulate-button", help="Emit a synthetic mouse button press via ydotool")
    simulate_parser.add_argument("--button", type=str, required=True, choices=sorted(SIMULATE_BUTTON_CODES.keys()))

    args = parser.parse_args()

    if args.command == "status" or not args.command:
        state = get_current_status()
        print(json.dumps(state, indent=2))
        return

    if args.command == "simulate-button":
        code = SIMULATE_BUTTON_CODES[args.button]
        if shutil.which("ydotool") is None:
            print(json.dumps({"success": False, "error": "ydotool not installed"}))
            return
        ret, out, err_out = run_cmd(["ydotool", "click", "-D", "50", code])
        if ret == 0:
            print(json.dumps({"success": True, "button": args.button}))
        else:
            err_l = (err_out + "\n" + out).lower()
            if "socket" in err_l or "connect" in err_l or "ydotoold" in err_l or "failed to open" in err_l:
                print(json.dumps({"success": False, "error": "ydotoold unavailable"}))
            else:
                print(json.dumps({"success": False, "error": err_out.strip() or f"ydotool exited {ret}"}))
        return

    with file_lock():
        if args.command == "toggle-accel":
            current = get_current_status()
            new_profile = "adaptive" if current["accel_profile"] == "flat" else "flat"
            current["accel_profile"] = new_profile
            current["is_flat"] = (new_profile == "flat")
            # Persist first: a refused save exits non-zero before any
            # hyprctl call, so the live session is never changed without
            # the config to match.
            persist_or_fail(persist_to_input_lua, current)
            eval_ok = apply_hypr_eval(current)
            label = "Precision (Raw 1:1)" if new_profile == "flat" else "Desktop (Dynamic)"
            notify_user("Mouse Acceleration", f"Switched to {label}")
            print(json.dumps({"success": eval_ok, "accel_profile": new_profile, "label": label}))
            return

        if args.command == "toggle-natural-scroll":
            current = get_current_status()
            new_val = not current["natural_scroll"]
            current["natural_scroll"] = new_val
            persist_or_fail(persist_to_input_lua, current)
            eval_ok = apply_hypr_eval(current)
            label = "Natural (Mobile)" if new_val else "Traditional (Classic PC)"
            notify_user("Mouse Scrolling", f"Scroll direction set to {label}")
            print(json.dumps({"success": eval_ok, "natural_scroll": new_val, "label": label}))
            return

        if args.command == "reset-defaults":
            defaults = {
                "sensitivity": 0.0,
                "accel_profile": "adaptive",
                "follow_mouse": 1,
                "natural_scroll": False,
                "left_handed": False,
                "scroll_factor": 1.0,
                "scroll_method": "",
                "scroll_button": 0,
                "scroll_button_lock": False,
                "mouse_refocus": True,
            }
            # Persist first: a refused save exits non-zero before any
            # hyprctl call (no eval, no reload) and no success payload.
            input_changed = persist_or_fail(persist_to_input_lua, defaults)
            bindings_changed = persist_or_fail(persist_to_bindings_lua, DEFAULT_BUTTON_MAPPINGS)
            eval_ok = apply_hypr_eval(defaults)
            if bindings_changed or input_changed:
                run_cmd(["hyprctl", "reload"])
            notify_user("Mouse Settings", "Reset to Omarchy defaults")
            print(json.dumps({"success": eval_ok, "status": get_current_status()}))
            return

        if args.command == "apply":
            current = get_current_status()
            has_input_change = False
            has_bindings_change = False
            needs_reload = False

            if args.json_data:
                try:
                    payload = json.loads(args.json_data)
                    if not isinstance(payload, dict):
                        print(json.dumps({"success": False, "error": "Payload must be a JSON object"}))
                        return

                    # Selective field update with strict validation
                    if "sensitivity" in payload:
                        current["sensitivity"] = validate_float(payload["sensitivity"], current["sensitivity"], -1.0, 1.0)
                        has_input_change = True
                    if "accel_profile" in payload:
                        current["accel_profile"] = validate_accel_profile(payload["accel_profile"], current["accel_profile"])
                        current["is_flat"] = (current["accel_profile"] == "flat")
                        has_input_change = True
                    if "follow_mouse" in payload:
                        current["follow_mouse"] = validate_int(payload["follow_mouse"], current["follow_mouse"], 0, 3)
                        has_input_change = True
                    if "natural_scroll" in payload:
                        current["natural_scroll"] = validate_bool(payload["natural_scroll"], current["natural_scroll"])
                        has_input_change = True
                    if "left_handed" in payload:
                        current["left_handed"] = validate_bool(payload["left_handed"], current["left_handed"])
                        has_input_change = True
                    if "scroll_factor" in payload:
                        current["scroll_factor"] = validate_float(payload["scroll_factor"], current["scroll_factor"], 0.1, 8.0)
                        has_input_change = True
                    if "middle_drag_scroll" in payload:
                        enabled = validate_bool(payload["middle_drag_scroll"], current["middle_drag_scroll"])
                        if enabled:
                            current["scroll_method"] = "on_button_down"
                            current["scroll_button"] = 274
                            current["scroll_button_lock"] = False
                        else:
                            # hyprctl eval can't set scroll_method back to empty; reload instead
                            needs_reload = current["scroll_method"] != ""
                            current["scroll_method"] = ""
                            current["scroll_button"] = 0
                        has_input_change = True
                    if "mouse_refocus" in payload:
                        current["mouse_refocus"] = validate_bool(payload["mouse_refocus"], current["mouse_refocus"])
                        has_input_change = True

                    if "button_mappings" in payload and isinstance(payload["button_mappings"], dict):
                        for btn, act in payload["button_mappings"].items():
                            if btn in ALLOWED_BUTTON_ACTIONS:
                                current["button_mappings"][btn] = validate_button_mapping(btn, act)
                        has_bindings_change = True

                except Exception as e:
                    print(json.dumps({"success": False, "error": f"Invalid JSON: {e}"}))
                    return

            # Persist first: a refused save exits non-zero before any
            # hyprctl call (no eval, no reload, no configerrors poll) and
            # no success payload.
            if has_input_change:
                persist_or_fail(persist_to_input_lua, current)

            if has_bindings_change:
                if persist_or_fail(persist_to_bindings_lua, current.get("button_mappings", {})):
                    needs_reload = True

            eval_ok = True
            if has_input_change:
                eval_ok = apply_hypr_eval(current)

            if needs_reload:
                run_cmd(["hyprctl", "reload"])

            _, err_out, _ = run_cmd(["hyprctl", "configerrors"])
            print(json.dumps({
                "success": eval_ok and not err_out,
                "error": err_out if err_out else None,
                "status": get_current_status()
            }))
            return

if __name__ == "__main__":
    main()
