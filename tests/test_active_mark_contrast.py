#!/usr/bin/env python3
"""The bar slot's state mark, readable on every installed theme.

The derivation is the batch reference — `ActiveMark.js` from ente-auth PR #5 at
062144b, copied verbatim — and not this repo's own maths. The node side asserts:

  * the copy is still the reference byte for byte;
  * a surface a plugin cannot sample (none, or alpha below 1: a clear or glassy
    bar) returns the bar ink, because the wallpaper is not visible from here;
  * a theme whose raw active colour already clears 4.5:1 on its own bar surface
    gets that colour back unchanged;
  * every theme under the floor comes back at or above it, on the accent-to-ink
    line, with the accent's hue kept.

The palette list is the machine's own: every `colors.toml` under the installed
theme roots, each with the `[bar]` block resolved the way `Commons/Color.qml`
resolves it. A run that finds no themes fails rather than passing on nothing.
"""

import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ActiveMarkContrast(unittest.TestCase):
    def test_state_marks_readable_on_every_theme(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required to run the ActiveMark.js assertions")
        proc = subprocess.run(
            [node, os.path.join(ROOT, "tests", "active_mark_test.js")],
            capture_output=True, text=True,
        )
        # Loud on failure: the node side prints the per-theme table, then every
        # failing theme with its numbers. Keep that in the assertion message so a
        # red run says which theme and which measurement, not just "exit 1".
        self.assertEqual(
            proc.returncode, 0,
            msg="theme state mark floors violated\n" + proc.stdout + proc.stderr,
        )
        self.assertIn("state marks readable on every installed theme", proc.stdout)


if __name__ == "__main__":
    unittest.main()
