import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
TERRAFORM_DIRECTORY = REPOSITORY_ROOT / "infra" / "terraform"
VARIABLES_FILE = TERRAFORM_DIRECTORY / "variables.tf"
OUTPUTS_FILE = TERRAFORM_DIRECTORY / "outputs.tf"
EXAMPLE_TFVARS_FILE = TERRAFORM_DIRECTORY / "terraform.tfvars.example"
DEPLOY_SCRIPT = TERRAFORM_DIRECTORY / "deploy.sh"
DESTROY_SCRIPT = TERRAFORM_DIRECTORY / "destroy.sh"

# Outputs that downstream steps read after an apply.
EXPECTED_OUTPUTS = (
    "vpc_id",
    "public_subnets",
    "private_subnets",
    "eks_cluster_name",
    "eks_cluster_endpoint",
    "alb_dns_name",
)

# Records each call as one line of arguments separated by a unit separator,
# so arguments containing spaces stay intact.
STUB_TERRAFORM = """#!/bin/bash
(IFS=$'\\x1f'; printf '%s\\n' "$*") >> "$TERRAFORM_STUB_LOG"
"""


def read_blocks(path, block_type):
    """Return {name: body} for each top-level `block_type "name" { ... }`."""
    blocks = {}
    current_name = None
    body_lines = []
    header = re.compile(r'^%s\s+"([^"]+)"\s*\{\s*$' % block_type)
    for line in path.read_text().splitlines():
        if current_name is None:
            match = header.match(line)
            if match:
                current_name = match.group(1)
                body_lines = []
        elif line.startswith("}"):
            blocks[current_name] = "\n".join(body_lines)
            current_name = None
        else:
            body_lines.append(line)
    return blocks


def assigned_tfvars_names(path):
    names = set()
    for line in path.read_text().splitlines():
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        if match:
            names.add(match.group(1))
    return names


class ExampleTfvarsTests(unittest.TestCase):
    """Issue #43: an example tfvars covers every required variable."""

    def test_assigns_every_variable_without_a_default(self):
        variables = read_blocks(VARIABLES_FILE, "variable")
        required = {
            name
            for name, body in variables.items()
            if not re.search(r"^\s*default\s*=", body, re.MULTILINE)
        }
        self.assertIn("region", required)
        missing = required - assigned_tfvars_names(EXAMPLE_TFVARS_FILE)
        self.assertEqual(set(), missing)

    def test_contains_no_account_identifiers_or_arns(self):
        text = EXAMPLE_TFVARS_FILE.read_text()
        self.assertIsNone(re.search(r"(?<!\d)\d{12}(?!\d)", text))
        self.assertNotIn("arn:aws:", text)


class OutputsTests(unittest.TestCase):
    def test_exposes_expected_outputs(self):
        outputs = read_blocks(OUTPUTS_FILE, "output")
        for name in EXPECTED_OUTPUTS:
            with self.subTest(output=name):
                self.assertIn(name, outputs)


class TerraformScriptHarness(unittest.TestCase):
    """Runs a script from an unrelated directory with a terraform stand-in on PATH."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work_directory = Path(temporary.name) / "elsewhere"
        self.work_directory.mkdir()
        stub_directory = Path(temporary.name) / "bin"
        stub_directory.mkdir()
        stub = stub_directory / "terraform"
        stub.write_text(STUB_TERRAFORM)
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        self.log_file = Path(temporary.name) / "terraform-calls.log"
        self.environment = dict(
            os.environ,
            PATH="%s%s%s" % (stub_directory, os.pathsep, os.environ["PATH"]),
            TERRAFORM_STUB_LOG=str(self.log_file),
        )

    def run_script(self, script, *arguments):
        return subprocess.run(
            ["bash", str(script), *arguments],
            cwd=self.work_directory,
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def terraform_calls(self):
        if not self.log_file.exists():
            return []
        return [
            line.split("\x1f")
            for line in self.log_file.read_text().splitlines()
        ]


class DeployScriptTests(TerraformScriptHarness):
    """Issue #47: deploy.sh works from any directory and checks its input."""

    def run_deploy(self, *arguments):
        return self.run_script(DEPLOY_SCRIPT, *arguments)

    def test_rejects_missing_command_without_running_terraform(self):
        result = self.run_deploy()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Usage:", result.stderr)
        self.assertEqual([], self.terraform_calls())

    def test_rejects_unknown_command_without_running_terraform(self):
        result = self.run_deploy("plan")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Usage:", result.stderr)
        self.assertEqual([], self.terraform_calls())

    def test_deploy_runs_init_plan_and_apply_in_terraform_directory(self):
        result = self.run_deploy("deploy")
        self.assertEqual(0, result.returncode, result.stderr)
        chdir = "-chdir=%s" % TERRAFORM_DIRECTORY
        self.assertEqual(
            [
                [chdir, "init"],
                [chdir, "plan", "-out=tfplan"],
                [chdir, "apply", "-auto-approve", "tfplan"],
            ],
            self.terraform_calls(),
        )

    def test_destroy_runs_init_and_destroy_in_terraform_directory(self):
        result = self.run_deploy("destroy")
        self.assertEqual(0, result.returncode, result.stderr)
        chdir = "-chdir=%s" % TERRAFORM_DIRECTORY
        self.assertEqual(
            [
                [chdir, "init"],
                [chdir, "destroy", "-auto-approve"],
            ],
            self.terraform_calls(),
        )


class DestroyScriptTests(TerraformScriptHarness):
    """Ported from drafts #30, #37 and #39: destroy.sh targets infra/terraform from any
    directory and hands its own arguments to terraform destroy."""

    def test_destroy_runs_in_terraform_directory_with_given_arguments(self):
        result = self.run_script(DESTROY_SCRIPT, "-auto-approve", "-var-file=lab vars.tfvars")
        self.assertEqual(0, result.returncode, result.stderr)
        chdir = "-chdir=%s" % TERRAFORM_DIRECTORY
        self.assertEqual(
            [
                [chdir, "init"],
                [chdir, "destroy", "-auto-approve", "-var-file=lab vars.tfvars"],
            ],
            self.terraform_calls(),
        )


if __name__ == "__main__":
    unittest.main()
