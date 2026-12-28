"""Runtime and manifest checks for the fixes in issues #42, #46 and #47, plus the
unique checks ported from the test draft pull requests #25 to #39.

The service modules import fastapi, kafka, pyspark and airflow, which are not
installed for the scaffold tests, so each module is loaded against small
sys.modules stand-ins that record how the service code calls them.
"""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
OVERLAYS = ("dev", "qa", "stage", "prod")
PLACEHOLDER = re.compile(r"\{\{ ([A-Z_]+) \}\}")


class RecordingKafkaClient:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.calls = []

    def send(self, topic, value):
        self.calls.append(("send", topic, value))

    def flush(self):
        self.calls.append(("flush",))

    def close(self):
        self.calls.append(("close",))


class FailingSendProducer(RecordingKafkaClient):
    def send(self, topic, value):
        raise RuntimeError("broker unavailable")


class FakeFastAPI:
    def __init__(self):
        self.routes = {}

    def route(self, method, path):
        def register(function):
            self.routes[(method, path)] = function
            return function

        return register

    def get(self, path):
        return self.route("GET", path)

    def post(self, path):
        return self.route("POST", path)


def kafka_stub(producer_class=RecordingKafkaClient):
    class KafkaProducer(producer_class):
        instances = []

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.instances.append(self)

    module = types.ModuleType("kafka")
    module.KafkaProducer = KafkaProducer
    module.KafkaConsumer = RecordingKafkaClient
    return module


def fastapi_stub():
    module = types.ModuleType("fastapi")
    module.FastAPI = FakeFastAPI
    return module


def pyspark_stubs(spark_session):
    pyspark = types.ModuleType("pyspark")
    sql = types.ModuleType("pyspark.sql")
    session_class = mock.MagicMock(name="SparkSession")
    session_class.builder.appName.return_value.getOrCreate.return_value = spark_session
    sql.SparkSession = session_class
    pyspark.sql = sql
    return {"pyspark": pyspark, "pyspark.sql": sql}


def airflow_stubs(created_operators, edges=None):
    edges = [] if edges is None else edges

    class BashOperator:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            created_operators.append(self)

        def __rshift__(self, other):
            edges.append((self.kwargs["task_id"], other.kwargs["task_id"]))
            return other

    modules = {
        name: types.ModuleType(name)
        for name in (
            "airflow",
            "airflow.providers",
            "airflow.providers.standard",
            "airflow.providers.standard.operators",
            "airflow.providers.standard.operators.bash",
            "airflow.sdk",
        )
    }
    modules["airflow.providers.standard.operators.bash"].BashOperator = BashOperator
    modules["airflow.sdk"].DAG = lambda *args, **kwargs: types.SimpleNamespace(
        args=args, kwargs=kwargs
    )
    return modules


def load_module(relative_path, stubs):
    module_name = "scaffold_" + Path(relative_path).stem
    spec = importlib.util.spec_from_file_location(module_name, REPOSITORY_ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module


class KafkaBrokerSettingTests:
    """Issue #46: both Kafka clients read KAFKA_BROKER at runtime."""

    module_path = None

    def load(self, **stubs):
        return load_module(self.module_path, {"kafka": kafka_stub(), **stubs})

    def test_comma_separated_broker_list_is_split_and_trimmed(self):
        module = self.load()
        broker = " broker-1.kafka.svc:9092, broker-2.kafka.svc:9092 ,,"
        with mock.patch.dict(os.environ, {"KAFKA_BROKER": broker}):
            self.assertEqual(
                module.kafka_bootstrap_servers(),
                ["broker-1.kafka.svc:9092", "broker-2.kafka.svc:9092"],
            )

    def test_unset_empty_or_blank_broker_falls_back_to_placeholder(self):
        module = self.load()
        with mock.patch.dict(os.environ, clear=True):
            self.assertEqual(module.kafka_bootstrap_servers(), ["{{ KAFKA_BROKER }}"])
        # kafka-python 3.0.13 rejects an empty broker list with a bare IndexError
        # ("Cannot choose from an empty sequence"), so a blank value counts as unset.
        for broker in ("", "   ", " , ,"):
            with self.subTest(broker=broker), mock.patch.dict(
                os.environ, {"KAFKA_BROKER": broker}
            ):
                self.assertEqual(module.kafka_bootstrap_servers(), ["{{ KAFKA_BROKER }}"])


class IngestServiceTests(KafkaBrokerSettingTests, unittest.TestCase):
    module_path = "services/kafka_ingest/src/ingest.py"

    def load(self, producer_class=RecordingKafkaClient):
        return load_module(
            self.module_path,
            {"kafka": kafka_stub(producer_class), "fastapi": fastapi_stub()},
        )

    def test_producer_connects_to_runtime_broker(self):
        module = self.load()
        with mock.patch.dict(os.environ, {"KAFKA_BROKER": "kafka.data.svc:9092"}):
            producer = module.create_producer()
        self.assertEqual(producer.kwargs["bootstrap_servers"], ["kafka.data.svc:9092"])
        serialize = producer.kwargs["value_serializer"]
        self.assertEqual(serialize({"sample": "data"}), b'{"sample": "data"}')

    def test_ingest_sends_flushes_and_closes(self):
        module = self.load()
        response = module.ingest_data({"sample": "data"})
        self.assertEqual(response, {"message": "Data ingested"})
        self.assertEqual(
            module.KafkaProducer.instances[0].calls,
            [("send", "ingest_topic", {"sample": "data"}), ("flush",), ("close",)],
        )

    def test_ingest_closes_producer_when_send_fails(self):
        module = self.load(FailingSendProducer)
        with self.assertRaises(RuntimeError):
            module.ingest_data({"sample": "data"})
        self.assertEqual(module.KafkaProducer.instances[0].calls, [("close",)])

    def test_serves_health_and_ingest_routes(self):
        # Ported from drafts #25, #27, #35, #37 and #39: the Airflow DAG posts to /ingest
        # and the README demo checks /health.
        module = self.load()
        self.assertEqual(
            module.app.routes,
            {("GET", "/health"): module.health_check, ("POST", "/ingest"): module.ingest_data},
        )
        self.assertEqual(module.health_check(), {"status": "ok"})


class StreamProcessorTests(KafkaBrokerSettingTests, unittest.TestCase):
    module_path = "services/python_stream_processor/src/processor.py"

    def test_decode_kafka_value_parses_utf8_json(self):
        module = self.load()
        message = '{"city": "Zürich", "count": 3}'.encode("utf-8")
        self.assertEqual(module.decode_kafka_value(message), {"city": "Zürich", "count": 3})

    def test_consumer_reads_ingest_topic_from_runtime_broker(self):
        module = self.load()
        with mock.patch.dict(os.environ, {"KAFKA_BROKER": "kafka.data.svc:9092"}):
            consumer = module.create_consumer()
        self.assertEqual(consumer.args, ("ingest_topic",))
        self.assertEqual(consumer.kwargs["bootstrap_servers"], ["kafka.data.svc:9092"])
        self.assertIs(consumer.kwargs["value_deserializer"], module.decode_kafka_value)


class ConnectorTests(unittest.TestCase):
    def test_connector_imports_without_requests_installed(self):
        """Issue #47: requests is only used in commented examples."""
        module = load_module("services/ksqdb_connector/src/connector.py", {"requests": None})
        with self.assertLogs(level="INFO") as logs:
            module.push_to_pinot({"key": "value"})
            module.push_to_elastic({"key": "value"})
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [
                "Pushing data to Pinot: {'key': 'value'}",
                "Pushing data to Elastic: {'key': 'value'}",
            ],
        )


class SparkSessionCleanupTests(unittest.TestCase):
    """Issue #46: Spark jobs stop their session even when reading fails."""

    def run_job(self, relative_path, spark_session):
        module = load_module(relative_path, pyspark_stubs(spark_session))
        module.main()

    def test_batch_processor_stops_session_after_success(self):
        spark = mock.MagicMock(name="spark")
        self.run_job("services/spark_batch_processor/src/batch_processor.py", spark)
        spark.read.parquet.assert_called_once_with("s3a://{{ S3_BUCKET }}")
        spark.stop.assert_called_once_with()

    def test_batch_processor_stops_session_when_read_fails(self):
        spark = mock.MagicMock(name="spark")
        spark.read.parquet.side_effect = RuntimeError("bucket not found")
        with self.assertRaises(RuntimeError):
            self.run_job("services/spark_batch_processor/src/batch_processor.py", spark)
        spark.stop.assert_called_once_with()

    def test_realtime_processor_stops_session_when_stream_fails(self):
        spark = mock.MagicMock(name="spark")
        spark.readStream.format.side_effect = RuntimeError("stream source unavailable")
        with self.assertRaises(RuntimeError):
            self.run_job("services/realtime_processor/src/realtime_processor.py", spark)
        spark.stop.assert_called_once_with()


class AirflowPipelineDagTests(unittest.TestCase):
    def test_ingest_task_posts_json_with_content_type(self):
        """Issue #47: FastAPI rejects the sample body without a JSON content type."""
        operators = []
        load_module("infra/airflow/dags/pipeline_dag.py", airflow_stubs(operators))
        ingest = next(op for op in operators if op.kwargs["task_id"] == "run_ingest")

        with tempfile.TemporaryDirectory() as bin_dir:
            fake_curl = Path(bin_dir) / "curl"
            fake_curl.write_text(
                f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n"
            )
            fake_curl.chmod(0o755)
            env = {**os.environ, "PATH": bin_dir + os.pathsep + os.environ["PATH"]}
            result = subprocess.run(
                ["bash", "-c", ingest.kwargs["bash_command"]],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )

        arguments = json.loads(result.stdout)
        self.assertIn("-sSf", arguments)
        self.assertEqual(arguments[arguments.index("-X") + 1], "POST")
        self.assertEqual(arguments[arguments.index("-H") + 1], "Content-Type: application/json")
        self.assertEqual(json.loads(arguments[arguments.index("-d") + 1]), {"sample": "data"})
        self.assertIn("http://kafka-ingest:8000/ingest", arguments)

    def test_pipeline_runs_ingest_then_stream_then_batch_daily(self):
        # Ported from drafts #27, #35 and #37.
        operators, edges = [], []
        load_module("infra/airflow/dags/pipeline_dag.py", airflow_stubs(operators, edges))
        dag = operators[0].kwargs["dag"]

        self.assertEqual(dag.args, ("data_pipeline",))
        self.assertEqual(dag.kwargs["schedule"], "@daily")
        self.assertIs(dag.kwargs["catchup"], False)
        for operator in operators:
            self.assertIs(operator.kwargs["dag"], dag)
        self.assertEqual(
            edges,
            [
                ("run_ingest", "run_stream_processor"),
                ("run_stream_processor", "run_batch_processor"),
            ],
        )


@unittest.skipUnless(shutil.which("kubectl"), "kubectl is not on PATH")
class KustomizeOverlayTests(unittest.TestCase):
    """Issues #42, #46 and #47 as seen in the manifests each overlay renders."""

    @classmethod
    def setUpClass(cls):
        cls.work_dir = tempfile.TemporaryDirectory()
        work = Path(cls.work_dir.name)
        shutil.copytree(REPOSITORY_ROOT / "infra" / "k8s", work / "k8s")
        # Unquoted {{ NAME }} placeholders are YAML flow mappings, so the copy
        # gets concrete values before kustomize can parse it.
        for manifest in (work / "k8s").rglob("*.yaml"):
            manifest.write_text(
                PLACEHOLDER.sub(
                    lambda m: "registry.example/" + m.group(1).lower().replace("_", "-"),
                    manifest.read_text(),
                )
            )
        kubeconfig = work / "kubeconfig"
        kubeconfig.write_text("")
        cls.env = {**os.environ, "KUBECONFIG": str(kubeconfig)}
        cls.rendered = {}
        cls.stderr = {}
        for overlay in OVERLAYS:
            result = subprocess.run(
                ["kubectl", "kustomize", str(work / "k8s" / "overlays" / overlay)],
                env=cls.env,
                check=True,
                capture_output=True,
                text=True,
            )
            cls.stderr[overlay] = result.stderr
            cls.rendered[overlay] = cls.to_objects(work / f"{overlay}.yaml", result.stdout)

    @classmethod
    def tearDownClass(cls):
        cls.work_dir.cleanup()

    @classmethod
    def to_objects(cls, path, rendered_yaml):
        # kubectl turns YAML into JSON without a cluster when --local is set;
        # removing a label nobody sets leaves each object otherwise unchanged.
        path.write_text(rendered_yaml)
        result = subprocess.run(
            ["kubectl", "label", "--local", "-o", "json", "-f", str(path), "scaffold-probe-"],
            env=cls.env,
            check=True,
            capture_output=True,
            text=True,
        )
        decoder = json.JSONDecoder()
        text = result.stdout.strip()
        objects = {}
        position = 0
        while position < len(text):
            obj, end = decoder.raw_decode(text, position)
            objects[(obj["kind"], obj["metadata"]["name"])] = obj
            position = end
            while position < len(text) and text[position].isspace():
                position += 1
        return objects

    def each_overlay(self):
        # Callers open subTest themselves: a generator suspended inside subTest() swallows
        # the GeneratorExit a failing loop body sends it, which misreports the failure.
        return [(overlay, self.rendered[overlay]) for overlay in OVERLAYS]

    @staticmethod
    def container(objects, deployment):
        return objects[("Deployment", deployment)]["spec"]["template"]["spec"]["containers"][0]

    def test_overlays_render_without_deprecation_warnings(self):
        for overlay in OVERLAYS:
            with self.subTest(overlay=overlay):
                self.assertEqual(self.stderr[overlay], "")
                self.assertTrue(self.rendered[overlay])

    def test_kustomizations_declare_their_type(self):
        kustomizations = [REPOSITORY_ROOT / "infra/k8s/base/kustomization.yaml"] + [
            REPOSITORY_ROOT / "infra/k8s/overlays" / overlay / "kustomization.yaml"
            for overlay in OVERLAYS
        ]
        for path in kustomizations:
            top_level = dict(
                re.findall(r"^([A-Za-z]+): *(\S*)$", path.read_text(), re.MULTILINE)
            )
            with self.subTest(path=str(path.relative_to(REPOSITORY_ROOT))):
                self.assertEqual(top_level.get("apiVersion"), "kustomize.config.k8s.io/v1beta1")
                self.assertEqual(top_level.get("kind"), "Kustomization")

    def test_overlay_patches_and_image_tags_apply(self):
        # Ported from drafts #28, #32 and #37: each overlay's replica count and image tag
        # reach every workload, not only kafka-ingest. Grafana's image is pinned by digest
        # and keeps the base replica count.
        replicas = {"dev": 1, "qa": 2, "stage": 2, "prod": 3}
        for overlay in OVERLAYS:
            with self.subTest(overlay=overlay):
                objects = self.rendered[overlay]
                workloads = [
                    name
                    for kind, name in objects
                    if kind == "Deployment" and name != "grafana"
                ]
                self.assertIn("kafka-ingest", workloads)
                for name in workloads:
                    deployment = objects[("Deployment", name)]
                    self.assertEqual(deployment["spec"]["replicas"], replicas[overlay], name)
                    image = self.container(objects, name)["image"]
                    self.assertTrue(image.endswith(":" + overlay), (name, image))
                self.assertEqual(
                    self.container(objects, "kafka-ingest")["image"],
                    "registry.example/kafka-ingest-image:" + overlay,
                )

    def test_deployment_selectors_match_their_pod_labels(self):
        # Ported from draft #39: the API server rejects a Deployment whose selector
        # does not match its pod template labels.
        for overlay, objects in self.each_overlay():
            with self.subTest(overlay=overlay):
                for (kind, name), obj in objects.items():
                    if kind != "Deployment":
                        continue
                    selector = obj["spec"]["selector"]["matchLabels"]
                    labels = obj["spec"]["template"]["metadata"]["labels"]
                    self.assertTrue(selector, name)
                    self.assertLessEqual(selector.items(), labels.items(), name)

    def assert_cluster_ip_service(self, objects, name, port):
        service = objects[("Service", name)]
        self.assertEqual(service["spec"].get("type", "ClusterIP"), "ClusterIP")
        pod_labels = objects[("Deployment", name)]["spec"]["template"]["metadata"]["labels"]
        self.assertEqual(service["spec"]["selector"], {"app": name})
        self.assertEqual(pod_labels["app"], name)
        self.assertEqual(
            [(p["port"], p["targetPort"]) for p in service["spec"]["ports"]], [(port, port)]
        )
        container_ports = [p["containerPort"] for p in self.container(objects, name)["ports"]]
        self.assertIn(port, container_ports)

    def test_kafka_ingest_has_cluster_ip_service(self):
        for overlay, objects in self.each_overlay():
            with self.subTest(overlay=overlay):
                self.assert_cluster_ip_service(objects, "kafka-ingest", 8000)

    def test_serving_trino_has_cluster_ip_service(self):
        # Ported from drafts #27 and #39: Trino's own HTTP port and discovery URI must
        # match the port its container and Service expose.
        config_file = REPOSITORY_ROOT / "services/serving_trino/config/config.properties"
        config = dict(
            line.split("=", 1)
            for line in config_file.read_text().splitlines()
            if "=" in line and not line.startswith("#")
        )
        self.assertEqual(config["http-server.http.port"], "8080")
        self.assertEqual(urlsplit(config["discovery.uri"]).port, 8080)
        for overlay, objects in self.each_overlay():
            with self.subTest(overlay=overlay):
                self.assert_cluster_ip_service(objects, "serving-trino", 8080)

    def test_grafana_service_has_backing_deployment(self):
        for overlay, objects in self.each_overlay():
            with self.subTest(overlay=overlay):
                self.assert_cluster_ip_service(objects, "grafana", 3000)
                # Review finding: a bare tag can be repointed upstream; a digest cannot.
                self.assertRegex(
                    self.container(objects, "grafana")["image"],
                    r"^grafana/grafana:[\w.-]+@sha256:[0-9a-f]{64}$",
                )

    def test_grafana_admin_password_comes_from_platform_secret(self):
        # Review decision: Grafana must not boot with its built-in admin/admin login.
        for overlay, objects in self.each_overlay():
            with self.subTest(overlay=overlay):
                env = {e["name"]: e for e in self.container(objects, "grafana").get("env", [])}
                self.assertEqual(
                    env["GF_SECURITY_ADMIN_PASSWORD"]["valueFrom"]["secretKeyRef"],
                    {"name": "bigdata-platform-secrets", "key": "grafana-admin-password"},
                )

    def test_superset_secret_key_comes_from_platform_secret(self):
        # Ported from draft #35: the README tells operators to set this Secret key.
        for overlay, objects in self.each_overlay():
            with self.subTest(overlay=overlay):
                container = self.container(objects, "visualization-superset")
                env = {e["name"]: e for e in container.get("env", [])}
                self.assertEqual(
                    env["SUPERSET_SECRET_KEY"]["valueFrom"]["secretKeyRef"],
                    {"name": "bigdata-platform-secrets", "key": "superset-secret-key"},
                )

    def test_prometheus_service_account_exists(self):
        for overlay, objects in self.each_overlay():
            with self.subTest(overlay=overlay):
                account = objects[("Prometheus", "prometheus")]["spec"]["serviceAccountName"]
                self.assertIn(("ServiceAccount", account), objects)

    def test_stream_processor_gets_same_broker_as_ingest(self):
        for overlay, objects in self.each_overlay():
            with self.subTest(overlay=overlay):
                ingest_env = self.container(objects, "kafka-ingest")["env"]
                processor_env = self.container(objects, "python-stream-processor")["env"]
                broker = [e for e in ingest_env if e["name"] == "KAFKA_BROKER"]
                self.assertEqual(len(broker), 1)
                self.assertIn(broker[0], processor_env)

    def test_container_commands_match_dockerfile_entrypoints(self):
        # The two Python workers were ported from draft #35.
        for service, deployment in (
            ("spark_batch_processor", "spark-batch-processor"),
            ("realtime_processor", "realtime-processor"),
            ("python_stream_processor", "python-stream-processor"),
            ("ksqdb_connector", "ksqdb-connector"),
        ):
            dockerfile = (REPOSITORY_ROOT / "services" / service / "Dockerfile").read_text()
            cmd = json.loads(re.search(r"^CMD (.+)$", dockerfile, re.MULTILINE).group(1))
            for overlay, objects in self.each_overlay():
                with self.subTest(overlay=overlay, deployment=deployment):
                    self.assertEqual(self.container(objects, deployment)["command"], cmd)


if __name__ == "__main__":
    unittest.main()
