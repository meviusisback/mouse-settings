#!/usr/bin/env python3
"""
Omarchy Mouse Settings Backend Controller (mouse_ctl.py)
Hardened security implementation:
- Contained atomic writes: a symlinked config is written through to its
  resolved target only when that target passes the containment checks below
- Containment: resolved targets must be an existing same-basename .lua file
  under the allowed root(s), every parent owned by the invoking user and not
  group/other-writable, and the validated directory is re-proven at rename
  time (TOCTOU guard)
- Atomic file writes via temp-files + fsync + os.replace; the live path is
  never unlinked before the replacement exists
- Refuses to run as root; refuses unreadable or non-regular existing files
  and never falls back to empty content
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

# Directory of the live config files, and the invoking user's home. Both are
# resolved once here; every resolved write target must sit inside the hypr
# tree (or satisfy the dotfiles rule under HOME_DIR / MOUSE_CTL_ALLOWED_ROOT,
# see resolve_write_target). Tests patch these globals to a sandbox so the
# suite never touches the real home.
HOME_DIR = Path.home()
HYPR_CONFIG_DIR = Path.home() / ".config" / "hypr"

# Set by safe_atomic_write: True when the post-rename directory fsync
# succeeded (the rename is durable), False when the rename committed but
# its durability could not be confirmed. Reset at each save.
LAST_SAVE_DURABLE = True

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
    """Acquires an advisory lock across read-modify-write operations to
    prevent races between cooperating writers. If the lock cannot be taken
    the write still proceeds; a failing lock directory is reported as a
    SafeWriteError, never a traceback."""
    lock_file = None
    try:
        try:
            LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
            lock_file = open(LOCK_PATH, "w")
        except OSError as e:
            raise SafeWriteError(LOCK_PATH, f"cannot open lock file ({e.strerror or e})") from e
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_UN)
            except Exception:
                pass
    finally:
        if lock_file is not None:
            try:
                lock_file.close()
            except Exception:
                pass

class SafeWriteError(Exception):
    """Raised when a tracked config file cannot be read or written safely."""

    def __init__(self, target_path: Path, message: str):
        super().__init__(f"{target_path}: {message}")
        self.target_path = target_path
        self.message = message


def _commonpath_ok(candidate: str, root: str) -> bool:
    """True when the fully resolved candidate path lies inside the fully
    resolved root. Uses os.path.commonpath, never string prefixes."""
    try:
        return os.path.commonpath([candidate, root]) == root
    except ValueError:
        # Disjoint drives / mix of absolute-relative: treat as outside
        return False


def _check_dir_ownership(dir_path: Path, up_to: Path) -> None:
    """
    Containment ownership checks: dir_path and each ancestor up to and
    including `up_to` must be owned by the invoking user and must not be
    group- or other-writable. Raises SafeWriteError otherwise.
    """
    euid = os.geteuid()
    stop = Path(os.path.realpath(up_to))
    cur = Path(os.path.realpath(dir_path))
    while True:
        try:
            st = os.stat(cur)
        except OSError as e:
            raise SafeWriteError(up_to, f"cannot stat config directory {cur} ({e.strerror or e})") from e
        if st.st_uid != euid:
            raise SafeWriteError(up_to, f"directory {cur} is owned by uid {st.st_uid}, not by the invoking user")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise SafeWriteError(up_to, f"directory {cur} is group- or other-writable")
        if cur == stop or cur == cur.parent:
            break
        cur = cur.parent


def _allowed_roots():
    """The optional extra allowed root from MOUSE_CTL_ALLOWED_ROOT, validated.
    Returns (root_path, error_message); (None, msg) when unset or invalid.
    The root itself AND its ancestors up to / must not be group- or
    other-writable, so another user cannot swap the tree."""
    raw = os.environ.get("MOUSE_CTL_ALLOWED_ROOT", "").strip()
    if not raw:
        return None, None
    root = Path(os.path.realpath(raw))
    if not root.is_absolute():
        return None, f"MOUSE_CTL_ALLOWED_ROOT must be an absolute path, got {raw!r}"
    if root in (Path("/"), Path("/home"), Path("/etc"), Path("/usr"), Path("/tmp")):
        return None, f"MOUSE_CTL_ALLOWED_ROOT must not be {root}"
    try:
        st = os.stat(root)
    except OSError as e:
        return None, f"MOUSE_CTL_ALLOWED_ROOT {root} is not usable ({e.strerror or e})"
    if not stat.S_ISDIR(st.st_mode):
        return None, f"MOUSE_CTL_ALLOWED_ROOT {root} is not a directory"
    if st.st_uid != os.geteuid():
        return None, f"MOUSE_CTL_ALLOWED_ROOT {root} is owned by uid {st.st_uid}, not by the invoking user"
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return None, f"MOUSE_CTL_ALLOWED_ROOT {root} is group- or other-writable"
    anc = root.parent
    while anc != anc.parent:
        try:
            ast = os.stat(anc)
        except OSError as e:
            return None, f"MOUSE_CTL_ALLOWED_ROOT ancestor {anc} is not usable ({e.strerror or e})"
        if ast.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return None, f"MOUSE_CTL_ALLOWED_ROOT ancestor {anc} is group- or other-writable"
        anc = anc.parent
    return root, None


def resolve_write_target(target_path: Path):
    """
    Resolves and validates the write destination for a tracked config path.

    Containment rules (all resolved with realpath once; the returned path is
    the ONLY path used for stat, mode copy and rename — no re-traversal):

    - The resolved target must be inside realpath(HYPR_CONFIG_DIR) — the
      normal, always-allowed case — OR all of:
      - it is an existing regular file whose name ends .lua AND whose
        basename equals the tracked config's basename (so a stow/chezmoi
        link to ~/dotfiles/hypr/input.lua works, but ~/.bashrc is refused);
      - every directory from the target's directory up to HOME_DIR is owned
        by the invoking user and not group- or other-writable;
      - MOUSE_CTL_ALLOWED_ROOT (optional env var) admits one extra tree with
        the same rules: absolute real path, not /, /home, /etc, /usr or
        /tmp, owned by the user, not group/other-writable.
    - A dangling link is refused: no parent directory is created for it.
    - The resolved target, if it exists, must be a regular file (a directory,
      FIFO or device is refused) — this check runs in the in-hypr branch too.
    - The bootstrap branch (tracked path missing) applies the same checks:
      its resolved parent must be inside an allowed root with a clean
      ownership chain.
    """
    if os.geteuid() == 0:
        raise SafeWriteError(target_path, "refusing to run as root; nothing in this plugin needs root")

    tracked_name = target_path.name

    try:
        live_st = os.lstat(target_path)
    except FileNotFoundError:
        # Missing tracked file: first-run bootstrap at the default location.
        # Same containment rules apply: the resolved parent must be inside
        # an allowed root with a clean ownership chain. No mkdir happens
        # here — the temp file is created later inside the validated dir.
        resolved = Path(os.path.realpath(target_path))
        _validate_bootstrap_parent(target_path, resolved)
        return resolved, None
    except OSError as e:
        raise SafeWriteError(target_path, f"cannot stat tracked path ({e.strerror or e})") from e

    if live_st.st_uid != os.geteuid():
        raise SafeWriteError(target_path, f"tracked path is owned by uid {live_st.st_uid}, not by the invoking user")

    is_link = stat.S_ISLNK(live_st.st_mode)

    # Resolve ONCE. Everything below uses this single resolved path.
    if is_link:
        try:
            raw = os.readlink(target_path)
        except OSError as e:
            raise SafeWriteError(target_path, f"cannot read tracked symlink ({e.strerror or e})") from e
        candidate = Path(raw) if os.path.isabs(raw) else (target_path.parent / raw)
        resolved = Path(os.path.realpath(candidate))
    else:
        resolved = Path(os.path.realpath(target_path))
    resolved_parent = resolved.parent

    hypr_root = Path(os.path.realpath(HYPR_CONFIG_DIR))
    env_root, env_err = _allowed_roots()
    if env_err:
        raise SafeWriteError(target_path, env_err)

    in_hypr = _commonpath_ok(str(resolved_parent), str(hypr_root))
    in_home = _commonpath_ok(str(resolved_parent), str(HOME_DIR))
    in_env = env_root is not None and _commonpath_ok(str(resolved_parent), str(env_root))

    if in_hypr:
        # Inside the hypr config tree: the normal case. Ownership up to and
        # including the hypr dir must be clean, and the target — which exists
        # whenever we did not take the bootstrap branch — must be a regular
        # file (a directory/FIFO/device swapped in for input.lua is refused).
        _check_dir_ownership(resolved_parent, hypr_root)
        try:
            st = os.stat(resolved)
        except OSError as e:
            raise SafeWriteError(target_path, f"cannot stat resolved config ({e.strerror or e})") from e
        if not stat.S_ISREG(st.st_mode):
            kind = "directory" if stat.S_ISDIR(st.st_mode) else ("FIFO" if stat.S_ISFIFO(st.st_mode) else "special file")
            raise SafeWriteError(target_path, f"resolved target is a {kind}, not a regular file")
    elif (in_home or in_env) and is_link:
        # A dotfiles-style link elsewhere under HOME_DIR (or the env root):
        # admitted only when it resolves to an existing regular .lua file
        # with the tracked basename, in a user-owned, non-group/other-writable
        # directory chain up to HOME_DIR (or the env root).
        try:
            st = os.stat(resolved)
        except FileNotFoundError as e:
            raise SafeWriteError(
                target_path,
                "dangling symlink: its target does not exist; no parent directory will be created"
            ) from e
        except OSError as e:
            raise SafeWriteError(target_path, f"cannot stat resolved link target ({e.strerror or e})") from e
        if resolved.name != tracked_name or not resolved.name.endswith(".lua"):
            raise SafeWriteError(
                target_path,
                f"link target {resolved} must be an existing .lua file named like the tracked config ({tracked_name})"
            )
        if not stat.S_ISREG(st.st_mode):
            kind = "directory" if stat.S_ISDIR(st.st_mode) else ("FIFO" if stat.S_ISFIFO(st.st_mode) else "special file")
            raise SafeWriteError(target_path, f"resolved target is a {kind}, not a regular file")
        root_for_chain = env_root if (in_env and not in_home) else HOME_DIR
        _check_dir_ownership(resolved_parent, root_for_chain)
    elif (in_home or in_env) and not is_link:
        # A regular file directly outside the hypr tree (e.g. the live path
        # was moved): keep it only if it already is the tracked .lua file.
        try:
            st = os.stat(resolved)
        except OSError as e:
            raise SafeWriteError(target_path, f"cannot stat existing config ({e.strerror or e})") from e
        if resolved.name != tracked_name or not resolved.name.endswith(".lua") or not stat.S_ISREG(st.st_mode):
            raise SafeWriteError(target_path, "tracked path outside the hypr tree must be a regular .lua file")
        root_for_chain = env_root if (in_env and not in_home) else HOME_DIR
        _check_dir_ownership(resolved_parent, root_for_chain)
    else:
        raise SafeWriteError(
            target_path,
            f"resolved target {resolved} is outside the allowed roots "
            f"({hypr_root}" + (f", {env_root}" if env_root else "") + " and same-basename .lua under $HOME)"
        )

    return resolved, live_st


def _validate_bootstrap_parent(target_path: Path, resolved: Path) -> None:
    """Containment for the bootstrap branch (tracked file missing): the
    resolved parent must be inside an allowed root (the hypr tree, or an
    env root under HOME) with a clean ownership chain up to the nearest
    existing ancestor. No directory is created here."""
    hypr_root = Path(os.path.realpath(HYPR_CONFIG_DIR))
    env_root, env_err = _allowed_roots()
    if env_err:
        raise SafeWriteError(target_path, env_err)
    resolved_parent = resolved.parent
    in_hypr = _commonpath_ok(str(resolved_parent), str(hypr_root))
    in_home = _commonpath_ok(str(resolved_parent), str(HOME_DIR))
    in_env = env_root is not None and _commonpath_ok(str(resolved_parent), str(env_root))
    if in_hypr:
        _check_dir_ownership(resolved_parent, hypr_root)
    elif in_home or in_env:
        root_for_chain = env_root if (in_env and not in_home) else HOME_DIR
        # Walk up to the nearest existing ancestor and validate from there.
        cur = resolved_parent
        while not cur.exists():
            cur = cur.parent
        _check_dir_ownership(cur, root_for_chain)
    else:
        raise SafeWriteError(
            target_path,
            f"resolved target {resolved} is outside the allowed roots "
            f"({hypr_root}" + (f", {env_root}" if env_root else "") + " and same-basename .lua under $HOME)"
        )


def read_existing_file(target_path: Path, default_content: str = "") -> str:
    """
    Reads the current content of target_path safely.

    - A missing file yields the given default (first-run bootstrap).
    - Anything unreadable, non-regular, non-UTF-8 or outside the containment
      rules raises SafeWriteError so the caller aborts instead of falling
      back to empty content and overwriting a real configuration.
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
    linked configuration and file metadata, with containment.

    - Resolve once: `resolve_write_target()` computes the single resolved
      destination and validates containment (allowed roots, same-basename
      .lua rule, ownership chain, no dangling links, no root euid). The
      resolved path is used for the stat, the mode copy and the rename —
      the link is never re-traversed after validation.
    - TOCTOU guard: an O_DIRECTORY fd is held on the validated parent
      directory from validation to commit; the temp file is created inside
      that held directory and the rename lands on a path verified (via the
      held fd's identity) immediately before the commit. If the directory
      is swapped for anything else mid-save (e.g. ~/.config/hypr replaced
      by a link), the fd's (st_dev, st_ino) no longer matches the validated
      identity and the write aborts with SafeWriteError.
    - The file is only replaced once the new content is fully written,
      flushed and fsynced: the live path is never unlinked before the
      replacement exists, and the directory is fsynced AFTER the rename so
      the rename itself is durable.
    - Symlink preservation: the write goes through to the resolved in-root
      target; the symlink itself survives.
    - Mode of the existing file (or its symlink target) is copied onto the
      replacement, so tighter modes are never widened to 0644. Ownership is
      never chowned: the plugin refuses to run as root, so the replacement
      is always created by the invoking user.
    - The rename is fd-relative on both sides (src_dir_fd/dst_dir_fd), so
      no path is re-resolved at commit time. Note: the temp file is a NAMED
      file in the target directory for the brief moment between creation
      and rename (mkstemp through /proc/self/fd); an O_TMPFILE + linkat
      approach would avoid the name window but is not portable to all
      filesystems, so the plain named temp is used.
    - Any failure leaves the previous config unchanged and readable at the
      live path. If the post-rename directory fsync fails, the write still
      succeeded and this is signalled via the module-level LAST_SAVE_DURABLE
      flag (False = rename committed but not proven durable).

    Raises SafeWriteError if the file cannot be read safely, the write
    destination fails containment, or the replacement cannot be written.
    Returns True only on success.
    """
    # Read BEFORE anything is replaced: this is the read guard. A failure
    # here raises SafeWriteError and aborts the save; the value itself is
    # intentionally unused (the caller has already computed the new content).
    read_existing_file(target_path)

    # Resolve + contain ONCE. No second resolution after this point.
    write_path, _live_st = resolve_write_target(target_path)
    validated_parent = write_path.parent

    # The identity of the validated parent directory, captured at validation
    # time and re-proven immediately before the commit.
    try:
        parent_st = os.stat(validated_parent)
        validated_dir_id = (parent_st.st_dev, parent_st.st_ino)
    except OSError as e:
        raise SafeWriteError(target_path, f"cannot stat validated parent directory ({e.strerror or e})") from e

    # Metadata to preserve (mode) from the file that gets replaced.
    try:
        st = os.stat(write_path)
        existing_mode = stat.S_IMODE(st.st_mode) if stat.S_ISREG(st.st_mode) else None
    except OSError:
        existing_mode = None

    # Hold an O_DIRECTORY fd on the validated parent for the whole commit.
    try:
        held_dir_fd = os.open(str(validated_parent), os.O_RDONLY | os.O_DIRECTORY)
    except OSError as e:
        raise SafeWriteError(target_path, f"cannot open validated parent directory ({e.strerror or e})") from e

    fd = None
    tmp_name = None
    durable = False
    global LAST_SAVE_DURABLE
    LAST_SAVE_DURABLE = True
    try:
        # The temp file is created via the held directory fd, so it
        # physically lands in the validated directory even if the paths
        # in /proc are played with. Note: this creates a NAMED temp file in
        # the real directory, visible to a same-user process for the brief
        # moment between creation and rename (an O_TMPFILE + linkat
        # approach would avoid the name window; mkstemp keeps the code
        # portable across filesystems that do not support O_TMPFILE).
        fd, tmp_full = tempfile.mkstemp(
            dir=f"/proc/self/fd/{held_dir_fd}",
            prefix=f"{write_path.name}.",
            suffix=".tmp"
        )
        tmp_name = os.path.basename(tmp_full)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = None  # fd is now owned by the file object
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if existing_mode is not None:
            os.chmod(tmp_full, existing_mode)

        # TOCTOU re-check immediately before the commit: the held directory
        # fd must still refer to the directory validated at the start, and
        # the destination on disk must still be that same directory.
        held_now = os.fstat(held_dir_fd)
        parent_now = os.stat(validated_parent)
        if (held_now.st_dev, held_now.st_ino) != validated_dir_id or \
           (parent_now.st_dev, parent_now.st_ino) != validated_dir_id:
            raise SafeWriteError(
                target_path,
                "validated parent directory was swapped or replaced mid-save; refusing to commit"
            )

        # Rename fd-relative on BOTH sides: src via the held dir fd, dst via
        # a re-proven fd of the validated parent. No absolute path is
        # re-resolved at commit time, so a rename of the parent directory
        # between validation and commit cannot redirect the write.
        reproved_fd = os.open(str(validated_parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            rep_now = os.fstat(reproved_fd)
            if (rep_now.st_dev, rep_now.st_ino) != validated_dir_id:
                raise SafeWriteError(
                    target_path,
                    "validated parent directory was swapped or replaced mid-save; refusing to commit"
                )
            os.replace(tmp_name, write_path.name, src_dir_fd=held_dir_fd, dst_dir_fd=reproved_fd)
        finally:
            try:
                os.close(reproved_fd)
            except OSError:
                pass
        tmp_name = None  # consumed by os.replace

        # fsync the directory AFTER the rename so the rename itself is durable
        try:
            os.fsync(held_dir_fd)
            durable = True
        except OSError:
            # The file content is committed; only the directory-entry
            # durability could not be confirmed.
            durable = False
        LAST_SAVE_DURABLE = durable
        return True
    except SafeWriteError:
        raise
    except Exception as e:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_name is not None and held_dir_fd is not None:
            try:
                os.unlink(tmp_name, dir_fd=held_dir_fd)
            except OSError:
                pass
        raise SafeWriteError(
            target_path,
            f"write failed ({type(e).__name__}: {e}); previous config left unchanged at the live path"
        ) from e
    finally:
        try:
            os.close(held_dir_fd)
        except OSError:
            pass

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
    """Reads settings previously saved in the marker block of input.lua.
    Distinguishes an absent file ("config_present": false) from an
    unreadable one ("config_unreadable": true) so the UI can show a
    degraded state instead of silently pretending the file is empty."""
    settings = {}
    if not INPUT_LUA_PATH.exists():
        settings["config_present"] = False
        return settings
    try:
        content = INPUT_LUA_PATH.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        settings["config_present"] = True
        settings["config_unreadable"] = True
        return settings
    settings["config_present"] = True
    try:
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
        settings["config_unreadable"] = True
    return settings

def read_saved_button_mappings():
    """Read saved button mappings from ~/.config/hypr/bindings.lua.
    Sets "config_unreadable" when the file exists but cannot be read, so
    the UI can show a degraded state instead of silently showing defaults."""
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
        mappings["config_unreadable"] = True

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
    # Refuse root before anything else: no lock file, no resolution, no
    # hyprctl call, no notification must happen under euid 0.
    if os.geteuid() == 0:
        print(json.dumps({
            "success": False,
            "error": "refusing to run as root; nothing in this plugin needs root"
        }))
        sys.exit(1)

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
            if eval_ok:
                notify_user("Mouse Acceleration", f"Switched to {label}")
            print(json.dumps({
                "success": eval_ok,
                "error": None if eval_ok else "hyprctl rejected the new settings",
                "accel_profile": new_profile,
                "label": label,
                "durable": LAST_SAVE_DURABLE
            }))
            if not eval_ok:
                sys.exit(1)
            return

        if args.command == "toggle-natural-scroll":
            current = get_current_status()
            new_val = not current["natural_scroll"]
            current["natural_scroll"] = new_val
            persist_or_fail(persist_to_input_lua, current)
            eval_ok = apply_hypr_eval(current)
            label = "Natural (Mobile)" if new_val else "Traditional (Classic PC)"
            if eval_ok:
                notify_user("Mouse Scrolling", f"Scroll direction set to {label}")
            print(json.dumps({
                "success": eval_ok,
                "error": None if eval_ok else "hyprctl rejected the new settings",
                "natural_scroll": new_val,
                "label": label,
                "durable": LAST_SAVE_DURABLE
            }))
            if not eval_ok:
                sys.exit(1)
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
            try:
                bindings_changed = persist_or_fail(persist_to_bindings_lua, DEFAULT_BUTTON_MAPPINGS)
            except SystemExit:
                # First file saved, second refused: partial save. The live
                # session is still unchanged; say so rather than claim a
                # full reset.
                print(json.dumps({
                    "success": False,
                    "error": "input.lua was saved but bindings.lua could not be saved; "
                             "live session unchanged, defaults not fully applied",
                    "partial_save": True,
                    "durable": LAST_SAVE_DURABLE
                }))
                sys.exit(1)
            eval_ok = apply_hypr_eval(defaults)
            if bindings_changed or input_changed:
                run_cmd(["hyprctl", "reload"])
            if eval_ok:
                notify_user("Mouse Settings", "Reset to Omarchy defaults")
            print(json.dumps({
                "success": eval_ok,
                "error": None if eval_ok else "hyprctl rejected the default settings",
                "durable": LAST_SAVE_DURABLE,
                "status": get_current_status()
            }))
            if not eval_ok:
                sys.exit(1)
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
                        sys.exit(1)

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
                    sys.exit(1)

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
            ok = eval_ok and not err_out
            print(json.dumps({
                "success": ok,
                "error": err_out if err_out else (None if ok else "hyprctl rejected the new settings"),
                "durable": LAST_SAVE_DURABLE,
                "status": get_current_status()
            }))
            if not ok:
                sys.exit(1)
            return

if __name__ == "__main__":
    main()
