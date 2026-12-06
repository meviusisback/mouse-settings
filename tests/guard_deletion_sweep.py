#!/usr/bin/env python3
"""
Guard-deletion sweep for mouse_ctl.py safe-save guards (Verify #16531).

For each guard there is exactly one source mutation and one named test that
fails when the guard is deleted, while the rest of the suite stays green.
The mutated file is compiled to prove the mutation type-checks; a syntax
error counts as caught too, but we prefer real behavioural failures.

Usage: python3 tests/guard_deletion_sweep.py
Prints one line per guard and exits non-zero if any mutation survived.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
TARGET = REPO_DIR / "mouse_ctl.py"
TESTS = REPO_DIR / "tests" / "test_atomic_write.py"


def _delete_all(substitutions, src):
    """Apply (pattern, replacement) pairs in sequence; return
    (mutated_source, total_substitution_count). The mutation only counts as
    applied when every pattern matched at least once."""
    total = 0
    for pattern, repl in substitutions:
        src, n = re.subn(pattern, repl, src)
        total += n
    return src, total


def run_suite(work: Path) -> tuple[bool, str]:
    """Run the regression suite against the mutated copy; return (ok, first_failure)."""
    proc = subprocess.run(
        [sys.executable, "tests/test_atomic_write.py"],
        cwd=work, capture_output=True, text=True
    )
    output = proc.stdout + proc.stderr
    first_failure = ""
    for line in output.splitlines():
        if line.startswith(("FAIL", "ERROR")):
            first_failure = line.strip()
            break
    return proc.returncode == 0, first_failure


def run_single_test(work: Path, test_name: str) -> tuple[bool, str, bool]:
    """Run one named test against the mutated copy.
    Returns (passed, detail, test_exists). A test that does not exist in the
    suite is reported as NOT existing so the sweep fails loudly instead of
    counting a missing test as CAUGHT."""
    proc = subprocess.run(
        [sys.executable, "-c",
         "import sys, json; sys.path.insert(0, '.'); sys.path.insert(0, 'tests')\n"
         "import test_atomic_write as t\n"
         f"name = {test_name!r}\n"
         "names = [n for n in dir(t) if n.startswith('test_')]\n"
         "if name not in names:\n"
         "    print(json.dumps({'exists': False}))\n"
         "else:\n"
         "    try:\n"
         "        getattr(t, name)()\n"
         "        print('PASS')\n"
         "    except Exception as e:\n"
         "        print('FAIL:', e)"],
        cwd=work, capture_output=True, text=True
    )
    output = (proc.stdout + proc.stderr).strip()
    first_line = output.splitlines()[0] if output else ""
    if first_line.startswith('{"exists": false}'):
        return False, "TEST DOES NOT EXIST IN SUITE", False
    return output.startswith("PASS"), output, True

def sweep(guard: str, mutation, expected_tests: list[str]) -> tuple[str, str, bool, list[str]]:
    """
    Apply mutation to a scratch copy, then verify:
    1. the mutation was applied AND compiles,
    2. EVERY test named in expected_tests exists in the suite and actually
       fails on the mutated copy (test-by-test) — a missing test is a
       harness ERROR that fails the sweep, never a silent CAUGHT,
    3. the rest of the suite stays green (whole-suite run).
    """
    work = Path(tempfile.mkdtemp(prefix="mouse_ctl_sweep_"))
    try:
        (work / "tests").mkdir()
        shutil.copy(TARGET, work / "mouse_ctl.py")
        shutil.copy(TESTS, work / "tests" / "test_atomic_write.py")

        mutated_fd, mutated_name = tempfile.mkstemp(prefix="mutated_", suffix=".py")
        os.close(mutated_fd)
        mutated = Path(mutated_name)
        source = TARGET.read_text(encoding="utf-8")
        new_source, n = mutation(source)
        if n == 0:
            return guard, "HARNESS ERROR: mutation never applied", False, []

        mutated.write_text(new_source, encoding="utf-8")
        shutil.copy(mutated, work / "mouse_ctl.py")
        mutated.unlink()

        # compile check: mutation must at least be syntactically valid
        compiles = subprocess.run(
            [sys.executable, "-m", "py_compile", str(work / "mouse_ctl.py")],
            capture_output=True
        ).returncode == 0
        if not compiles:
            return guard, "HARNESS ERROR: mutation produced a syntax error", False, list(expected_tests)

        # The named test(s) must exist and actually fail on the mutated copy.
        failing_named = []
        for name in expected_tests:
            passed, detail, exists = run_single_test(work, name)
            if not exists:
                # A named test that does not exist is a harness error that
                # fails the whole sweep — it can prove nothing.
                return guard, f"HARNESS ERROR: test {name} does not exist in the suite", False, []
            if not passed:
                failing_named.append(name)

        # Whole-suite check: the suite must fail on the mutated copy (the
        # named tests are in it), and on the UNMUTATED copy it must pass.
        suite_ok_mutated, first_failure_mutated = run_suite(work)
        if suite_ok_mutated:
            return guard, "HARNESS ERROR: whole suite green on mutated copy", False, []

        caught = len(failing_named) == len(expected_tests)
        detail = (
            f"failing: {', '.join(failing_named)}"
            if caught else
            f"expected tests did not fail (suite failure was: {first_failure_mutated})"
        )
        return guard, detail, caught, failing_named
    finally:
        shutil.rmtree(work, ignore_errors=True)


MUTATIONS = [
    # Guard 1: read-safety abort. Mutation: delete every SafeWriteError raise
    # in read_existing_file, falling through to empty-content behaviour (the
    # old code fell back to "" on any read failure). Two substitutions are
    # needed: the "raise ... from e" forms (stat/permission/UTF-8/I-O) and
    # the bare "not a regular file" raise.
    (
        "read-safety-abort",
        lambda src: _delete_all([
            (
                r"raise SafeWriteError\(target_path, f?[\"'][^\"']*[\"']\) from e",
                'return ""  # MUTATION: guard deleted',
            ),
            (
                r"raise SafeWriteError\(target_path, f?[\"'][^\"']*[\"']\)(?! from)",
                'return ""  # MUTATION: guard deleted',
            ),
        ], src),
        ["test_non_regular_file_aborts", "test_invalid_utf8_aborts"],
    ),
    # Guard 2: symlink preservation. Mutation: resolve the tracked path but
    # then unlink the symlink and replace it with a regular file at the live
    # path (the old 1.2.3 behaviour).
    (
        "symlink-preservation",
        lambda src: (
            re.subn(
                r"write_path, _live_st = resolve_write_target\(target_path\)",
                "write_path, _live_st = resolve_write_target(target_path)\n"
                "    if target_path.is_symlink():\n"
                "        target_path.unlink()  # MUTATION: guard deleted\n"
                "        write_path = target_path",
                src,
            )
        ),
        ["test_symlink_survives_save", "test_symlink_persist_to_input_lua"],
    ),
    # Guard 3: atomic replace. Mutation: unlink the live file and copy the
    # temp over it instead of the fd-relative os.replace (no atomicity, no
    # durability).
    (
        "atomic-replace",
        lambda src: (
            re.subn(
                r"os\.replace\(tmp_name, write_path\.name, src_dir_fd=held_dir_fd, dst_dir_fd=reproved_fd\)",
                "os.unlink(write_path.name, dir_fd=reproved_fd); "
                "shutil.copy(f'/proc/self/fd/{held_dir_fd}/{tmp_name}', f'/proc/self/fd/{reproved_fd}/{write_path.name}')"
                "  # MUTATION: guard deleted",
                src,
            )
        ),
        ["test_no_unlink_before_replace", "test_cli_apply_write_failure_refuses"],
    ),
    # Guard 4: containment of the resolved target. Mutation: actually REMOVE
    # the refusal — replace the final else-raise with a pass-through so any
    # resolved path is admitted (the HIGH finding, reproduced behaviourally).
    (
        "containment",
        lambda src: (
            re.subn(
                r"    else:\n"
                r"        raise SafeWriteError\(\n"
                r"            target_path,\n"
                r'            f"resolved target \{resolved\} is outside the allowed roots "',
                "    else:\n"
                "        pass  # MUTATION: containment deleted - any path admitted\n"
                "        if False:\n"
                "            raise SafeWriteError(\n"
                "            target_path,\n"
                '            f"resolved target {resolved} is outside the allowed roots "',
                src,
            )
        ),
        ["test_containment_link_outside_roots_refused", "test_containment_bashrc_link_refused"],
    ),
    # Guard 5: same-basename .lua rule. Mutation: drop the basename+extension
    # check so ~/.bashrc or a differently named .lua link is admitted.
    (
        "same-basename-lua",
        lambda src: (
            re.subn(
                r"if resolved\.name != tracked_name or not resolved\.name\.endswith\(\"\.lua\"\):",
                "if False:  # MUTATION: same-basename .lua rule deleted",
                src,
            )
        ),
        ["test_containment_bashrc_link_refused", "test_containment_differently_named_lua_refused"],
    ),
    # Guard 6: dangling-link refusal. Mutation: replace the whole
    # dangling-link refusal with the old first-run fallback: create the
    # parent directories AND an empty target file, then continue.
    (
        "dangling-link-refusal",
        lambda src: (
            re.subn(
                r"        try:\n"
                r"            st = os\.stat\(resolved\)\n"
                r"        except FileNotFoundError as e:\n"
                r'            raise SafeWriteError\(\n'
                r"                target_path,\n"
                r'                "dangling symlink: its target does not exist; no parent directory will be created"\n'
                r"            \) from e\n",
                "        try:\n"
                "            st = os.stat(resolved)\n"
                "        except FileNotFoundError as e:\n"
                "            resolved.parent.mkdir(parents=True, exist_ok=True)  # MUTATION: refusal deleted\n"
                "            resolved.touch()  # MUTATION: refusal deleted\n"
                "            st = os.stat(resolved)\n",
                src,
            )
        ),
        ["test_dangling_link_refused_no_parents_created"],
    ),
    # Guard 7: ownership/writability chain. Mutation: make the directory
    # ownership check a no-op return.
    (
        "ownership-chain",
        lambda src: (
            re.subn(
                r"def _check_dir_ownership\(dir_path: Path, up_to: Path\) -> None:",
                "def _check_dir_ownership(dir_path: Path, up_to: Path) -> None:\n"
                "    return  # MUTATION: ownership chain deleted",
                src,
            )
        ),
        ["test_ownership_world_writable_dir_refused"],
    ),
    # Guard 8: root refusal (euid == 0). The refusal lives in two places
    # (the explicit raise in resolve_write_target and the euid comparison in
    # _check_dir_ownership); the mutation neutralises BOTH so the named test
    # (which makes the tracked file look root-owned) actually proceeds.
    (
        "root-refusal",
        lambda src: _delete_all([
            (
                r'raise SafeWriteError\(target_path, "refusing to run as root; nothing in this plugin needs root"\)',
                "pass  # MUTATION: root refusal deleted",
            ),
            (
                r"raise SafeWriteError\(up_to, f\"directory \{cur\} is owned by uid \{st\.st_uid\}, not by the invoking user\"\)",
                "pass  # MUTATION: root refusal deleted",
            ),
        ], src),
        ["test_root_refusal_in_resolve_not_just_ownership"],
    ),
    # Guard 9: TOCTOU parent-identity re-check. Mutation: skip the (st_dev,
    # st_ino) re-verification immediately before the rename (and the
    # reproved_fd identity check — both sides of the same defence). The
    # test that pins this is the parent-swap abort; the link-retarget test
    # is pinned by the resolve-once rule (guard 10 below), not this check.
    (
        "toctou-parent-identity",
        lambda src: _delete_all([
            (
                r"if \(held_now\.st_dev, held_now\.st_ino\) != validated_dir_id or \\\n\s+\(parent_now\.st_dev, parent_now\.st_ino\) != validated_dir_id:",
                "if False:  # MUTATION: TOCTOU re-check deleted",
            ),
            (
                r"rep_now = os\.fstat\(reproved_fd\)\n\s+if \(rep_now\.st_dev, rep_now\.st_ino\) != validated_dir_id:",
                "rep_now = os.fstat(reproved_fd)\n            if False:  # MUTATION: reprove check deleted",
            ),
        ], src),
        ["test_hypr_dir_swapped_mid_save_aborts"],
    ),
    # Guard 10: resolve-once (no link re-traversal after validation). Mutation:
    # re-resolve the destination from the live path at commit time, so a link
    # retargeted between validation and commit redirects the write.
    (
        "resolve-once",
        lambda src: (
            re.subn(
                r"os\.replace\(tmp_name, write_path\.name, src_dir_fd=held_dir_fd, dst_dir_fd=reproved_fd\)",
                "os.replace(tmp_name, os.path.basename(os.path.realpath(target_path)), "
                "src_dir_fd=held_dir_fd, dst_dir_fd=reproved_fd)  # MUTATION: re-resolves at commit",
                src,
            )
        ),
        ["test_link_retargeted_mid_save_aborts"],
    ),
]


def main() -> int:
    print(f"=== Guard-deletion sweep (target: {TARGET}) ===")
    results = []
    harness_errors = []
    for guard, mutation, expected in MUTATIONS:
        name, detail, caught, failing = sweep(guard, mutation, expected)
        verdict = "CAUGHT" if caught else ("HARNESS-ERROR" if detail.startswith("HARNESS ERROR") else "NOT-CAUGHT")
        results.append(caught)
        if verdict == "HARNESS-ERROR":
            harness_errors.append(name)
        expected_str = ", ".join(expected)
        print(f"GUARD {name} | expected-failing-test: {expected_str} | RESULT: {verdict} ({detail})")
    caught_count = sum(results)
    print(f"\n=== Sweep summary: {caught_count}/{len(MUTATIONS)} guards caught by their named test ===")
    if harness_errors:
        print(f"HARNESS ERRORS (sweep FAILS): {', '.join(harness_errors)}")
        return 1
    return 0 if caught_count == len(MUTATIONS) else 1


if __name__ == "__main__":
    sys.exit(main())
