"""Tests for validate_argo_apps.py: python3 -m unittest discover -s scripts -p 'test_*.py'"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


class SubstTests(unittest.TestCase):
    def test_known_and_placeholder_values(self):
        out = v.subst("{{ .a.b }}-{{.ipv4_address}}-{{ .ipv6_address }}-{{ .other }}", {"a": {"b": "x"}})
        self.assertEqual(out, "x-192.0.2.10-2001:db8::10-placeholder")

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


class AppsetTests(unittest.TestCase):
    def test_expands_template(self):
        (app,) = v.apps_from_appset(APPSET, "x.yaml")
        self.assertEqual((app.name, app.namespace), ("demo-prod", "demo"))
        self.assertIn("192.0.2.10", app.sources[0].helm["values"])
        self.assertEqual(app.sources[1].ref, "valuesSrc")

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
        self.assertTrue(files[1].endswith("demo-prod-inline-values.yaml"))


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

    def test_known_invalid_resource_is_dropped(self):
        text = "kind: Service\nmetadata:\n  name: gitea-http\n---\nkind: Service\nmetadata:\n  name: other\n"
        out = v.drop_known_invalid("gitea", text)
        self.assertNotIn("gitea-http", out)
        self.assertIn("other", out)
        self.assertIn("gitea-http", v.drop_known_invalid("other-app", text))


class KubeconformTests(unittest.TestCase):
    def test_flags(self):
        strict = v.kubeconform_command("1.36.6", True)
        self.assertIn("-strict", strict)
        self.assertNotIn("-strict", v.kubeconform_command("1.36.6", False))
        self.assertEqual(strict[strict.index("-skip") + 1], ",".join(sorted(v.SKIP_KINDS)))
        self.assertTrue(any(v.CRD_CATALOG_REF in a for a in strict))

    def test_every_exclusion_has_a_reason(self):
        for table in (v.SKIP_KINDS, v.SKIPPED_APPSETS, v.KNOWN_INVALID):
            self.assertTrue(all(table.values()))

    def test_failed_tool_raises(self):
        with self.assertRaises(v.ValidationError):
            v.run(["false"])


if __name__ == "__main__":
    unittest.main()
