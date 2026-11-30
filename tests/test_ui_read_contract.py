import subprocess
import unittest
from pathlib import Path


class UiReadContractTest(unittest.TestCase):
    def test_node_contract(self):
        root = Path(__file__).resolve().parents[1]
        # Include routing and login regressions in the normal Python entry point.
        result = subprocess.run(["node", "--test", "tests/ui_read_contract.mjs",
                                 "tests/test_workspace_routes.cjs", "tests/test_login_redirect.cjs",
                                 "tests/test_auth_session.cjs", "tests/test_profile_facts.cjs", "tests/test_profile_render.cjs"],
                                cwd=root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
