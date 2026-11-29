#!/usr/bin/env python3
"""Render every Argo CD app under argo-apps/ and check the manifests with kubeconform.

What is checked, the way Argo CD builds it:
- argo-apps/appsets and argo-apps/bootstrap: `kustomize build`, then kubeconform.
- each app of each ApplicationSet in argo-apps/appsets: every source is rendered
  (`helm template` for chart sources, `kustomize build` for path sources with a
  kustomization, plain files otherwise) and the result is checked.

Schemas: Kubernetes core from kubeconform's default catalog at the cluster version
(hosts/group_vars/all/versions.yaml), CRDs from the datreeio CRDs-catalog pinned to
CRD_CATALOG_REF. A kind with no schema fails unless it is listed in SKIP_KINDS.
Third-party chart output is checked without -strict (unknown fields are the chart's
business); repo-owned manifests and the appsets are checked with -strict.

Go-template parameters in an ApplicationSet are filled from `list` and `git`
directory generators; any other parameter gets a documentation-range placeholder
(IPv4 192.0.2.10, IPv6 2001:db8::10, otherwise `placeholder`). An ApplicationSet
that needs more than that must be named in SKIPPED_APPSETS with a reason; its own
manifest is still schema-checked through the appsets build.

Needs on PATH: helm, kustomize, kubeconform. Chart and schema downloads use the
network. Stdlib and PyYAML only.
"""
from __future__ import annotations

import argparse
import copy
import glob
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
APPSETS = "argo-apps/appsets"
BOOTSTRAP = "argo-apps/bootstrap"
VERSIONS_FILE = "hosts/group_vars/all/versions.yaml"

# datreeio/CRDs-catalog commit. Pinned by hand (a moving catalog would fail
# unrelated PRs); bump it when a CRD schema is missing or stale.
CRD_CATALOG_REF = "b50f3fbc45169a14b6d2d3f767b32fd96ef4a3fa"  # pragma: allowlist secret
CRD_SCHEMA = (
    "https://raw.githubusercontent.com/datreeio/CRDs-catalog/"
    + CRD_CATALOG_REF
    + "/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
)

# Kinds that have no schema in either catalog. Each needs a reason.
SKIP_KINDS: dict[str, str] = {
    "CustomResourceDefinition": "no apiextensions.k8s.io schema in either catalog; chart-owned CRD bodies",
    "SealedSecret": "catalog schema rejects the `creationTimestamp: null` that kubeseal writes; payload is encrypted",  # pragma: allowlist secret
}

# Individual rendered resources dropped before validation: (app, kind, name) -> reason.
KNOWN_INVALID: dict[tuple[str, str, str], str] = {
    ("gitea", "Service", "gitea-http"): "gitea chart 12.7.0 renders an empty targetPort on this Service",
}

# ApplicationSets that cannot be rendered offline. Each needs a reason.
SKIPPED_APPSETS: dict[str, str] = {
    "test-apps": "sources come from other repos' deploy/homelab.yaml through templatePatch",
}

HELM_KEYS = {"releaseName", "valueFiles", "values", "valuesObject", "parameters", "skipCrds"}
KUSTOMIZE_KEYS = {"patches", "namespace"}
KUSTOMIZATION_NAMES = ("kustomization.yaml", "kustomization.yml", "Kustomization")
SIMPLE_TEMPLATE = re.compile(r"\{\{-?\s*\.([A-Za-z0-9_.]+)\s*-?\}\}")
ANY_TEMPLATE = re.compile(r"\{\{|\}\}")
TRANSIENT = re.compile(r"EOF|timeout|timed out|connection|429|50[234]|temporary|TLS", re.I)


class ValidationError(Exception):
    """A problem with the repo's manifests or with how they are described."""


@dataclass
class Source:
    repo_url: str = ""
    path: str = ""
    chart: str = ""
    revision: str = ""
    ref: str = ""
    helm: dict = field(default_factory=dict)
    kustomize: dict = field(default_factory=dict)


@dataclass
class App:
    name: str
    namespace: str
    sources: list[Source]
    origin: str


@dataclass
class Rendered:
    label: str
    text: str
    strict: bool


# ---------- ApplicationSet expansion ----------

def placeholder(name: str) -> str:
    low = name.lower()
    if "ipv4" in low:
        return "192.0.2.10"
    if "ipv6" in low:
        return "2001:db8::10"
    return "placeholder"


def lookup(params: dict, dotted: str) -> object | None:
    cur: object = params
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def subst(obj: object, params: dict) -> object:
    """Fill {{ .name }} in every string; unknown names get a placeholder."""
    if isinstance(obj, str):
        def one(m: re.Match) -> str:
            value = lookup(params, m.group(1))
            return str(value) if value is not None else placeholder(m.group(1))
        return SIMPLE_TEMPLATE.sub(one, obj)
    if isinstance(obj, list):
        return [subst(x, params) for x in obj]
    if isinstance(obj, dict):
        return {k: subst(v, params) for k, v in obj.items()}
    return obj


def has_template(obj: object) -> bool:
    """True when a string still holds template syntax after substitution."""
    if isinstance(obj, str):
        return bool(ANY_TEMPLATE.search(obj))
    if isinstance(obj, list):
        return any(has_template(x) for x in obj)
    if isinstance(obj, dict):
        return any(has_template(v) for v in obj.values())
    return False


def param_sets(generators: list[dict], root: Path) -> list[dict]:
    """Parameter sets from list and git-directory generators; otherwise one empty set."""
    sets: list[dict] = []
    for gen in generators or []:
        if "list" in gen:
            sets += [dict(e) for e in gen["list"].get("elements") or []]
        elif "git" in gen and gen["git"].get("directories"):
            for d in gen["git"]["directories"]:
                if d.get("exclude"):
                    continue
                for match in sorted(glob.glob(str(root / d["path"]))):
                    p = Path(match)
                    if p.is_dir():
                        sets.append({"path": {"path": str(p.relative_to(root)), "basename": p.name}})
    return sets or [{}]


def to_source(raw: dict) -> Source:
    return Source(
        repo_url=raw.get("repoURL", ""),
        path=raw.get("path", ""),
        chart=raw.get("chart", ""),
        revision=str(raw.get("targetRevision", "")),
        ref=raw.get("ref", ""),
        helm=raw.get("helm") or {},
        kustomize=raw.get("kustomize") or {},
    )


def apps_from_appset(doc: dict, origin: str, root: Path = ROOT) -> list[App]:
    spec = doc.get("spec") or {}
    name = (doc.get("metadata") or {}).get("name", "?")
    if name in SKIPPED_APPSETS:
        return []
    template = spec.get("template") or {}
    if spec.get("templatePatch"):
        raise ValidationError(f"{origin}: templatePatch needs an entry in SKIPPED_APPSETS")
    apps: list[App] = []
    for params in param_sets(spec.get("generators") or [], root):
        tpl = subst(copy.deepcopy(template), params)
        t_spec = tpl.get("spec") or {}
        raw_sources = t_spec.get("sources") or ([t_spec["source"]] if t_spec.get("source") else [])
        if has_template(tpl):
            raise ValidationError(f"{origin}: template uses more than {{{{ .name }}}} substitution")
        apps.append(App(
            name=str((tpl.get("metadata") or {}).get("name") or name),
            namespace=str((t_spec.get("destination") or {}).get("namespace") or "default"),
            sources=[to_source(s) for s in raw_sources],
            origin=origin,
        ))
    return apps


# ---------- running tools ----------

def run(cmd: list[str], *, stdin: str | None = None, cwd: Path | None = None,
        env: dict | None = None, retries: int = 0) -> str:
    """Run a tool; return stdout. Retries transient network failures."""
    for attempt in range(retries + 1):
        proc = subprocess.run(
            cmd, input=stdin, capture_output=True, text=True, cwd=cwd, env=env, timeout=600, check=False,
        )
        if proc.returncode == 0:
            return proc.stdout
        err = (proc.stderr + proc.stdout).strip()
        if attempt < retries and TRANSIENT.search(err):
            time.sleep(2 * (attempt + 1))
            continue
        raise ValidationError(f"{cmd[0]} failed:\n{err[-3000:]}")
    raise AssertionError("unreachable")


def cluster_version(root: Path = ROOT) -> str:
    data = yaml.safe_load((root / VERSIONS_FILE).read_text())
    return str(data["kubernetes_version"])


# ---------- rendering ----------

def chart_args(src: Source) -> list[str]:
    """`helm template` chart arguments: OCI for a registry without a scheme, else --repo."""
    if src.repo_url.startswith(("http://", "https://")):
        return [src.chart, "--repo", src.repo_url]
    if src.repo_url.startswith("oci://"):
        return [f"{src.repo_url.rstrip('/')}/{src.chart}"]
    return [f"oci://{src.repo_url.rstrip('/')}/{src.chart}"]


def helm_command(app: App, src: Source, kube_version: str, files: list[str], sets: list[str]) -> list[str]:
    unknown = set(src.helm) - HELM_KEYS
    if unknown:
        raise ValidationError(f"{app.origin}: {app.name}: unsupported helm keys {sorted(unknown)}")
    cmd = ["helm", "template", str(src.helm.get("releaseName") or app.name), *chart_args(src),
           "--version", src.revision, "--namespace", app.namespace,
           "--kube-version", kube_version]
    if not src.helm.get("skipCrds"):
        cmd.append("--include-crds")
    for f in files:
        cmd += ["-f", f]
    for s in sets:
        cmd += ["--set-string", s]
    return cmd


def value_files(app: App, src: Source, root: Path, tmp: Path) -> list[str]:
    files: list[str] = []
    for vf in src.helm.get("valueFiles") or []:
        if vf.startswith("$"):
            rel = vf.split("/", 1)[1] if "/" in vf else ""
            path = root / rel
        else:
            path = root / src.path / vf
        if not path.is_file():
            raise ValidationError(f"{app.origin}: {app.name}: value file {vf} not found in the repo")
        files.append(str(path))
    inline = src.helm.get("values")
    if src.helm.get("valuesObject"):
        inline = yaml.safe_dump(src.helm["valuesObject"])
    if inline:
        f = tmp / f"{app.name}-inline-values.yaml"
        f.write_text(inline)
        files.append(str(f))
    return files


def has_kustomization(path: Path) -> bool:
    return any((path / n).is_file() for n in KUSTOMIZATION_NAMES)


def kustomize_build(path: Path, src: Source | None, tmp: Path, label: str) -> str:
    extra = src.kustomize if src else {}
    unknown = set(extra) - KUSTOMIZE_KEYS
    if unknown:
        raise ValidationError(f"{label}: unsupported kustomize keys {sorted(unknown)}")
    target = path
    if extra:
        # Argo applies `kustomize.patches` / `namespace` on top of the app directory.
        overlay = Path(tempfile.mkdtemp(dir=tmp))
        doc: dict = {"apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
                     "resources": [os.path.relpath(path, overlay)]}
        if extra.get("patches"):
            doc["patches"] = extra["patches"]
        if extra.get("namespace"):
            doc["namespace"] = extra["namespace"]
        (overlay / "kustomization.yaml").write_text(yaml.safe_dump(doc))
        target = overlay
    return run(["kustomize", "build", str(target)])


def directory_manifests(path: Path, exclude: set[Path]) -> str:
    """Plain-directory source: every manifest file, except files the app uses as helm values."""
    found = sorted(p for p in path.iterdir() if p.suffix in (".yaml", ".yml", ".json") and p.is_file())
    if not found:
        raise ValidationError(f"{path}: no manifests")
    files = [p for p in found if p.resolve() not in exclude]
    return "\n---\n".join(f.read_text() for f in files)


def drop_known_invalid(app: str, text: str) -> str:
    keep: list[str] = []
    for chunk in re.split(r"^---[ \t]*$", text, flags=re.M):
        try:
            doc = yaml.safe_load(chunk)
        except yaml.YAMLError:
            doc = None
        if isinstance(doc, dict):
            key = (app, str(doc.get("kind")), str((doc.get("metadata") or {}).get("name")))
            if key in KNOWN_INVALID:
                continue
        keep.append(chunk)
    return "\n---\n".join(keep)


def render_app(app: App, root: Path, kube_version: str, tmp: Path) -> list[Rendered]:
    out: list[Rendered] = []
    values = {Path(f).resolve() for s in app.sources for f in value_files(app, s, root, tmp)}
    for src in app.sources:
        if src.chart:
            files = value_files(app, src, root, tmp)
            sets = [f"{p['name']}={p['value']}" for p in src.helm.get("parameters") or []]
            cmd = helm_command(app, src, kube_version, files, sets)
            env = dict(os.environ, HELM_CACHE_HOME=str(tmp / "helm-cache"),
                       HELM_CONFIG_HOME=str(tmp / "helm-config"), HELM_DATA_HOME=str(tmp / "helm-data"))
            text = drop_known_invalid(app.name, run(cmd, env=env, retries=2))
            out.append(Rendered(f"{app.name}: chart {src.chart} {src.revision}", text, strict=False))
        elif src.path:
            path = root / src.path
            if not path.is_dir():
                raise ValidationError(f"{app.origin}: {app.name}: path {src.path} not found")
            label = f"{app.name}: {src.path}"
            if has_kustomization(path):
                text = kustomize_build(path, src, tmp, label)
            else:
                text = directory_manifests(path, values)
                if not text:
                    continue  # the directory only holds this app's helm values
            out.append(Rendered(label, text, strict=True))
        elif not src.ref:
            raise ValidationError(f"{app.origin}: {app.name}: source has no chart, path or ref")
    return out


def kubeconform_command(kube_version: str, strict: bool) -> list[str]:
    cmd = ["kubeconform", "-summary", "-kubernetes-version", kube_version,
           "-schema-location", "default", "-schema-location", CRD_SCHEMA]
    if strict:
        cmd.append("-strict")
    if SKIP_KINDS:
        cmd += ["-skip", ",".join(sorted(SKIP_KINDS))]
    return [*cmd, "-"]


def check(rendered: Rendered, kube_version: str) -> str:
    out = run(kubeconform_command(kube_version, rendered.strict), stdin=rendered.text)
    return out.strip().splitlines()[-1] if out.strip() else "no output"


# ---------- main ----------

def load_appsets(root: Path) -> list[tuple[str, dict]]:
    docs: list[tuple[str, dict]] = []
    for f in sorted((root / APPSETS).glob("*.yaml")):
        if f.name == "kustomization.yaml":
            continue
        for doc in yaml.safe_load_all(f.read_text()):
            if isinstance(doc, dict) and doc.get("kind") == "ApplicationSet":
                docs.append((f"{APPSETS}/{f.name}", doc))
    return docs


def jobs(root: Path, kube_version: str, tmp: Path, only: str | None):
    """Yield (name, callable returning [(label, summary)])."""
    for rel in (APPSETS, BOOTSTRAP):
        if only and only != rel:
            continue
        yield rel, lambda rel=rel: [(rel, check(
            Rendered(rel, kustomize_build(root / rel, None, tmp, rel), True), kube_version))]
    for origin, doc in load_appsets(root):
        name = doc["metadata"]["name"]
        if name in SKIPPED_APPSETS:
            if not only:
                print(f"skip {name}: {SKIPPED_APPSETS[name]}")
            continue
        for app in apps_from_appset(doc, origin, root):
            if only and only != app.name:
                continue
            yield app.name, lambda app=app: [
                (r.label, check(r, kube_version)) for r in render_app(app, root, kube_version, tmp)
            ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--only", help="check one app, or argo-apps/appsets or argo-apps/bootstrap")
    ap.add_argument("--list", action="store_true", help="list what would be checked")
    args = ap.parse_args(argv)
    kube_version = cluster_version()
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as t:
        for name, job in jobs(ROOT, kube_version, Path(t), args.only):
            if args.list:
                print(name)
                continue
            try:
                for label, summary in job():
                    print(f"ok   {label}: {summary}")
            except ValidationError as exc:
                failures.append(name)
                print(f"FAIL {name}: {exc}", file=sys.stderr)
    if failures:
        print(f"\n{len(failures)} failed: {', '.join(failures)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
