import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from decimal import Decimal

from millibyte.cli import main
from millibyte.core import check_text, human_bytes, iter_files, parse_compose_bytes, parse_k8s_quantity
from millibyte.yamlite import load_documents

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def dep(resources, name="app", field="containers"):
    return f"""apiVersion: apps/v1
kind: Deployment
spec:
  template:
    spec:
      {field}:
        - name: {name}
          resources:
{resources}
"""


def rules(findings):
    return [f.rule for f in findings]


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class QuantityTests(unittest.TestCase):
    def test_milli_is_thousandth(self):
        self.assertEqual(parse_k8s_quantity("512m"), Decimal("0.512"))

    def test_binary_and_decimal_suffixes(self):
        self.assertEqual(parse_k8s_quantity("1Mi"), Decimal(1024 ** 2))
        self.assertEqual(parse_k8s_quantity("1M"), Decimal(10 ** 6))
        self.assertEqual(parse_k8s_quantity("2Gi"), Decimal(2 * 1024 ** 3))
        self.assertEqual(parse_k8s_quantity("100m"), Decimal("0.1"))

    def test_exponent_and_fraction(self):
        self.assertEqual(parse_k8s_quantity("1e3"), Decimal(1000))
        self.assertEqual(parse_k8s_quantity("1.5Gi"), Decimal("1.5") * 1024 ** 3)
        self.assertEqual(parse_k8s_quantity(".5"), Decimal("0.5"))

    def test_invalid_quantities(self):
        for bad in ("512MiB", "512MB", "512mi", "abc", "1KiB", "", "12 m"):
            self.assertIsNone(parse_k8s_quantity(bad), bad)

    def test_compose_units_are_binary_and_case_insensitive(self):
        self.assertEqual(parse_compose_bytes("512m")[0], Decimal(512 * 1024 ** 2))
        self.assertEqual(parse_compose_bytes("1G")[0], Decimal(1024 ** 3))
        self.assertEqual(parse_compose_bytes("2kb")[0], Decimal(2048))
        self.assertEqual(parse_compose_bytes("4096")[0], Decimal(4096))
        self.assertIsNone(parse_compose_bytes("2Gi")[0])

    def test_human_bytes(self):
        self.assertEqual(human_bytes(Decimal("0.512")), "0.512 bytes")
        self.assertEqual(human_bytes(Decimal(512 * 1024 ** 2)), "512 MiB")
        self.assertEqual(human_bytes(Decimal(256)), "256 bytes")


class KubernetesTests(unittest.TestCase):
    def test_millibyte_limit(self):
        f, kind = check_text(dep("            limits:\n              memory: 512m"))
        self.assertEqual(kind, "k8s")
        self.assertEqual(rules(f), ["millibyte"])
        self.assertEqual(f[0].severity, "error")
        self.assertIn("0.512 bytes", f[0].message)
        self.assertIn("512Mi", f[0].message)
        self.assertEqual(f[0].line, 10)

    def test_quoted_millibyte(self):
        f, _ = check_text(dep('            limits:\n              memory: "256m"'))
        self.assertEqual(rules(f), ["millibyte"])

    def test_correct_units_are_clean(self):
        f, _ = check_text(dep("            requests:\n              memory: 128Mi\n              cpu: 100m\n"
                              "            limits:\n              memory: 1Gi\n              cpu: 500m"))
        self.assertEqual(f, [])

    def test_cpu_millicores_not_flagged(self):
        f, _ = check_text(dep("            limits:\n              cpu: 2000m"))
        self.assertEqual(f, [])

    def test_init_container_label(self):
        f, _ = check_text(dep("            limits:\n              memory: 64m", name="migrate", field="initContainers"))
        self.assertEqual(rules(f), ["millibyte"])
        self.assertIn("initContainer 'migrate'", f[0].message)

    def test_flow_style_resources(self):
        text = """kind: Pod
spec:
  containers:
    - name: side
      resources: {limits: {memory: 256m, cpu: "1"}}
"""
        f, _ = check_text(text)
        self.assertEqual(rules(f), ["millibyte"])

    def test_request_over_limit_caused_by_millibyte(self):
        f, _ = check_text(dep("            requests:\n              memory: 128Mi\n"
                              "            limits:\n              memory: 512m"))
        self.assertEqual(sorted(rules(f)), ["millibyte", "request-over-limit"])

    def test_request_over_limit_plain(self):
        f, _ = check_text(dep("            requests:\n              memory: 2Gi\n"
                              "            limits:\n              memory: 1Gi"))
        self.assertEqual(rules(f), ["request-over-limit"])

    def test_bare_number_is_bytes(self):
        f, _ = check_text(dep("            limits:\n              memory: 512"))
        self.assertEqual(rules(f), ["tiny-bytes"])
        self.assertEqual(f[0].severity, "warn")
        self.assertIn("bare number is bytes", f[0].message)

    def test_micro_suffix(self):
        f, _ = check_text(dep("            limits:\n              memory: 512u"))
        self.assertEqual(rules(f), ["tiny-suffix"])

    def test_invalid_suffix(self):
        f, _ = check_text(dep("            limits:\n              memory: 512MiB"))
        self.assertEqual(rules(f), ["invalid-quantity"])

    def test_negative(self):
        f, _ = check_text(dep("            limits:\n              memory: -5Mi"))
        self.assertEqual(rules(f), ["negative"])

    def test_huge_cpu(self):
        f, _ = check_text(dep("            requests:\n              cpu: 250"))
        self.assertEqual(rules(f), ["huge-cpu"])
        self.assertIn("250m", f[0].message)

    def test_ephemeral_storage_millibyte(self):
        f, _ = check_text(dep("            limits:\n              ephemeral-storage: 2m"))
        self.assertEqual(rules(f), ["millibyte"])

    def test_gpu_counts_ignored(self):
        f, _ = check_text(dep('            limits:\n              nvidia.com/gpu: 1'))
        self.assertEqual(f, [])

    def test_pvc_storage(self):
        text = """kind: PersistentVolumeClaim
spec:
  resources:
    requests:
      storage: 10m
"""
        f, _ = check_text(text)
        self.assertEqual(rules(f), ["millibyte"])

    def test_resource_quota(self):
        text = """kind: ResourceQuota
spec:
  hard:
    requests.memory: 8m
    pods: "10"
"""
        f, _ = check_text(text)
        self.assertEqual(rules(f), ["millibyte"])
        self.assertIn("ResourceQuota.hard.memory", f[0].message)

    def test_limit_range(self):
        text = """kind: LimitRange
spec:
  limits:
    - type: Container
      default:
        memory: 512m
      defaultRequest:
        memory: 256Mi
"""
        f, _ = check_text(text)
        self.assertEqual(sorted(rules(f)), ["millibyte", "request-over-limit"])

    def test_cronjob_nesting(self):
        text = """kind: CronJob
spec:
  jobTemplate:
    spec:
      template:
        spec:
          containers:
            - name: backup
              resources:
                limits:
                  memory: 100m
"""
        f, _ = check_text(text)
        self.assertEqual(rules(f), ["millibyte"])
        self.assertIn("container 'backup'", f[0].message)

    def test_helm_template_values_skipped(self):
        f, _ = check_text(dep("            limits:\n              memory: {{ .Values.memory }}"))
        self.assertEqual(f, [])

    def test_anchor_merge(self):
        text = """kind: Pod
spec:
  containers:
    - name: a
      resources:
        limits: &lim
          memory: 300m
    - name: b
      resources:
        limits:
          <<: *lim
"""
        f, _ = check_text(text)
        self.assertEqual(rules(f), ["millibyte", "millibyte"])

    def test_json_manifest(self):
        text = json.dumps({"kind": "Pod", "spec": {"containers": [
            {"name": "w", "resources": {"limits": {"memory": "1m"}}}]}})
        f, kind = check_text(text, "pod.json")
        self.assertEqual(rules(f), ["millibyte"])

    def test_json_line_number(self):
        with open(os.path.join(ROOT, "examples", "pod.json")) as fh:
            f, _ = check_text(fh.read(), "pod.json")
        self.assertEqual(f[0].line, 10)

    def test_invalid_json(self):
        f, _ = check_text("{not json", "x.json")
        self.assertEqual(rules(f), ["parse-error"])

    def test_block_scalar_not_parsed_as_resources(self):
        text = """kind: ConfigMap
data:
  script: |
    resources:
      limits:
        memory: 512m
"""
        f, _ = check_text(text)
        self.assertEqual(f, [])


class ComposeTests(unittest.TestCase):
    def test_compose_m_means_megabytes(self):
        f, kind = check_text("services:\n  web:\n    mem_limit: 512m\n", "docker-compose.yml")
        self.assertEqual(kind, "compose")
        self.assertEqual(f, [])

    def test_compose_k8s_unit(self):
        f, _ = check_text("services:\n  db:\n    deploy:\n      resources:\n        limits:\n          memory: 2Gi\n")
        self.assertEqual(rules(f), ["compose-k8s-unit"])
        self.assertIn("2g", f[0].message)

    def test_compose_reservation_over_limit(self):
        f, _ = check_text("services:\n  web:\n    mem_limit: 512m\n    mem_reservation: 1g\n")
        self.assertEqual(rules(f), ["request-over-limit"])

    def test_compose_bare_bytes(self):
        f, _ = check_text("services:\n  cache:\n    mem_limit: 256\n")
        self.assertEqual(rules(f), ["tiny-bytes"])

    def test_compose_shm_default_not_tiny_rule_for_units(self):
        f, _ = check_text("services:\n  db:\n    shm_size: 64mb\n")
        self.assertEqual(f, [])

    def test_mixed_documents_detected_separately(self):
        text = dep("            limits:\n              memory: 512m") + "---\nservices:\n  a:\n    mem_limit: 512m\n"
        f, kind = check_text(text)
        self.assertEqual(kind, "compose+k8s")
        self.assertEqual(rules(f), ["millibyte"])

    def test_forced_format(self):
        text = "services:\n  a:\n    mem_limit: 512m\n"
        f, kind = check_text(text, fmt="k8s")
        self.assertEqual(kind, "k8s")
        self.assertEqual(f, [])


class CliTests(unittest.TestCase):
    def ex(self, name):
        return os.path.join(ROOT, "examples", name)

    def test_example_deployment_exit_1(self):
        code, out, _ = run([self.ex("deployment.yaml")])
        self.assertEqual(code, 1)
        self.assertIn("millibyte", out)
        self.assertIn("4 error, 1 warn", out)

    def test_json_output(self):
        code, out, _ = run([self.ex("compose.yaml"), "--json"])
        data = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(data["counts"], {"error": 2, "warn": 1})

    def test_fail_on_warn(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.yaml")
            with open(p, "w") as fh:
                fh.write(dep("            limits:\n              memory: 512"))
            self.assertEqual(run([p])[0], 0)
            self.assertEqual(run([p, "--fail-on", "warn"])[0], 1)

    def test_fail_on_none(self):
        self.assertEqual(run([self.ex("deployment.yaml"), "--fail-on", "none"])[0], 0)

    def test_ignore_rule(self):
        code, out, _ = run([self.ex("pod.json"), "--ignore", "millibyte"])
        self.assertEqual(code, 0)
        self.assertIn("0 error", out)

    def test_directory_walk(self):
        files = iter_files([os.path.join(ROOT, "examples")])
        self.assertEqual(len(files), 4)
        code, out, _ = run([os.path.join(ROOT, "examples")])
        self.assertEqual(code, 1)
        self.assertIn("4 files", out)

    def test_missing_file(self):
        code, _, err = run(["/nonexistent/millibyte.yaml"])
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)

    def test_module_entrypoint(self):
        proc = subprocess.run([sys.executable, "-m", "millibyte", self.ex("pod.json")],
                              cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("millibyte", proc.stdout)

    def test_tiny_threshold_option(self):
        code, out, _ = run([self.ex("compose.yaml"), "--tiny", "1", "--json"])
        data = json.loads(out)
        self.assertNotIn("tiny-bytes", [f["rule"] for f in data["findings"]])


class ParserTests(unittest.TestCase):
    def test_comments_and_quotes(self):
        docs = load_documents('a: "x # not comment" # comment\nb: \'y\'\n')
        self.assertEqual(docs[0].value["a"].value, "x # not comment")
        self.assertEqual(docs[0].value["b"].value, "y")

    def test_multiline_flow(self):
        docs = load_documents("r: {limits: {\n  memory: 5m,\n  cpu: 1}}\n")
        self.assertEqual(docs[0].value["r"].value["limits"].value["memory"].value, "5m")


if __name__ == "__main__":
    unittest.main()
