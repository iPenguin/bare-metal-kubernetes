"""Tests for validate_argo_apps.py: python3 -m unittest discover -s scripts -p 'test_*.py'"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

import validate_argo_apps as v

APPSET = {
    "metadata": {"name": "demo"},
    "spec": {
        "goTemplate": True,
        "generators": [{"list": {"elements": [{"cluster": "prod"}]}}],
        "template": {
            "metadata": {"name": "demo-{{ .cluster }}"},
            "spec": {
                "destination": {"namespace": "demo"},
                "sources": [
                    {"repoURL": "https://charts.example.com", "chart": "demo", "targetRevision": "1.2.3",
                     "helm": {"valueFiles": ["$valuesSrc/argo-apps/apps/demo/values.yaml"],
                              "values": "ip: {{ .ipv4_address }}\n"}},
                    {"repoURL": "https://git.example.com/r.git", "targetRevision": "master", "ref": "valuesSrc"},
                ],
            },
        },
    },
}

GITEA_HTTP = """
apiVersion: v1
kind: Service
metadata:
  name: gitea-http
spec:
  type: LoadBalancer
  ports:
  - name: http
    port: 3000
    targetPort:
---
apiVersion: v1
kind: Service
metadata:
  name: other
spec:
  type: ClusterIP
"""


class SubstTests(unittest.TestCase):
    def test_known_and_placeholder_values(self):
        out = v.subst(
            "{{ .a.b }}-{{.ipv4_address}}-{{ .ipv6_address }}-{{ .secondary_ipv4 }}-{{ .secondary_ipv6 }}",
            {"a": {"b": "x"}},
        )
        self.assertEqual(out, "x-192.0.2.10-2001:db8::10-192.0.2.11-2001:db8::11")

    def test_unknown_key_fails(self):
        with self.assertRaises(v.ValidationError) as ctx:
            v.subst("{{ .other }}", {})
        self.assertIn("other", str(ctx.exception))

    def test_walks_containers_and_keeps_non_strings(self):
        self.assertEqual(v.subst({"k": ["{{ .a }}", 3]}, {"a": "z"}), {"k": ["z", 3]})

    def test_has_template(self):
        self.assertTrue(v.has_template({"a": ["{{- range .x }}"]}))
        self.assertFalse(v.has_template({"a": {}}))


class ParamSetTests(unittest.TestCase):
    def test_list_elements(self):
        self.assertEqual(v.param_sets([{"list": {"elements": [{"a": 1}, {"a": 2}]}}], Path(".")), [{"a": 1}, {"a": 2}])

    def test_git_directories(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "apps/x/prod").mkdir(parents=True)
            (root / "apps/x/file.txt").write_text("")
            sets = v.param_sets([{"git": {"directories": [{"path": "apps/x/*"}]}}], root)
        self.assertEqual(sets, [{"path": {"path": "apps/x/prod", "basename": "prod"}}])

    def test_other_generators_give_one_empty_set(self):
        self.assertEqual(v.param_sets([{"clusters": {}}], Path(".")), [{}])

    def test_matrix_is_cartesian_product_with_plugin_placeholders(self):
        sets = v.param_sets([{
            "matrix": {"generators": [
                {"list": {"elements": [{"host": "traefik"}, {"host": "other"}]}},
                {"plugin": {"configMapRef": {"name": "dig"}}},
            ]},
        }], Path("."))
        self.assertEqual([s["host"] for s in sets], ["traefik", "other"])
        for s in sets:
            self.assertEqual(s["ipv4_address"], "192.0.2.10")
            self.assertEqual(s["secondary_ipv6"], "2001:db8::11")

    def test_unexpandable_matrix_child_fails(self):
        with self.assertRaises(v.ValidationError) as ctx:
            v.param_sets([{
                "matrix": {"generators": [
                    {"scmProvider": {"owner": "homelab"}},
                    {"list": {"elements": [{"a": 1}]}},
                ]},
            }], Path("."))
        self.assertIn("scmProvider", str(ctx.exception))

    def test_matrix_over_cap_fails(self):
        # 13 x 5 = 65, one over MATRIX_CAP.
        gen = {"matrix": {"generators": [
            {"list": {"elements": [{"a": i} for i in range(13)]}},
            {"list": {"elements": [{"b": i} for i in range(5)]}},
        ]}}
        with self.assertRaises(v.ValidationError) as ctx:
            v.param_sets([gen], Path("."))
        self.assertIn(str(v.MATRIX_CAP), str(ctx.exception))
        self.assertIn("SKIPPED_APPSETS", str(ctx.exception))
        at_cap = {"matrix": {"generators": [
            {"list": {"elements": [{"a": i} for i in range(8)]}},
            {"list": {"elements": [{"b": i} for i in range(8)]}},
        ]}}
        self.assertEqual(len(v.param_sets([at_cap], Path("."))), v.MATRIX_CAP)


class AppsetTests(unittest.TestCase):
    def test_expands_template(self):
        (app,) = v.apps_from_appset(APPSET, "x.yaml")
        self.assertEqual((app.name, app.namespace), ("demo-prod", "demo"))
        self.assertIn("192.0.2.10", app.sources[0].helm["values"])
        self.assertEqual(app.sources[1].ref, "valuesSrc")

    def test_typoed_param_fails(self):
        doc = {"metadata": {"name": "x"}, "spec": {"template": {"metadata": {"name": "{{ .clustre }}"}}}}
        with self.assertRaises(v.ValidationError) as ctx:
            v.apps_from_appset(doc, "x.yaml")
        self.assertIn("clustre", str(ctx.exception))

    def test_unrenderable_template_fails(self):
        doc = {"metadata": {"name": "x"}, "spec": {"template": {"metadata": {"name": "{{ .a | lower }}"}}}}
        with self.assertRaises(v.ValidationError):
            v.apps_from_appset(doc, "x.yaml")

    def test_template_patch_needs_skip_entry(self):
        doc = {"metadata": {"name": "new"}, "spec": {"templatePatch": "x", "template": {}}}
        with self.assertRaises(v.ValidationError):
            v.apps_from_appset(doc, "x.yaml")

    def test_skipped_appset_yields_nothing(self):
        doc = {"metadata": {"name": "test-apps"}, "spec": {"templatePatch": "x", "template": {}}}
        self.assertEqual(v.apps_from_appset(doc, "x.yaml"), [])


class HelmTests(unittest.TestCase):
    def app(self):
        return v.apps_from_appset(APPSET, "x.yaml")[0]

    def test_chart_args(self):
        self.assertEqual(v.chart_args(v.Source(repo_url="https://h.example/", chart="c")),
                         ["c", "--repo", "https://h.example/"])
        self.assertEqual(v.chart_args(v.Source(repo_url="registry.example/charts", chart="c")),
                         ["oci://registry.example/charts/c"])

    def test_chart_args_oci_path(self):
        src = v.Source(repo_url="oci://registry.example/charts/c", path=".")
        self.assertTrue(v.is_oci_chart_path(src))
        self.assertEqual(v.chart_args(src), ["oci://registry.example/charts/c"])
        self.assertFalse(v.is_oci_chart_path(v.Source(repo_url="https://git.example/r.git", path=".")))

    def test_command(self):
        app = self.app()
        cmd = v.helm_command(app, app.sources[0], "1.36.6", ["/a.yaml"], ["k=v"])
        self.assertEqual(cmd[:4], ["helm", "template", "demo-prod", "demo"])
        for part in ("--include-crds", "--set-string"):
            self.assertIn(part, cmd)
        self.assertEqual(cmd[cmd.index("--kube-version") + 1], "1.36.6")

    def test_unknown_helm_key_fails(self):
        app = self.app()
        app.sources[0].helm["fileParameters"] = []
        with self.assertRaises(v.ValidationError):
            v.helm_command(app, app.sources[0], "1.36.6", [], [])

    def test_rejects_dash_or_whitespace_tokens(self):
        with self.assertRaises(v.ValidationError):
            v.require_safe_token("chart", "-evil")
        with self.assertRaises(v.ValidationError):
            v.require_safe_token("chart", "foo bar")
        self.assertEqual(v.require_safe_token("chart", "gitea"), "gitea")
        for raw in (
            {"repoURL": "https://ok.example", "chart": "-x", "targetRevision": "1"},
            {"repoURL": "https://ok.example", "chart": "x", "targetRevision": "1 2"},
            {"repoURL": "https://ok.example/evil repo", "chart": "x", "targetRevision": "1"},
        ):
            with self.assertRaises(v.ValidationError):
                v.to_source(raw)

    def test_value_files_resolve_into_repo_and_missing_fails(self):
        app = self.app()
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            with self.assertRaises(v.ValidationError):
                v.value_files(app, app.sources[0], root, root)
            (root / "argo-apps/apps/demo").mkdir(parents=True)
            (root / "argo-apps/apps/demo/values.yaml").write_text("a: 1\n")
            files = v.value_files(app, app.sources[0], root, root)
            self.assertEqual(len(files), 2)
            self.assertTrue(files[0].endswith("argo-apps/apps/demo/values.yaml"))
            self.assertTrue(Path(files[1]).is_relative_to(root))
            self.assertTrue(files[1].endswith("-inline-values.yaml"))
            self.assertIn("ip:", Path(files[1]).read_text())

    def test_value_files_reject_escape_and_absolute(self):
        app = self.app()
        with tempfile.TemporaryDirectory() as t:
            root = Path(t) / "repo"
            root.mkdir()
            (root / "argo-apps/apps/demo").mkdir(parents=True)
            (root / "argo-apps/apps/demo/values.yaml").write_text("a: 1\n")
            outside = Path(t) / "outside.yaml"
            outside.write_text("x: 1\n")
            src = app.sources[0]
            src.helm = {"valueFiles": ["$valuesSrc/../outside.yaml"]}
            with self.assertRaises(v.ValidationError) as ctx:
                v.value_files(app, src, root, root)
            self.assertIn("escapes", str(ctx.exception))
            src.helm = {"valueFiles": [str(outside)]}
            with self.assertRaises(v.ValidationError) as ctx:
                v.value_files(app, src, root, root)
            self.assertRegex(str(ctx.exception), "absolute|escapes")

    def test_rejects_dash_release_name_or_namespace(self):
        app = self.app()
        app.sources[0].helm["releaseName"] = "-evil"
        with self.assertRaises(v.ValidationError) as ctx:
            v.helm_command(app, app.sources[0], "1.36.6", [], [])
        self.assertIn("releaseName", str(ctx.exception))
        app = self.app()
        app.namespace = "-kube"
        with self.assertRaises(v.ValidationError) as ctx:
            v.helm_command(app, app.sources[0], "1.36.6", [], [])
        self.assertIn("namespace", str(ctx.exception))

    def test_inline_values_stay_inside_tmp_even_if_name_has_dotdot(self):
        app = self.app()
        app.name = "../../evil"
        app.sources[0].helm = {"values": "x: 1\n"}
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            files = v.value_files(app, app.sources[0], tmp, tmp)
            self.assertEqual(len(files), 1)
            written = Path(files[0]).resolve()
            self.assertTrue(written.is_relative_to(tmp.resolve()))
            self.assertEqual(written.read_text(), "x: 1\n")


class RenderTests(unittest.TestCase):
    def test_directory_skips_helm_values_files(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "a.yaml").write_text("kind: A\n")
            (d / "values.yaml").write_text("x: 1\n")
            self.assertEqual(v.directory_manifests(d, {(d / "values.yaml").resolve()}), "kind: A\n")
            self.assertEqual(v.directory_manifests(d, {(d / "a.yaml").resolve(), (d / "values.yaml").resolve()}), "")

    def test_directory_without_manifests_fails(self):
        with tempfile.TemporaryDirectory() as t, self.assertRaises(v.ValidationError):
            v.directory_manifests(Path(t), set())

    def test_kustomize_overlay_carries_patches(self):
        src = v.Source(kustomize={"patches": [{"target": {"kind": "Service"}, "patch": "x"}], "namespace": "n"})
        with tempfile.TemporaryDirectory() as t, mock.patch.object(v, "run", return_value="out") as run:
            tmp = Path(t)
            self.assertEqual(v.kustomize_build(tmp / "app", src, tmp, "l"), "out")
            built = Path(run.call_args.args[0][-1])
            doc = (built / "kustomization.yaml").read_text()
        self.assertIn("patches:", doc)
        self.assertIn("namespace: n", doc)

    def test_unknown_kustomize_key_fails(self):
        with self.assertRaises(v.ValidationError):
            v.kustomize_build(Path("."), v.Source(kustomize={"images": []}), Path("."), "l")

    def test_src_path_rejects_escape_and_absolute(self):
        app = v.App(name="demo", namespace="demo", sources=[], origin="x.yaml")
        with tempfile.TemporaryDirectory() as t:
            root = Path(t) / "repo"
            (root / "apps").mkdir(parents=True)
            tmp = Path(t) / "tmp"
            tmp.mkdir()
            app.sources = [v.Source(path="../..")]
            with self.assertRaises(v.ValidationError) as ctx:
                v.render_app(app, root, "1.36.6", tmp)
            self.assertIn("escapes", str(ctx.exception))
            app.sources = [v.Source(path="/etc")]
            with self.assertRaises(v.ValidationError) as ctx:
                v.render_app(app, root, "1.36.6", tmp)
            self.assertRegex(str(ctx.exception), "absolute|escapes")

    def test_gitea_http_empty_targetport_is_patched_and_kept(self):
        out = v.patch_known_invalid("gitea", GITEA_HTTP)
        docs = [d for d in yaml.safe_load_all(out) if d]
        http = next(d for d in docs if d["metadata"]["name"] == "gitea-http")
        self.assertEqual(http["spec"]["type"], "LoadBalancer")
        self.assertEqual(http["spec"]["ports"][0]["targetPort"], 3000)
        self.assertEqual(http["spec"]["ports"][0]["port"], 3000)
        self.assertTrue(any(d["metadata"]["name"] == "other" for d in docs))
        untouched = [d for d in yaml.safe_load_all(v.patch_known_invalid("other-app", GITEA_HTTP)) if d]
        self.assertIsNone(untouched[0]["spec"]["ports"][0]["targetPort"])


class ToolEnvTests(unittest.TestCase):
    def test_env_is_minimal(self):
        os.environ["VALIDATE_ARGO_SENTINEL"] = "1"
        with tempfile.TemporaryDirectory() as t:
            env = v.tool_env(Path(t))
        self.assertNotIn("VALIDATE_ARGO_SENTINEL", env)
        self.assertEqual(set(env), {"PATH", "HOME", "HELM_CACHE_HOME", "HELM_CONFIG_HOME", "HELM_DATA_HOME"})
        self.assertEqual(env["PATH"], os.environ["PATH"])


class KubeconformTests(unittest.TestCase):
    def test_flags(self):
        cache = Path("/tmp/kc-cache")
        strict = v.kubeconform_command("1.36.6", True, cache)
        self.assertIn("-strict", strict)
        self.assertNotIn("-strict", v.kubeconform_command("1.36.6", False))
        self.assertEqual(strict[strict.index("-skip") + 1], ",".join(sorted(v.SKIP_KINDS)))
        self.assertTrue(any(v.CRD_CATALOG_REF in a for a in strict))
        self.assertTrue(any(v.K8S_SCHEMA_REF in a for a in strict))
        self.assertNotIn("default", strict)
        self.assertEqual(strict[strict.index("-cache") + 1], str(cache))

    def test_every_exclusion_has_a_reason(self):
        for table in (v.SKIP_KINDS, v.SKIPPED_APPSETS, v.KNOWN_INVALID):
            self.assertTrue(all(table.values()))
        self.assertEqual(set(v.PATCHERS), set(v.KNOWN_INVALID))

    def test_failed_tool_raises(self):
        with self.assertRaises(v.ValidationError):
            v.run(["false"])


if __name__ == "__main__":
    unittest.main()

class ApproverServiceTests(unittest.TestCase):
    def test_clusterip_or_default_is_ok(self):
        text = """
apiVersion: v1
kind: Service
metadata:
  name: renovate-reviewer
  namespace: renovate-approver
spec:
  type: ClusterIP
---
apiVersion: v1
kind: Service
metadata:
  name: implied
  namespace: renovate-approver
spec: {}
"""
        v.check_approver_services(text, "demo")

    def test_other_namespaces_are_ignored(self):
        text = """
apiVersion: v1
kind: Service
metadata:
  name: gitea-http
  namespace: gitea
spec:
  type: LoadBalancer
"""
        v.check_approver_services(text, "demo")

    def test_nodeport_in_approver_ns_fails(self):
        text = """
apiVersion: v1
kind: Service
metadata:
  name: renovate-reviewer
  namespace: renovate-approver
spec:
  type: NodePort
"""
        with self.assertRaises(v.ValidationError) as ctx:
            v.check_approver_services(text, "demo")
        self.assertIn("ClusterIP", str(ctx.exception))
        self.assertIn("NodePort", str(ctx.exception))

class IngressClassTests(unittest.TestCase):
    def test_traefik_class_is_ok(self):
        text = """
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: dashy
  namespace: dashy
spec:
  ingressClassName: traefik
  rules:
    - host: dashy.clt.milco.casa
"""
        v.check_ingress_class(text, "demo")

    def test_other_kinds_and_empty_docs_are_ignored(self):
        text = """
apiVersion: v1
kind: Service
metadata:
  name: dashy
spec:
  type: ClusterIP
---
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: oauth2-proxy
spec:
  ingressClassName: traefik
"""
        v.check_ingress_class(text, "demo")

    def test_missing_class_fails(self):
        text = """
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: dashy
  namespace: dashy
spec:
  rules:
    - host: dashy.clt.milco.casa
"""
        with self.assertRaises(v.ValidationError) as ctx:
            v.check_ingress_class(text, "demo")
        self.assertIn("traefik", str(ctx.exception))
        self.assertIn("dashy/dashy", str(ctx.exception))

    def test_empty_class_fails(self):
        text = """
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: unclassed
spec:
  ingressClassName: ""
"""
        with self.assertRaises(v.ValidationError) as ctx:
            v.check_ingress_class(text, "demo")
        self.assertIn("unclassed", str(ctx.exception))
        self.assertIn("traefik", str(ctx.exception))

    def test_non_traefik_class_fails(self):
        text = """
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: dashy
  namespace: dashy
spec:
  ingressClassName: cilium
"""
        with self.assertRaises(v.ValidationError) as ctx:
            v.check_ingress_class(text, "demo")
        self.assertIn("traefik", str(ctx.exception))
        self.assertIn("cilium", str(ctx.exception))
        self.assertIn("dashy/dashy", str(ctx.exception))

    def test_exception_pair_allows_other_class(self):
        text = """
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: special
  namespace: tools
spec:
  ingressClassName: cilium
"""
        v.check_ingress_class(text, "demo", frozenset({"tools/special"}))

    def test_exception_does_not_match_name_alone(self):
        text = """
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: special
  namespace: other
spec:
  ingressClassName: cilium
"""
        with self.assertRaises(v.ValidationError):
            v.check_ingress_class(text, "demo", frozenset({"tools/special"}))

    def test_exception_list_matches_policy(self):
        path = v.ROOT / "argo-apps/apps/utils/ingress-class-policy.yaml"
        docs = [d for d in yaml.safe_load_all(path.read_text()) if isinstance(d, dict)]
        policy = next(d for d in docs if d.get("kind") == "ValidatingAdmissionPolicy")
        self.assertEqual(v.INGRESS_CLASS_EXCEPTIONS, v.policy_exception_list(policy))
        v.check_ingress_class_policy(path.read_text(), "policy")


class SealedSecretTests(unittest.TestCase):
    TEXT = """
apiVersion: bitnami.com/v1alpha1
kind: SealedSecret
metadata:
  name: demo
  namespace: demo
spec:
  encryptedData:
    token: AgBy8hCi
"""

    def test_sealed_secret_without_creation_timestamp_fails(self):
        with self.assertRaises(v.ValidationError) as ctx:
            v.check_no_sealed_secret(self.TEXT, "demo")
        self.assertIn("ExternalSecret", str(ctx.exception))
        self.assertIn("demo/demo", str(ctx.exception))

    def test_check_rejects_sealed_secret(self):
        rendered = v.Rendered("demo", self.TEXT, True)
        with tempfile.TemporaryDirectory() as t:
            with self.assertRaises(v.ValidationError) as ctx:
                v.check(rendered, "1.36.6", Path(t))
        self.assertIn("ExternalSecret", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
