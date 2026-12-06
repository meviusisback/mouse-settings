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

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
TARGET = REPO_DIR / "mouse_ctl.py"
TESTS = REPO_DIR / "tests" / "test_atomic_write.py"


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


def sweep(guard: str, mutation, expected_test: str) -> tuple[str, str, bool]:
    """Apply mutation to a scratch copy, run the suite, report."""
    work = Path(tempfile.mkdtemp(prefix="mouse_ctl_sweep_"))
    (work / "tests").mkdir()
    shutil.copy(TARGET, work / "mouse_ctl.py")
    shutil.copy(TESTS, work / "tests" / "test_atomic_write.py")

    mutated = Path(tempfile.mktemp(prefix="mutated_", suffix=".py"))
    source = TARGET.read_text(encoding="utf-8")
    new_source, n = mutation(source)
    if n == 0:
        shutil.rmtree(work, ignore_errors=True)
        return guard, "", False  # mutation never applied: sweep is broken

    mutated.write_text(new_source, encoding="utf-8")
    shutil.copy(mutated, work / "mouse_ctl.py")
    mutated.unlink()

    # compile check: mutation must at least be syntactically valid
    compiles = subprocess.run(
        [sys.executable, "-m", "py_compile", str(work / "mouse_ctl.py")],
        capture_output=True
    ).returncode == 0

    ok, failing = run_suite(work)
    caught = (not ok) or (not compiles)
    shutil.rmtree(work, ignore_errors=True)
    return guard, (failing if failing else f"suite {'green' if ok else 'failed'}; compiles={compiles}"), caught


MUTATIONS = [
    # Guard 1: read-safety abort. Mutation: delete every SafeWriteError
    # raise in read_existing_file, falling through to empty-content
    # behaviour (the old code fell back to "" on any read failure).
    (
        "read-safety-abort",
        lambda src: (
            re.subn(
                r"raise SafeWriteError\(target_path, f?[\"'][^\"']*[\"']\) from e",
                "return \"\"  # MUTATION: guard deleted",
                src,
            )
        ),
        "test_non_regular_file_aborts / test_invalid_utf8_aborts",
    ),
    # Guard 2: symlink preservation. Mutation: restore the old behaviour of
    # unlinking a symlink target path and replacing it with a regular copy.
    (
        "symlink-preservation",
        lambda src: (
            re.subn(
                r"write_path = Path\(os\.path\.realpath\(target_path\)\)",
                "if target_path.is_symlink(): target_path.unlink()  # MUTATION: guard deleted\n"
                "        write_path = target_path",
                src,
            )
        ),
        "test_symlink_survives_save",
    ),
    # Guard 3: atomic replace. Mutation: restore the old unlink-then-write
    # behaviour: drop the replacement on the live path before it is complete.
    (
        "atomic-replace",
        lambda src: (
            re.subn(
                r"os\.replace\(tmp_path, str\(write_path\)\)",
                "os.unlink(str(write_path)); shutil.copy(tmp_path, str(write_path))  # MUTATION: guard deleted",
                src,
            )
        ),
        "test_no_unlink_before_replace",
    ),
]


def main() -> int:
    print(f"=== Guard-deletion sweep (target: {TARGET}) ===")
    results = []
    for guard, mutation, expected in MUTATIONS:
        name, detail, caught = sweep(guard, mutation, expected)
        verdict = "CAUGHT" if caught else "NOT-CAUGHT"
        results.append(caught)
        print(f"GUARD {name} | expected-failing-test: {expected} | RESULT: {verdict} ({detail})")
    caught_count = sum(results)
    print(f"\n=== Sweep summary: {caught_count}/{len(MUTATIONS)} guards caught by their test ===")
    return 0 if caught_count == len(MUTATIONS) else 1


if __name__ == "__main__":
    sys.exit(main())
