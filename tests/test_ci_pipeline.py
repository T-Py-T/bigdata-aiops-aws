"""Guards the PR pipeline contract from issues #41 and #47 and Dependabot PR #54."""

import re
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "pr-checks.yml"
CI_SCRIPT = REPOSITORY_ROOT / "scripts" / "ci-local.sh"
OVERLAYS = ("dev", "qa", "stage", "prod")


class PullRequestWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = WORKFLOW.read_text()

    def test_setup_python_is_pinned_to_v7(self):
        self.assertIn(
            "actions/setup-python@5fda3b95a4ea91299a34e894583c3862153e4b97",
            self.workflow,
        )

    def test_kubeconform_is_installed_before_local_ci(self):
        install = self.workflow.find("kubeconform-linux-amd64.tar.gz")
        run_ci = self.workflow.find("run: bash scripts/ci-local.sh")
        self.assertNotEqual(install, -1)
        self.assertNotEqual(run_ci, -1)
        self.assertLess(install, run_ci)


class LocalCiScriptTests(unittest.TestCase):
    def setUp(self):
        self.script = CI_SCRIPT.read_text()

    def test_pip_is_upgraded_before_other_installs(self):
        upgrade = self.script.find("--upgrade pip==26.2.1")
        audit_install = self.script.find("pip-audit==2.10.1")
        self.assertNotEqual(upgrade, -1)
        self.assertLess(upgrade, audit_install)

    def test_full_environment_is_audited(self):
        self.assertRegex(self.script, re.compile(r'^"\$\{VENV\}/bin/pip-audit"$', re.MULTILINE))

    def test_every_overlay_is_rendered(self):
        match = re.search(r"^OVERLAYS=\(([^)]*)\)$", self.script, re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(tuple(match.group(1).split()), OVERLAYS)
        self.assertIn(
            'kubectl kustomize "${RENDER_DIR}/infra/k8s/overlays/${overlay}"', self.script
        )

    def test_kubeconform_runs_strict(self):
        self.assertIn('"${KUBECONFORM[@]}" -strict -ignore-missing-schemas -summary', self.script)


if __name__ == "__main__":
    unittest.main()
