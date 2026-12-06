#!/usr/bin/env python3
"""
Regression tests for mouse_ctl.py save paths (HANCORE Verify issue #16531).

Run: python -m pytest tests/ -v   (or: python tests/test_atomic_write.py)

They pin down the safe-save contract:

1. A tracked symlink (~/.config/hypr/input.lua -> dotfiles repo) survives a
   save and still points at the same target (never replaced by a copy).
2. A simulated write failure leaves the original content, mode and the live
   path itself intact.
3. An unreadable existing file aborts the save with SafeWriteError; the file
   is never truncated.
4. Empty fallback content is never written over a real config.
5. A successful save is atomic: content lands on the symlink's resolved
   target, mode is preserved, and no .tmp files are left behind.
"""

import io
import json
import os
import stat
import sys
import tempfile
import unittest.mock as mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mouse_ctl  # noqa: E402

try:
    import pytest
    _HAS_PYTEST = True
except ImportError:
    _HAS_PYTEST = False


class Env:
    """Isolated sandbox with a fake Hyprland config dir.

    mouse_ctl.py resolves INPUT_LUA_PATH from $HOME at import time, so tests
    patch it (and the bindings path) to the sandbox and restore afterwards:
    nothing in this suite may touch the real ~/.config. The containment
    rules are keyed on realpath(HYPR_CONFIG_DIR) and $HOME, so HYPR_CONFIG_DIR
    is also pointed at the sandbox. Temp dirs live under $HOME so the
    same-basename .lua dotfiles rule admits them.
    """

    def __init__(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="mouse_ctl_test_", dir=Path.home()))
        self.config = self._tmp / "input.lua"
        self._old_paths = (mouse_ctl.INPUT_LUA_PATH, mouse_ctl.BINDINGS_LUA_PATH,
                           mouse_ctl.LOCK_PATH, mouse_ctl.HYPR_CONFIG_DIR)
        mouse_ctl.INPUT_LUA_PATH = self.config
        mouse_ctl.BINDINGS_LUA_PATH = self._tmp / "bindings.lua"
        mouse_ctl.LOCK_PATH = self._tmp / ".mouse_ctl.lock"
        mouse_ctl.HYPR_CONFIG_DIR = self._tmp

    def cleanup(self):
        (mouse_ctl.INPUT_LUA_PATH, mouse_ctl.BINDINGS_LUA_PATH,
         mouse_ctl.LOCK_PATH, mouse_ctl.HYPR_CONFIG_DIR) = self._old_paths
        import shutil
        shutil.rmtree(self._tmp, ignore_errors=True)


def make_env(fn):
    """Decorator: create an Env, pass it, clean up after."""
    def wrapper(*args, **kwargs):
        env = Env()
        try:
            return fn(env, *args, **kwargs)
        finally:
            env.cleanup()
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


class HyprctlSpy:
    """Records every hyprctl/upower subprocess invocation made through
    run_cmd. `commands` exposes just the invoked binaries; `hyprctl_calls`
    filters to hyprctl itself."""

    def __init__(self):
        self.calls = []
        self._patcher = None

    def __enter__(self):
        def spy(cmd):
            self.calls.append(list(cmd))
            return 0, "", ""
        self._patcher = mock.patch.object(mouse_ctl, "run_cmd", side_effect=spy)
        self._patcher.start()
        return self

    def __exit__(self, *exc):
        self._patcher.stop()
        return False

    @property
    def commands(self):
        return [c[0] for c in self.calls]

    @property
    def hyprctl_calls(self):
        return [c for c in self.calls if c and c[0] == "hyprctl"]

    @property
    def hyprctl_state_changes(self):
        """hyprctl calls that change the live session (eval, reload) or that
        only run after a completed save (configerrors). getoption/devices
        polls are read-only and happen before the save."""
        return [c for c in self.hyprctl_calls if c[1] in ("eval", "reload", "configerrors")]


# ---------------------------------------------------------------------------
# Guard 1: symlink preservation
# ---------------------------------------------------------------------------

@make_env
def test_symlink_survives_save(env):
    """input.lua is a symlink into a dotfiles repo; a save must follow the
    link, write the new block into the target, and leave the link a link."""
    repo = env.config.parent / "dotfiles"
    repo.mkdir()
    target = repo / "input.lua"
    original = "# my dotfiles input\n" + mouse_ctl.START_MARKER + "\nold = true\n" + mouse_ctl.END_MARKER
    target.write_text(original, encoding="utf-8")
    env.config.symlink_to(target)

    ok = mouse_ctl.safe_atomic_write(env.config, "NEW CONTENT\n")
    assert ok, "save should succeed"
    assert env.config.is_symlink(), "live path must still be a symlink"
    assert os.readlink(env.config) == str(target), "link must still point at the dotfiles target"
    assert "NEW CONTENT" in target.read_text(encoding="utf-8"), "content must land in the target"
    assert "NEW CONTENT" not in original


@make_env
def test_symlink_persist_to_input_lua(env):
    """Full persist path with a symlinked input.lua: block replaced inside
    the resolved target, link preserved."""
    repo = env.config.parent / "dotfiles"
    repo.mkdir()
    target = repo / "input.lua"
    old_block = mouse_ctl.START_MARKER + "\nsensitivity = 0.50,\n" + mouse_ctl.END_MARKER
    target.write_text("-- header\n" + old_block + "\n-- tail\n", encoding="utf-8")
    env.config.symlink_to(target)

    changed = mouse_ctl.persist_to_input_lua({"sensitivity": 0.3})
    assert changed, "persist should report a change"
    assert env.config.is_symlink(), "input.lua must remain a symlink"
    data = target.read_text(encoding="utf-8")
    assert "-- header" in data and "-- tail" in data, "surrounding config must survive"
    assert "sensitivity = 0.30," in data, "new setting must be inside the target"


# ---------------------------------------------------------------------------
# Guard 2: read-safety abort (no empty fallback, no truncation)
# ---------------------------------------------------------------------------

@make_env
def test_non_regular_file_aborts(env):
    """If the live path is a FIFO (not a regular file), saving must abort
    instead of hanging or overwriting, and the FIFO must survive."""
    os.mkfifo(env.config)
    try:
        mouse_ctl.safe_atomic_write(env.config, "NOPE\n")
        raised = False
    except mouse_ctl.SafeWriteError:
        raised = True
    assert raised, "save must abort with SafeWriteError on a non-regular file"
    assert stat.S_ISFIFO(os.stat(env.config).st_mode), "the FIFO must be untouched"


@make_env
def test_invalid_utf8_aborts(env):
    """Invalid UTF-8 in the existing config must abort the save; the bytes
    must be preserved, never replaced with empty or partial content."""
    env.config.write_bytes(b"-- \xff\xfe not utf8 --\n")
    try:
        mouse_ctl.safe_atomic_write(env.config, "REPLACEMENT\n")
        raised = False
    except mouse_ctl.SafeWriteError:
        raised = True
    assert raised, "save must abort with SafeWriteError on non-UTF-8 content"
    assert env.config.read_bytes() == b"-- \xff\xfe not utf8 --\n", "original bytes must be intact"


@make_env
def test_read_failure_falls_through_persist(env):
    """persist_to_input_lua must propagate SafeWriteError (not swallow it into
    an empty-content write)."""
    env.config.write_bytes(b"\xff\xfe\xfd")
    try:
        mouse_ctl.persist_to_input_lua({"sensitivity": 0.1})
        raised = False
    except mouse_ctl.SafeWriteError:
        raised = True
    assert raised, "persist must propagate the read-safety error"
    assert env.config.read_bytes() == b"\xff\xfe\xfd", "file must be untouched"


# ---------------------------------------------------------------------------
# Guard 3: atomic replace (no unlink-before-ready, failure keeps original)
# ---------------------------------------------------------------------------

@make_env
def test_write_failure_keeps_original(env):
    """Simulated write failure (monkeypatched os.replace) must leave the
    original content, mode, and path in place, clean up the tmp file, and
    now raise SafeWriteError so no caller can report success."""
    env.config.write_text("ORIGINAL\n", encoding="utf-8")
    env.config.chmod(0o600)

    import unittest.mock as mock
    with mock.patch("os.replace", side_effect=OSError(28, "No space left on device")):
        try:
            mouse_ctl.safe_atomic_write(env.config, "DOOMED WRITE\n")
            raised = False
        except mouse_ctl.SafeWriteError:
            raised = True
    assert raised, "write failure must raise SafeWriteError (never a silent False)"
    assert env.config.read_text(encoding="utf-8") == "ORIGINAL\n", "original content must survive"
    assert stat.S_IMODE(env.config.stat().st_mode) == 0o600, "original mode must survive"
    leftovers = [p for p in env.config.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == [], "tmp file must be cleaned up"


@make_env
def test_failed_never_writes_empty(env):
    """Even when the caller passes empty content, a failed write must leave
    the previous (non-empty) config at the live path and raise."""
    env.config.write_text("REAL CONFIG\n", encoding="utf-8")
    import unittest.mock as mock
    with mock.patch("os.replace", side_effect=OSError(28, "No space left on device")):
        try:
            mouse_ctl.safe_atomic_write(env.config, "")
            raised = False
        except mouse_ctl.SafeWriteError:
            raised = True
    assert raised, "write failure must raise SafeWriteError"
    assert env.config.read_text(encoding="utf-8") == "REAL CONFIG\n", "empty content must never replace a real config"


@make_env
def test_no_unlink_before_replace(env):
    """The live path must never be unlinked before the replacement exists:
    while the tmp write is in flight, the original must still be readable."""
    env.config.write_text("STILL HERE\n", encoding="utf-8")
    observed = {}

    import unittest.mock as mock
    real_replace = os.replace

    def spy_replace(src, dst, *a, **kw):
        observed["still_readable"] = Path(dst).exists() and Path(dst).read_text(encoding="utf-8") == "STILL HERE\n"
        observed["src_exists"] = Path(src).exists()
        return real_replace(src, dst, *a, **kw)

    with mock.patch("os.replace", side_effect=spy_replace):
        ok = mouse_ctl.safe_atomic_write(env.config, "NEW\n")
    assert ok
    assert observed.get("still_readable"), "at os.replace time the original must still be present"
    assert observed.get("src_exists"), "replacement temp file must exist at rename time"


# ---------------------------------------------------------------------------
# Guard 4: metadata preservation
# ---------------------------------------------------------------------------

@make_env
def test_mode_preserved_on_save(env):
    """A tighter mode (0600) must survive a successful save; never widened."""
    env.config.write_text("SECRETISH\n", encoding="utf-8")
    env.config.chmod(0o600)
    ok = mouse_ctl.safe_atomic_write(env.config, "UPDATED\n")
    assert ok
    assert env.config.read_text(encoding="utf-8") == "UPDATED\n"
    assert stat.S_IMODE(env.config.stat().st_mode) == 0o600, "mode 0600 must be preserved"


@make_env
def test_symlink_mode_preserved(env):
    """Mode of the symlink's resolved target must survive a through-the-link save."""
    repo = env.config.parent / "dotfiles"
    repo.mkdir()
    target = repo / "input.lua"
    target.write_text("OLD\n", encoding="utf-8")
    target.chmod(0o640)
    env.config.symlink_to(target)
    ok = mouse_ctl.safe_atomic_write(env.config, "NEW\n")
    assert ok
    assert stat.S_IMODE(target.stat().st_mode) == 0o640, "target mode must be preserved through the link"


# ---------------------------------------------------------------------------
# Old-code regression: empty fallback content
# ---------------------------------------------------------------------------

@make_env
def test_no_empty_fallback_written(env):
    """On the old code, an unreadable file produced original_content='' which
    was then written back (clobbering the config). Simulate the read failure
    via a FIFO at the live path and confirm nothing is written anywhere."""
    os.mkfifo(env.config)
    try:
        mouse_ctl.safe_atomic_write(env.config, "X\n")
        raised = False
    except mouse_ctl.SafeWriteError:
        raised = True
    assert raised
    siblings = [p.name for p in env.config.parent.iterdir() if p.name != "input.lua"]
    assert all(not n.endswith(".tmp") for n in siblings), "no temp files may be left"


# ---------------------------------------------------------------------------
# CLI-level: abort produces non-zero exit and JSON error
# ---------------------------------------------------------------------------

@make_env
def test_persist_or_fail_exits_nonzero(env):
    """persist_or_fail must print a JSON error and exit(1) on SafeWriteError."""
    env.config.write_bytes(b"\xff\xfe")
    try:
        mouse_ctl.persist_or_fail(mouse_ctl.persist_to_input_lua, {"sensitivity": 0.1})
        raised = False
    except SystemExit as e:
        raised = True
        assert e.code != 0, "must exit non-zero"
    assert raised, "persist_or_fail must exit on SafeWriteError"


# ---------------------------------------------------------------------------
# Item 2: directory fsync must run AFTER the rename (durable rename)
# ---------------------------------------------------------------------------

@make_env
def test_dirsync_after_replace(env):
    """Pin the durability order: os.replace happens strictly before the
    directory-level os.fsync, so the rename itself is the thing made
    durable. Spies record the call order of both."""
    env.config.write_text("OLD\n", encoding="utf-8")
    order = []
    real_replace, real_fsync = os.replace, os.fsync

    def spy_replace(src, dst, *a, **kw):
        order.append("replace")
        return real_replace(src, dst, *a, **kw)

    def spy_fsync(fd):
        # Track every fsync call. The file object's own fsync uses fileno()
        # too, so distinguish by what the fd points at: only the directory
        # fsync targets a directory.
        order.append("dirfsync" if stat.S_ISDIR(os.fstat(fd).st_mode) else "filefsync")
        return real_fsync(fd)

    with mock.patch("os.replace", side_effect=spy_replace), \
         mock.patch("os.fsync", side_effect=spy_fsync):
        ok = mouse_ctl.safe_atomic_write(env.config, "NEW\n")
    assert ok
    assert order.count("replace") == 1, "exactly one rename"
    assert order.count("dirfsync") >= 1, "directory fsync must happen"
    assert order.index("replace") < order.index("dirfsync"), \
        f"rename must precede the directory fsync (order was {order})"


# ---------------------------------------------------------------------------
# Item 1 + 4d: CLI-level refusals — failed write must never report success,
# must exit non-zero, must leave the file unchanged, and must not invoke
# hyprctl (no eval, no reload) after a failed save.
# ---------------------------------------------------------------------------

def _make_write_fail():
    """Patcher that makes every write to the temp file fail with ENOSPC."""
    return mock.patch("os.replace", side_effect=OSError(28, "No space left on device"))


def _run_cli(argv):
    """Run mouse_ctl.main() with argv; return (exit_code_or_None, stdout)."""
    out = io.StringIO()
    code = None
    with mock.patch.object(sys, "argv", ["mouse_ctl"] + argv), \
         mock.patch.object(sys, "stdout", out):
        try:
            mouse_ctl.main()
        except SystemExit as e:
            code = e.code
    return code, out.getvalue()


@make_env
def test_cli_apply_write_failure_refuses(env):
    """apply: failed save must exit non-zero, print a JSON error (no success
    payload), leave the original file unchanged, and never call hyprctl."""
    env.config.write_text("ORIGINAL\n", encoding="utf-8")
    with HyprctlSpy() as spy, _make_write_fail():
        code, stdout = _run_cli(["apply", "--json-data", '{"sensitivity": 0.5}'])
    assert code not in (0, None), f"must exit non-zero (got {code})"
    payload = json.loads(stdout)
    assert payload.get("success") is False, "no success payload may be printed"
    assert payload.get("error"), "error reason must be present in the JSON"
    assert env.config.read_text(encoding="utf-8") == "ORIGINAL\n", "original file must be unchanged"
    assert spy.hyprctl_state_changes == [], f"no hyprctl eval/reload after a refused save (got {spy.hyprctl_state_changes})"


@make_env
def test_cli_toggle_accel_write_failure_refuses(env):
    """toggle-accel: failed save must exit non-zero with a JSON error, leave
    the file unchanged, and skip the hyprctl eval entirely."""
    env.config.write_text("ORIGINAL\n", encoding="utf-8")
    with HyprctlSpy() as spy, _make_write_fail():
        code, stdout = _run_cli(["toggle-accel"])
    assert code not in (0, None), f"must exit non-zero (got {code})"
    payload = json.loads(stdout)
    assert payload.get("success") is False
    assert payload.get("error")
    assert env.config.read_text(encoding="utf-8") == "ORIGINAL\n"
    assert spy.hyprctl_state_changes == [], f"no hyprctl eval/reload after a refused save (got {spy.hyprctl_state_changes})"


@make_env
def test_cli_toggle_accel_success_still_works(env):
    """Sanity: with the write succeeding, toggle-accel still runs hyprctl and
    reports success, so the persist-first reorder did not break the path."""
    env.config.write_text("ORIGINAL\n", encoding="utf-8")
    with HyprctlSpy() as spy:
        code, stdout = _run_cli(["toggle-accel"])
    assert code in (0, None), f"should not exit non-zero (got {code})"
    payload = json.loads(stdout)
    assert payload.get("success") is True
    assert spy.commands, "hyprctl eval should run on a successful save"
    assert "accel_profile" in env.config.read_text(encoding="utf-8")


@make_env
def test_cli_reset_defaults_write_failure_refuses(env):
    """reset-defaults: failed save must exit non-zero with a JSON error,
    leave both files unchanged, and run no hyprctl eval/reload."""
    env.config.write_text("ORIGINAL INPUT\n", encoding="utf-8")
    bindings = mouse_ctl.BINDINGS_LUA_PATH
    bindings.write_text("ORIGINAL BINDINGS\n", encoding="utf-8")
    with HyprctlSpy() as spy, _make_write_fail():
        code, stdout = _run_cli(["reset-defaults"])
    assert code not in (0, None), f"must exit non-zero (got {code})"
    payload = json.loads(stdout)
    assert payload.get("success") is False
    assert payload.get("error")
    assert env.config.read_text(encoding="utf-8") == "ORIGINAL INPUT\n"
    assert bindings.read_text(encoding="utf-8") == "ORIGINAL BINDINGS\n"
    assert spy.hyprctl_state_changes == [], f"no hyprctl reload/eval after a refused save (got {spy.hyprctl_state_changes})"


@make_env
def test_cli_apply_readonly_dir_refuses(env):
    """apply with the config directory read-only: the save must be refused
    (non-zero exit, JSON error), the file unchanged, no hyprctl call.
    Skipped when running as root (permissions don't bind root)."""
    if os.geteuid() == 0:
        return
    env.config.write_text("PRECIOUS\n", encoding="utf-8")
    env.config.parent.chmod(0o555)
    try:
        with HyprctlSpy() as spy:
            code, stdout = _run_cli(["apply", "--json-data", '{"sensitivity": 0.5}'])
        assert code not in (0, None), f"must exit non-zero (got {code})"
        payload = json.loads(stdout)
        assert payload.get("success") is False
        assert payload.get("error")
        assert env.config.read_text(encoding="utf-8") == "PRECIOUS\n"
        assert spy.hyprctl_state_changes == []
    finally:
        env.config.parent.chmod(0o755)


@make_env
def test_cli_toggle_natural_scroll_readonly_dir_refuses(env):
    """toggle-natural-scroll against a read-only dir: refused with non-zero
    exit, JSON error, unchanged file, and no hyprctl invocation."""
    if os.geteuid() == 0:
        return
    env.config.write_text("KEEP ME\n", encoding="utf-8")
    env.config.parent.chmod(0o555)
    try:
        with HyprctlSpy() as spy:
            code, stdout = _run_cli(["toggle-natural-scroll"])
        assert code not in (0, None)
        payload = json.loads(stdout)
        assert payload.get("success") is False
        assert payload.get("error")
        assert env.config.read_text(encoding="utf-8") == "KEEP ME\n"
        assert spy.hyprctl_state_changes == []
    finally:
        env.config.parent.chmod(0o755)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"ERROR {fn.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
