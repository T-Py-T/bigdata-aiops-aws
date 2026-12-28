"""Guards the PR pipeline contract from issues #41, #42 and #47 and Dependabot PR #54,
and the dependency update checks ported from drafts #27 and #39.

The scripts/ci-local.sh tests source the script, which defines its steps without
running them, and drive one step at a time against stand-in tools on PATH.
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
import venv
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "pr-checks.yml"
DEPENDABOT_CONFIG = REPOSITORY_ROOT / ".github" / "dependabot.yml"
CI_SCRIPT = REPOSITORY_ROOT / "scripts" / "ci-local.sh"
OVERLAY_NAMES = sorted(p.name for p in (REPOSITORY_ROOT / "infra/k8s/overlays").iterdir())
REQUIREMENTS_FILES = sorted(
    p.relative_to(REPOSITORY_ROOT).as_posix()
    for p in (REPOSITORY_ROOT / "services").glob("*/requirements.txt")
)
# What kubectl 1.38 (kustomize 5.8) prints, exit status 0, for an overlay that
# still lists `bases:`, the shape every overlay had before issue #42.
KUSTOMIZE_DEPRECATION_WARNING = (
    "# Warning: 'bases' is deprecated. Please use 'resources' instead. "
    "Run 'kustomize edit fix' to update your Kustomization automatically."
)
RECORD_ARGUMENTS = 'printf "%s\\n" "$*" >> "${CALL_LOG}"\n'


def write_tool(directory, name, body):
    path = Path(directory) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)
    return path


def run_ci_step(commands, tools_dir, call_log, extra_env=None):
    """Source ci-local.sh, then run commands in the same bash with tools_dir first on PATH."""
    env = {
        **os.environ,
        "PATH": f"{tools_dir}{os.pathsep}{os.environ['PATH']}",
        "CALL_LOG": str(call_log),
        **(extra_env or {}),
    }
    return subprocess.run(
        ["bash", "-c", f'source "$1"\n{commands}', "ci-local-test", str(CI_SCRIPT)],
        cwd=REPOSITORY_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


def logged_calls(call_log):
    return call_log.read_text().splitlines() if call_log.exists() else []


def workflow_step_script(workflow, step_name):
    """Return the `run: |` block of the named step, dedented to plain bash."""
    lines = workflow.splitlines()
    run = lines.index(f"      - name: {step_name}") + 1
    if lines[run].strip() != "run: |":
        raise ValueError(f"{step_name} has no run block")
    body = []
    for line in lines[run + 1:]:
        if line.strip() and not line.startswith(" " * 10):
            break
        body.append(line[10:])
    return "\n".join(body) + "\n"


class PullRequestWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = WORKFLOW.read_text()

    def test_every_action_is_pinned_to_a_full_commit_sha(self):
        # Checks the pin's shape, never one SHA, so Dependabot's weekly action bumps still pass.
        actions = re.findall(r"^\s*(?:-\s*)?uses:\s*(\S+)", self.workflow, re.MULTILINE)

        self.assertIn("actions/setup-python", {action.split("@")[0] for action in actions})
        for action in actions:
            self.assertRegex(action, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")

    def test_kubeconform_is_installed_before_local_ci(self):
        install = self.workflow.find("kubeconform-linux-amd64.tar.gz")
        run_ci = self.workflow.find("run: bash scripts/ci-local.sh")
        self.assertNotEqual(install, -1)
        self.assertNotEqual(run_ci, -1)
        self.assertLess(install, run_ci)

    def test_kubeconform_archive_failing_its_checksum_is_never_extracted(self):
        script = workflow_step_script(self.workflow, "Set up kubeconform")
        with tempfile.TemporaryDirectory() as scratch_name:
            scratch = Path(scratch_name)
            tools = scratch / "tools"
            call_log = scratch / "calls.log"
            # curl saves a tampered archive where -o points; sudo runs what it is given.
            write_tool(
                tools,
                "curl",
                'echo curl >> "${CALL_LOG}"\n'
                'while [[ $# -gt 0 && "$1" != "-o" ]]; do shift; done\n'
                'echo tampered > "$2"\n',
            )
            write_tool(tools, "sudo", '"$@"\n')
            write_tool(tools, "tar", 'echo "tar $*" >> "${CALL_LOG}"\n')
            # No /usr/local/bin, where the runner already holds a kubeconform by now.
            path = os.pathsep.join((str(tools), "/usr/bin", "/bin", "/usr/sbin", "/sbin"))

            # GitHub Actions runs `run:` blocks with bash -eo pipefail.
            result = subprocess.run(
                ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                env={"PATH": path, "RUNNER_TEMP": scratch_name, "CALL_LOG": str(call_log)},
                capture_output=True,
                text=True,
            )
            calls = logged_calls(call_log)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAILED", result.stdout)
        self.assertEqual(calls, ["curl"])


class DependencyUpdateTests(unittest.TestCase):
    def dependabot_entries(self):
        return re.findall(
            r"^\s*- package-ecosystem: (\S+)\n\s*directory: (\S+)$",
            DEPENDABOT_CONFIG.read_text(),
            re.MULTILINE,
        )

    def test_dependabot_watches_every_service_terraform_and_actions(self):
        # Ported from draft #39: a renamed folder or a new service would otherwise drop
        # out of the weekly update and vulnerability pull requests without notice.
        entries = self.dependabot_entries()
        for ecosystem, directory in entries:
            with self.subTest(ecosystem=ecosystem, directory=directory):
                self.assertTrue((REPOSITORY_ROOT / directory.lstrip("/")).is_dir())
        expected = {("pip", "/" + Path(path).parent.as_posix()) for path in REQUIREMENTS_FILES}
        expected |= {("terraform", "/infra/terraform"), ("github-actions", "/")}
        self.assertLessEqual(expected, set(entries))

    def test_service_requirements_pin_exact_versions(self):
        # Ported from draft #27: pip-audit and Dependabot read these files, and the
        # images build from them, so a range would let a build drift from what was audited.
        for path in REQUIREMENTS_FILES:
            lines = [
                line.strip()
                for line in (REPOSITORY_ROOT / path).read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            with self.subTest(path=path):
                self.assertTrue(lines)
                for line in lines:
                    self.assertRegex(line, r"^[A-Za-z0-9][A-Za-z0-9._-]*==[0-9][^\s,;<>=!~]*$")


class LocalCiScriptTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.tools = self.scratch / "tools"
        self.tools.mkdir()
        self.venv = self.scratch / "venv"
        self.call_log = self.scratch / "calls.log"

    def run_step(self, commands, extra_env=None):
        return run_ci_step(
            f'VENV="{self.venv}"\n{commands}', self.tools, self.call_log, extra_env
        )

    def test_main_lints_and_renders_overlays_after_the_venv_exists(self):
        steps = (
            "check_shell_syntax",
            "run_unit_tests",
            "require_tools",
            "create_venv",
            "lint_python",
            "audit_dependencies",
            "validate_terraform",
            "fill_placeholders",
            "render_overlays",
        )
        recorders = "".join(f'{step}() {{ echo {step}; }}\n' for step in steps)

        result = self.run_step(recorders + "main")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), list(steps))

    def test_pip_is_upgraded_before_other_installs(self):
        write_tool(self.tools, "python3", "")
        write_tool(self.venv / "bin", "python", RECORD_ARGUMENTS)

        result = self.run_step("create_venv")

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = logged_calls(self.call_log)
        self.assertRegex(
            calls[0], r"^-m pip install --disable-pip-version-check --upgrade pip==\S+$"
        )
        self.assertTrue(any("ruff==" in call for call in calls[1:]), calls)

    def test_create_venv_enables_posix_venv_symlinks(self):
        write_tool(self.tools, "python3", "")
        write_tool(self.venv / "bin", "python", RECORD_ARGUMENTS)
        recorder = 'enable_posix_venv_symlinks() { echo "symlinks" >> "${CALL_LOG}"; }\n'

        result = self.run_step(recorder + "create_venv")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(logged_calls(self.call_log)[-1], "symlinks")

    @unittest.skipIf(os.name == "nt", "POSIX venv symlinks do not apply on Windows")
    def test_enable_posix_venv_symlinks_makes_nested_env_builder_runnable(self):
        venv.EnvBuilder(with_pip=False, symlinks=True).create(self.venv)

        setup = self.run_step("enable_posix_venv_symlinks")
        self.assertEqual(setup.returncode, 0, setup.stderr)

        nested_default = self.scratch / "nested-default"
        nested_copied = self.scratch / "nested-copied"
        probe = subprocess.run(
            [
                str(self.venv / "bin" / "python"),
                "-c",
                "import sys, venv\n"
                "class ScratchAuditEnv(venv.EnvBuilder):\n"
                "    def __init__(self):\n"
                "        super().__init__(with_pip=False)\n"
                "ScratchAuditEnv().create(sys.argv[1])\n"
                "venv.EnvBuilder(with_pip=False, symlinks=False).create(sys.argv[2])\n",
                str(nested_default),
                str(nested_copied),
            ],
            capture_output=True,
            text=True,
        )

        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertTrue((nested_default / "bin" / "python").is_symlink())
        self.assertFalse((nested_copied / "bin" / "python").is_symlink())
        nested_run = subprocess.run(
            [str(nested_default / "bin" / "python"), "-c", "import sys; print(sys.version)"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(nested_run.returncode, 0, nested_run.stderr)

    def test_every_requirements_file_and_the_full_environment_are_audited(self):
        write_tool(self.venv / "bin", "pip-audit", RECORD_ARGUMENTS)

        result = self.run_step("audit_dependencies")

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = logged_calls(self.call_log)
        self.assertEqual(
            sorted(calls[:-1]), [f"--requirement {path}" for path in REQUIREMENTS_FILES]
        )
        self.assertEqual(calls[-1], "")

    def test_ruff_checks_services_airflow_and_tests(self):
        write_tool(self.venv / "bin", "ruff", RECORD_ARGUMENTS)

        result = self.run_step("lint_python")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(logged_calls(self.call_log), ["check services infra/airflow tests"])

    def test_ruff_findings_fail_the_run(self):
        write_tool(
            self.venv / "bin",
            "ruff",
            "echo 'tests/example.py:1:8: F401 [*] `os` imported but unused'\nexit 1\n",
        )

        result = self.run_step("lint_python\necho lint-passed")

        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("lint-passed", result.stdout)

    def test_fill_placeholders_skips_a_service_virtualenv(self):
        # The README demo creates services/kafka_ingest/.venv; this line is from the h11
        # package that uvicorn installs there, and is not a placeholder of ours.
        project = self.scratch / "project"
        for tree in ("infra", "services"):
            shutil.copytree(
                REPOSITORY_ROOT / tree,
                project / tree,
                ignore=shutil.ignore_patterns(".terraform", ".venv", "__pycache__"),
            )
        vendored = project / "services/kafka_ingest/.venv/lib/python3.12/site-packages/h11"
        vendored.mkdir(parents=True)
        (vendored / "_abnf.py").write_text(
            'chunk_size = r"({HEXDIG}){{1,20}}".format(**globals())\n'
        )
        render_dir = self.scratch / "render"
        render_dir.mkdir()

        result = self.run_step(f'cd "{project}"\nfill_placeholders "{render_dir}"')

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((render_dir / "services/kafka_ingest/.venv").exists())

    def render(self, warn_overlay=""):
        write_tool(
            self.tools,
            "kubectl",
            'printf "apiVersion: v1\\nkind: ServiceAccount\\nmetadata:\\n  name: prometheus\\n"\n'
            'if [[ "$(basename "$2")" == "${WARN_OVERLAY}" ]]; then\n'
            f'  echo "{KUSTOMIZE_DEPRECATION_WARNING}" >&2\n'
            "fi\n",
        )
        kubeconform = write_tool(self.tools, "kubeconform-recorder", RECORD_ARGUMENTS)
        render_dir = self.scratch / "render"
        render_dir.mkdir()
        result = self.run_step(
            f'KUBECONFORM=("{kubeconform}")\nrender_overlays "{render_dir}"',
            {"WARN_OVERLAY": warn_overlay},
        )
        return result, render_dir

    def test_every_overlay_is_validated_strictly_when_kustomize_is_quiet(self):
        result, render_dir = self.render()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            sorted(logged_calls(self.call_log)),
            sorted(
                f"-strict -ignore-missing-schemas -summary {render_dir}/{overlay}.yaml"
                for overlay in OVERLAY_NAMES
            ),
        )

    def test_kustomize_deprecation_warning_fails_the_run(self):
        result, _ = self.render(warn_overlay="qa")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(KUSTOMIZE_DEPRECATION_WARNING, result.stderr)
        self.assertIn("qa overlay", result.stderr)


if __name__ == "__main__":
    unittest.main()
