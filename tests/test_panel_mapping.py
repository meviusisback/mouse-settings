#!/usr/bin/env python3
"""Panel button-mapping edits send only the edited key and merge it optimistically."""

import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class PanelMappingUpdate(unittest.TestCase):
    def test_partial_mapping_payload_and_optimistic_merge(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required to run the Panel.qml mapping assertions")
        proc = subprocess.run(
            [node, os.path.join(ROOT, "tests", "panel_mapping_test.js")],
            capture_output=True, text=True,
        )
        self.assertEqual(
            proc.returncode, 0,
            msg="panel mapping assertions failed\n" + proc.stdout + proc.stderr,
        )


if __name__ == "__main__":
    unittest.main()
