import ast
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
# Issue #45: every file create_project.sh writes, so the generator and the
# checked-in tree cannot drift apart in either direction.
GENERATED_FILES = (
    "infra/airflow/Dockerfile",
    "infra/airflow/dags/pipeline_dag.py",
    "infra/argo-cd/application.yaml",
    "infra/k8s/base/airflow-deployment.yaml",
    "infra/k8s/base/data_catalog-deployment.yaml",
    "infra/k8s/base/grafana.yaml",
    "infra/k8s/base/kafka_ingest-deployment.yaml",
    "infra/k8s/base/ksqdb_connector-deployment.yaml",
    "infra/k8s/base/kustomization.yaml",
    "infra/k8s/base/prometheus.yaml",
    "infra/k8s/base/python_stream_processor-deployment.yaml",
    "infra/k8s/base/realtime_processor-deployment.yaml",
    "infra/k8s/base/serving_trino-deployment.yaml",
    "infra/k8s/base/spark_batch_processor-deployment.yaml",
    "infra/k8s/base/visualization_metabase-deployment.yaml",
    "infra/k8s/base/visualization_superset-deployment.yaml",
    "infra/k8s/overlays/dev/kustomization.yaml",
    "infra/k8s/overlays/dev/patch.yaml",
    "services/data_catalog/Dockerfile",
    "services/kafka_ingest/Dockerfile",
    "services/kafka_ingest/requirements.txt",
    "services/kafka_ingest/src/ingest.py",
    "services/ksqdb_connector/Dockerfile",
    "services/ksqdb_connector/requirements.txt",
    "services/ksqdb_connector/src/connector.py",
    "services/python_stream_processor/Dockerfile",
    "services/python_stream_processor/requirements.txt",
    "services/python_stream_processor/src/processor.py",
    "services/realtime_processor/Dockerfile",
    "services/realtime_processor/src/realtime_processor.py",
    "services/serving_trino/Dockerfile",
    "services/serving_trino/config/config.properties",
    "services/spark_batch_processor/Dockerfile",
    "services/spark_batch_processor/src/batch_processor.py",
    "services/visualization_metabase/Dockerfile",
    "services/visualization_superset/Dockerfile",
)


class ScaffoldTests(unittest.TestCase):
    def test_generator_matches_checked_in_dependencies(self):
        with tempfile.TemporaryDirectory() as generated_root:
            result = subprocess.run(
                ["bash", str(REPOSITORY_ROOT / "create_project.sh")],
                cwd=generated_root,
                check=True,
                capture_output=True,
                text=True,
            )

            self.assertEqual(result.stderr, "")
            generated = sorted(
                path.relative_to(generated_root).as_posix()
                for path in Path(generated_root).rglob("*")
                if path.is_file()
            )
            self.assertEqual(generated, sorted(GENERATED_FILES))
            for relative_path in GENERATED_FILES:
                with self.subTest(path=relative_path):
                    self.assertEqual(
                        (Path(generated_root) / relative_path).read_bytes(),
                        (REPOSITORY_ROOT / relative_path).read_bytes(),
                    )

    def test_parent_images_are_immutable(self):
        for dockerfile in REPOSITORY_ROOT.glob("**/Dockerfile"):
            first_line = dockerfile.read_text().splitlines()[0]
            self.assertRegex(
                first_line,
                r"^FROM [^\s]+@sha256:[0-9a-f]{64}$",
                str(dockerfile.relative_to(REPOSITORY_ROOT)),
            )

    def test_python_sources_parse(self):
        source_roots = (REPOSITORY_ROOT / "services", REPOSITORY_ROOT / "infra")
        for source_root in source_roots:
            for source_file in source_root.rglob("*.py"):
                ast.parse(source_file.read_text(), filename=str(source_file))

    def test_workflows_are_pull_request_only(self):
        workflows = tuple((REPOSITORY_ROOT / ".github" / "workflows").glob("*"))
        self.assertTrue(workflows)
        forbidden_triggers = re.compile(
            r"^\s{0,2}(push|schedule|workflow_dispatch|repository_dispatch|workflow_run):",
            re.MULTILINE,
        )
        for workflow in workflows:
            content = workflow.read_text()
            self.assertIn("\n  pull_request:\n", content)
            self.assertIsNone(forbidden_triggers.search(content), workflow.name)


if __name__ == "__main__":
    unittest.main()
