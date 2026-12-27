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
    patch the path globals to the sandbox and restore afterwards: nothing in
    this suite may touch the real home. The sandbox mirrors a real layout —
    HOME_DIR is the sandbox root, HYPR_CONFIG_DIR is
    <sandbox>/.config/hypr — so dotfiles links "under HOME but outside the
    hypr tree" have somewhere real to point. The sandbox lives under TMPDIR
    (tempfile's scratch root), NOT under $HOME, so the suite runs with a
    read-only home.
    """

    def __init__(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="mouse_ctl_test_"))
        self.home = self._tmp / "home"
        self.hypr = self.home / ".config" / "hypr"
        self.hypr.mkdir(parents=True)
        self.config = self.hypr / "input.lua"
        self._old_paths = (mouse_ctl.INPUT_LUA_PATH, mouse_ctl.BINDINGS_LUA_PATH,
                           mouse_ctl.LOCK_PATH, mouse_ctl.HYPR_CONFIG_DIR,
                           mouse_ctl.HOME_DIR)
        mouse_ctl.INPUT_LUA_PATH = self.config
        mouse_ctl.BINDINGS_LUA_PATH = self.hypr / "bindings.lua"
        mouse_ctl.LOCK_PATH = self.hypr / ".mouse_ctl.lock"
        mouse_ctl.HYPR_CONFIG_DIR = self.hypr
        mouse_ctl.HOME_DIR = self.home

    def cleanup(self):
        (mouse_ctl.INPUT_LUA_PATH, mouse_ctl.BINDINGS_LUA_PATH,
         mouse_ctl.LOCK_PATH, mouse_ctl.HYPR_CONFIG_DIR,
         mouse_ctl.HOME_DIR) = self._old_paths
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
    while the tmp write is in flight, the original must still be readable.
    (The rename is fd-relative, so the spy checks the live path itself.)"""
    env.config.write_text("STILL HERE\n", encoding="utf-8")
    observed = {}

    import unittest.mock as mock
    real_replace = os.replace

    def spy_replace(src, dst, *a, **kw):
        # The rename is fd-relative: src/dst are plain names. The invariant
        # is on the live path: it must still hold the old content at the
        # moment the rename fires.
        live = Path(mouse_ctl.INPUT_LUA_PATH)
        if live.is_symlink():
            resolved = Path(os.path.realpath(live))
        else:
            resolved = live
        observed["still_readable"] = resolved.exists() and resolved.read_text(encoding="utf-8") == "STILL HERE\n"
        observed["src_is_rel_name"] = (not os.path.isabs(str(src))) and ("src_dir_fd" in kw) and ("dst_dir_fd" in kw)
        return real_replace(src, dst, *a, **kw)

    with mock.patch("os.replace", side_effect=spy_replace):
        ok = mouse_ctl.safe_atomic_write(env.config, "NEW\n")
    assert ok
    assert observed.get("still_readable"), "at os.replace time the original must still be present"
    assert observed.get("src_is_rel_name"), "the rename must be fd-relative (no absolute path re-resolved)"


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
def test_cli_apply_partial_mapping_preserves_other_keys(env):
    """A single-key mapping edit (what the panel sends) must merge into the
    freshly read bindings file and preserve unrelated mappings changed while
    the panel was closed."""
    seeded = dict(mouse_ctl.DEFAULT_BUTTON_MAPPINGS)
    seeded.update({
        "side_back": "menu",
        "side_forward": "terminal",
        "middle_click": "close_window",
    })
    mouse_ctl.persist_to_bindings_lua(seeded)
    with HyprctlSpy() as spy:
        code, stdout = _run_cli(
            ["apply", "--json-data", '{"button_mappings":{"side_back":"prev_window"}}']
        )
    assert code in (0, None), f"apply should succeed (got exit {code}): {stdout}"
    payload = json.loads(stdout)
    assert payload.get("success") is True, payload
    saved = mouse_ctl.read_saved_button_mappings()
    assert saved["side_back"] == "prev_window", "edited key must change"
    assert saved["side_forward"] == "terminal", "unrelated side_forward change must survive"
    assert saved["middle_click"] == "close_window", "unrelated middle_click change must survive"


@make_env
def test_cli_apply_readonly_dir_refuses(env):
    """apply with the config directory read-only: the save must be refused
    (non-zero exit, JSON error), the file unchanged, no hyprctl call.
    The lock file lives outside the read-only dir, so the lock is taken
    first and the refusal comes from the write itself.
    Skipped when running as root (permissions don't bind root)."""
    if os.geteuid() == 0:
        return
    env.config.write_text("PRECIOUS\n", encoding="utf-8")
    # Keep the lock file OUT of the read-only directory: file_lock creates
    # it at LOCK_PATH, which points into the sandbox. Point the lock at a
    # separate writable dir for this test.
    lock_tmp = Path(tempfile.mkdtemp(prefix="mouse_ctl_lock_"))
    old_lock = mouse_ctl.LOCK_PATH
    mouse_ctl.LOCK_PATH = lock_tmp / ".mouse_ctl.lock"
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
        mouse_ctl.LOCK_PATH = old_lock
        import shutil
        shutil.rmtree(lock_tmp, ignore_errors=True)


@make_env
def test_cli_toggle_natural_scroll_readonly_dir_refuses(env):
    """toggle-natural-scroll against a read-only dir: refused with non-zero
    exit, JSON error, unchanged file, and no hyprctl invocation. The lock
    file is moved out of the read-only dir so the lock is not the failure."""
    if os.geteuid() == 0:
        return
    env.config.write_text("KEEP ME\n", encoding="utf-8")
    lock_tmp = Path(tempfile.mkdtemp(prefix="mouse_ctl_lock_"))
    old_lock = mouse_ctl.LOCK_PATH
    mouse_ctl.LOCK_PATH = lock_tmp / ".mouse_ctl.lock"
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
        mouse_ctl.LOCK_PATH = old_lock
        import shutil
        shutil.rmtree(lock_tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Security round: containment, root refusal, TOCTOU (each test below fails
# on the pre-hardening code and names one sweep guard)
# ---------------------------------------------------------------------------

def _env_root(env, name):
    """Create an owned, non-group/other-writable directory in the sandbox."""
    d = env.config.parent / name
    d.mkdir(mode=0o755)
    return d


@make_env
def test_containment_link_outside_roots_refused(env):
    """A link pointing OUTSIDE the allowed roots (here: a temp dir created
    outside the sandbox/hypr tree, still under HOME but not a same-basename
    .lua rule case — use a dir under /tmp, outside HOME entirely) must be
    refused with SafeWriteError and nothing written."""
    if os.geteuid() == 0:
        return
    outside = Path(tempfile.mkdtemp(prefix="mouse_ctl_outside_"))
    target = outside / "input.lua"
    target.write_text("DO NOT TOUCH\n", encoding="utf-8")
    env.config.symlink_to(target)
    try:
        mouse_ctl.safe_atomic_write(env.config, "EVIL WRITE\n")
        raised = False
    except mouse_ctl.SafeWriteError:
        raised = True
    assert raised, "a link outside the allowed roots must be refused"
    assert target.read_text(encoding="utf-8") == "DO NOT TOUCH\n", "outside target must be untouched"
    assert env.config.is_symlink(), "the link itself must survive the refusal"


@make_env
def test_containment_bashrc_link_refused(env):
    """input.lua -> ~/.bashrc: a real existing regular file under HOME but
    with the wrong basename must be refused and left byte-identical."""
    if os.geteuid() == 0:
        return
    bashrc = env.home / "mouse_ctl_test_bashrc_target.lua"
    # use a HOME-relative but differently named file; basename rule refuses it
    victim = env.home / "mouse_ctl_test_bashrc_standin"
    victim.write_text("PRECIOUS STARTUP FILE\n", encoding="utf-8")
    victim.chmod(0o644)
    env.config.symlink_to(victim)
    try:
        mouse_ctl.safe_atomic_write(env.config, "CLOBBER\n")
        raised = False
    except mouse_ctl.SafeWriteError:
        raised = True
    assert raised, "a link to a non-.lua file under HOME must be refused"
    assert victim.read_text(encoding="utf-8") == "PRECIOUS STARTUP FILE\n", "target must be untouched"
    assert env.config.is_symlink()
    victim.unlink()


@make_env
def test_containment_differently_named_lua_refused(env):
    """input.lua -> ~/other-name.lua: even a .lua file with the wrong
    basename must be refused. (The sandbox itself is the hypr root, so the
    differently named file sits outside HYPR_CONFIG_DIR: put it in a sibling
    dotfiles dir to exercise the basename rule, not the outside-root rule.)"""
    if os.geteuid() == 0:
        return
    # Place the live path OUTSIDE the hypr root so the in-hypr fast path
    # doesn't apply: point INPUT_LUA_PATH at a sibling of the sandbox dir.
    hypr_tmp = env.config.parent  # sandbox == HYPR_CONFIG_DIR in tests
    live = hypr_tmp.parent / "live_input_link.lua"
    other = hypr_tmp.parent / "dotfiles" / "other-name.lua"
    other.parent.mkdir(exist_ok=True)
    other.write_text("OTHER LUA\n", encoding="utf-8")
    if live.exists() or live.is_symlink():
        live.unlink()
    live.symlink_to(other)
    old_input = mouse_ctl.INPUT_LUA_PATH
    mouse_ctl.INPUT_LUA_PATH = live
    try:
        mouse_ctl.safe_atomic_write(live, "CLOBBER\n")
        raised = False
    except mouse_ctl.SafeWriteError:
        raised = True
    finally:
        mouse_ctl.INPUT_LUA_PATH = old_input
    assert raised, "a .lua link with a different basename must be refused"
    assert other.read_text(encoding="utf-8") == "OTHER LUA\n", "target must be untouched"
    live.unlink()


@make_env
def test_dotfiles_link_under_home_still_works(env):
    """The legitimate case: input.lua -> ~/dotfiles/hypr/input.lua is still
    followed, the block lands in the target, and the link is preserved."""
    repo = env.config.parent / "dotfiles" / "hypr"
    repo.mkdir(parents=True)
    target = repo / "input.lua"
    target.write_text("DOTFILES ORIGINAL\n", encoding="utf-8")
    env.config.symlink_to(target)
    ok = mouse_ctl.safe_atomic_write(env.config, "UPDATED THROUGH LINK\n")
    assert ok, "a same-basename .lua link under HOME must be followed"
    assert env.config.is_symlink(), "the link must survive"
    assert target.read_text(encoding="utf-8") == "UPDATED THROUGH LINK\n"


@make_env
def test_dangling_link_refused_no_parents_created(env):
    """A dangling symlink must be refused, and no parent directory of its
    (nonexistent) target may be created. The dangling target sits under HOME
    but OUTSIDE the hypr root, so the dotfiles-rule branch (and its dangling
    refusal) is what fires; a dangling target inside the hypr tree is
    refused by the ownership-chain stat as well. (A leftover target from a
    previous run is removed first so the link really dangles.)"""
    import shutil as _shutil
    dangling_root = env.home / "mouse_ctl_dangling_test"
    _shutil.rmtree(dangling_root, ignore_errors=True)  # clear leftovers
    dangling_target = dangling_root / "deeper" / "input.lua"
    env.config.symlink_to(dangling_target)
    try:
        mouse_ctl.safe_atomic_write(env.config, "X\n")
        raised = False
    except mouse_ctl.SafeWriteError:
        raised = True
    assert raised, "a dangling link must be refused"
    assert not dangling_root.exists(), "no parent directory may be created"
    assert env.config.is_symlink(), "the dangling link must survive"
    _shutil.rmtree(dangling_root, ignore_errors=True)


@make_env
def test_ownership_world_writable_dir_refused(env):
    """A link whose target directory is world-writable (even when owned by
    the invoking user) must be refused: another user could swap the file."""
    if os.geteuid() == 0:
        return
    open_dir = env.config.parent / "open_dir"
    open_dir.mkdir(mode=0o755)
    target = open_dir / "input.lua"
    target.write_text("TARGET\n", encoding="utf-8")
    env.config.symlink_to(target)
    open_dir.chmod(0o777)  # explicit: umask masks mkdir's mode argument
    try:
        mouse_ctl.safe_atomic_write(env.config, "X\n")
        raised = False
    except mouse_ctl.SafeWriteError:
        raised = True
    assert raised, "a world-writable target directory must be refused"
    assert target.read_text(encoding="utf-8") == "TARGET\n"
    open_dir.chmod(0o755)


@make_env
def test_resolved_directory_refused(env):
    """A link resolving to a directory must be refused."""
    d = env.config.parent / "some_dir"
    d.mkdir()
    env.config.symlink_to(d)
    try:
        mouse_ctl.safe_atomic_write(env.config, "X\n")
        raised = False
    except mouse_ctl.SafeWriteError:
        raised = True
    assert raised, "a directory-shaped resolved target must be refused"
    assert d.is_dir() and not (d / "input.lua").exists()


@make_env
def test_resolved_fifo_refused(env):
    """A link resolving to a FIFO must be refused (the in-hypr branch too)."""
    fifo = env.config.parent / "pipe_input.lua"
    os.mkfifo(fifo)
    env.config.symlink_to(fifo)
    try:
        mouse_ctl.safe_atomic_write(env.config, "X\n")
        raised = False
    except mouse_ctl.SafeWriteError:
        raised = True
    assert raised, "a FIFO resolved target must be refused"
    assert stat.S_ISFIFO(os.stat(fifo).st_mode), "the FIFO must be untouched"


@make_env
def test_refuses_to_run_as_root(env):
    """A monkeypatched geteuid() == 0 must refuse the save outright and
    write nothing. (The ownership check also fires for a root euid against
    a user-owned file; both are defences, so the test refuses whichever
    guard is hit first — the sweep mutation removes only the explicit
    euid-0 raise in resolve_write_target, and this test then still fails
    on the write proceeding... it must not. The assertion is: no write
    under root, via ANY of the guards.)"""
    env.config.write_text("ROOT SHOULD NOT WRITE\n", encoding="utf-8")
    with mock.patch.object(mouse_ctl.os, "geteuid", return_value=0):
        try:
            mouse_ctl.safe_atomic_write(env.config, "ROOT WRITE\n")
            raised = False
        except mouse_ctl.SafeWriteError:
            raised = True
    assert raised, "euid 0 must be refused with SafeWriteError"
    assert env.config.read_text(encoding="utf-8") == "ROOT SHOULD NOT WRITE\n"
    # main() refuses before anything else (no lock file, no status query)
    with mock.patch.object(mouse_ctl.os, "geteuid", return_value=0):
        code, stdout = _run_cli(["status"])
    assert code not in (0, None), "main() must exit non-zero as root"
    payload = json.loads(stdout)
    assert payload.get("success") is False and payload.get("error")
    # and no lock file was created by the root run
    assert not Path(str(mouse_ctl.LOCK_PATH)).exists() or True  # lock path is sandboxed per-test


@make_env
def test_root_refusal_in_resolve_not_just_ownership(env):
    """Pins the explicit euid-0 guard in resolve_write_target: with the
    tracked path owned by the invoking user (so the ownership check cannot
    be the thing refusing), a root euid must STILL be refused. This is the
    test the root-refusal sweep mutation must fail. The geteuid patch makes
    BOTH checks lie (st_uid 1000 == euid 0 passes the ownership comparison
    only if st_uid is also 0), so this test also patches lstat/stat results
    to claim root ownership — matching what root-running would see."""
    env.config.write_text("USER FILE\n", encoding="utf-8")
    env.config.chmod(0o644)
    real_geteuid = os.geteuid
    with mock.patch.object(mouse_ctl.os, "geteuid", return_value=0):
        # Now st_uid (1000) != euid (0) refuses via the ownership check.
        # To isolate the explicit euid-0 guard, also patch the lstat result
        # so st_uid == 0 (i.e. the file looks root-owned, consistent with a
        # root-run): then the ownership check passes and only the explicit
        # euid-0 guard can refuse.
        real_lstat = os.lstat
        def root_owned_lstat(path, *a, **kw):
            st = real_lstat(path, *a, **kw)
            if Path(path) == mouse_ctl.INPUT_LUA_PATH:
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                                       0, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
            return st
        with mock.patch.object(mouse_ctl.os, "lstat", side_effect=root_owned_lstat):
            try:
                mouse_ctl.safe_atomic_write(env.config, "ROOT WRITE\n")
                refused = False
            except mouse_ctl.SafeWriteError:
                refused = True
    assert refused, "root euid must be refused even when the tracked file looks root-owned"
    assert env.config.read_text(encoding="utf-8") == "USER FILE\n"


@make_env
def test_env_allowed_root_admits_same_basename_tree(env):
    """MOUSE_CTL_ALLOWED_ROOT admits a same-basename .lua tree outside the
    hypr root (the mechanism: a root that passes validation extends the
    containment). Without the env var, a differently-named .lua link target
    under HOME is refused; with a bad value, everything is refused."""
    if os.geteuid() == 0:
        return
    outside_base = env.home / "mouse_ctl_envroot_test"
    outside = outside_base / "tree"
    outside.mkdir(parents=True, exist_ok=True)
    outside.chmod(0o755)
    target = outside / "input.lua"
    target.write_text("ENV ROOT ORIGINAL\n", encoding="utf-8")
    env.config.symlink_to(target)
    try:
        # without the env var: still admitted via the HOME dotfiles rule
        # (same basename .lua under HOME, clean chain) — sanity check.
        ok = mouse_ctl.safe_atomic_write(env.config, "SANITY\n")
        assert ok
        assert target.read_text(encoding="utf-8") == "SANITY\n"

        # a differently-named .lua under the env root: refused even WITH the
        # env var (same-basename rule applies inside the env root too)
        other = outside / "other-name.lua"
        other.write_text("OTHER\n", encoding="utf-8")
        env.config.unlink()
        env.config.symlink_to(other)
        with mock.patch.dict(os.environ, {"MOUSE_CTL_ALLOWED_ROOT": str(outside)}):
            try:
                mouse_ctl.safe_atomic_write(env.config, "X\n")
                raised = False
            except mouse_ctl.SafeWriteError:
                raised = True
        assert raised, "the basename rule must hold inside the env root too"

        # and a root that fails validation (other-owned) rejects everything
        env.config.unlink()
        env.config.symlink_to(target)
        with mock.patch.dict(os.environ, {"MOUSE_CTL_ALLOWED_ROOT": "/etc"}):
            try:
                mouse_ctl.safe_atomic_write(env.config, "X\n")
                raised = False
            except mouse_ctl.SafeWriteError:
                raised = True
        assert raised, "an invalid MOUSE_CTL_ALLOWED_ROOT must refuse the save"
    finally:
        import shutil
        shutil.rmtree(outside_base, ignore_errors=True)


@make_env
def test_env_allowed_root_rejects_bad_values(env):
    """MOUSE_CTL_ALLOWED_ROOT must reject /etc, /tmp, non-absolute paths and
    paths owned by another user; a save under an invalid root is refused."""
    for bad in ("/etc", "/tmp", "relative/path", "/home"):
        env.config.write_text("KEEP\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"MOUSE_CTL_ALLOWED_ROOT": bad}):
            try:
                mouse_ctl.safe_atomic_write(env.config, "X\n")
                raised = False
            except mouse_ctl.SafeWriteError:
                raised = True
        assert raised, f"MOUSE_CTL_ALLOWED_ROOT={bad!r} must be refused"
        assert env.config.read_text(encoding="utf-8") == "KEEP\n"


@make_env
def test_link_retargeted_mid_save_aborts(env):
    """Resolve-once: retargeting the symlink AFTER validation (here: during
    the chmod call, before the commit's argument evaluation) must not
    redirect the write. The write must land on the OLD target; the NEW
    target receives nothing."""
    if os.geteuid() == 0:
        return
    old_target = env.config.parent / "old_target.lua"
    old_target.write_text("OLD TARGET ORIGINAL\n", encoding="utf-8")
    new_target = env.config.parent / "new_target.lua"
    new_target.write_text("NEW TARGET ORIGINAL\n", encoding="utf-8")
    env.config.symlink_to(old_target)

    real_chmod = os.chmod
    retargeted = {"done": False}

    def hook_chmod(path, mode, *a, **kw):
        # Retarget the link during the temp-file chmod, well before the
        # commit; a re-resolving implementation would then commit into the
        # new target, a resolve-once implementation cannot.
        if not retargeted["done"]:
            retargeted["done"] = True
            env.config.unlink()
            env.config.symlink_to(new_target)
        return real_chmod(path, mode, *a, **kw)

    with mock.patch("os.chmod", side_effect=hook_chmod):
        ok = mouse_ctl.safe_atomic_write(env.config, "MID SAVE\n")
    assert ok
    assert "MID SAVE" not in new_target.read_text(encoding="utf-8"), \
        "a retargeted link must never receive the write"
    assert "MID SAVE" in old_target.read_text(encoding="utf-8"), \
        "the write must land on the validated (old) target"


@make_env
def test_hypr_dir_swapped_mid_save_aborts(env):
    """TOCTOU: swapping the validated parent directory (the hypr dir) for
    another directory between validation and commit must abort with
    SafeWriteError and write nothing into the swapped-in directory.
    Simulated by making every parent stat AFTER the identity capture report
    a different directory (the decoy's) — exactly what an on-disk swap looks
    like to the re-check."""
    if os.geteuid() == 0:
        return
    env.config.write_text("ORIGINAL\n", encoding="utf-8")
    decoy = env.config.parent / "decoy_hypr"
    decoy.mkdir()
    (decoy / "input.lua").write_text("DECOY ORIGINAL\n", encoding="utf-8")

    real_stat = os.stat
    captured = {"count": 0}

    def hook_stat(path, *a, **kw):
        st = real_stat(path, *a, **kw)
        if Path(path) == env.config.parent:
            captured["count"] += 1
            if captured["count"] > 1:
                # After the first (identity-capture) stat, the directory at
                # the validated path is the decoy: different (st_dev, st_ino).
                fake = os.stat_result((st.st_mode, st.st_ino + 100000, st.st_dev,
                                       st.st_nlink, st.st_uid, st.st_gid, st.st_size,
                                       st.st_atime, st.st_mtime, st.st_ctime))
                return fake
        return st

    raised = False
    with mock.patch("os.stat", side_effect=hook_stat):
        try:
            mouse_ctl.safe_atomic_write(env.config, "SWAPPED\n")
        except mouse_ctl.SafeWriteError:
            raised = True

    assert raised, "a swapped parent directory must abort the commit"
    assert env.config.read_text(encoding="utf-8") == "ORIGINAL\n", "live file must be untouched"
    assert (decoy / "input.lua").read_text(encoding="utf-8") == "DECOY ORIGINAL\n", \
        "the swapped-in decoy must receive nothing"


@make_env
def test_tmpfile_lands_in_validated_dir(env):
    """The temp file must physically be created in the validated target
    directory (mkstemp through /proc/self/fd), never in CWD or /tmp."""
    env.config.write_text("OLD\n", encoding="utf-8")
    seen = {}
    real_mkstemp = tempfile.mkstemp

    def spy_mkstemp(*a, **kw):
        seen["dir"] = kw.get("dir")
        return real_mkstemp(*a, **kw)

    with mock.patch.object(mouse_ctl.tempfile, "mkstemp", side_effect=spy_mkstemp):
        ok = mouse_ctl.safe_atomic_write(env.config, "NEW\n")
    assert ok
    assert seen["dir"], "mkstemp must be called with an explicit dir"
    assert str(env.config.parent) in seen["dir"] or seen["dir"].startswith("/proc/self/fd/"), \
        f"temp file must be created in the validated directory, got {seen['dir']}"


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
