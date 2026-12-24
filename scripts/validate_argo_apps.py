#!/usr/bin/env python3
"""Render every Argo CD app under argo-apps/ and check the manifests with kubeconform.

What is checked, the way Argo CD builds it:
- argo-apps/appsets and argo-apps/bootstrap: `kustomize build`, then kubeconform.
- each app of each ApplicationSet in argo-apps/appsets: every source is rendered
  (`helm template` for chart sources, `kustomize build` for path sources with a
  kustomization, plain files otherwise) and the result is checked.

Schemas: Kubernetes core from yannh/kubernetes-json-schema and CRDs from
datreeio/CRDs-catalog, each pinned by commit (K8S_SCHEMA_REF, CRD_CATALOG_REF).
A kind with no schema fails unless it is listed in SKIP_KINDS. Third-party chart
output is checked without -strict (unknown fields are the chart's business);
repo-owned manifests and the appsets are checked with -strict.

Go-template parameters come from list, git-directory and plugin generators (a
matrix of those is the cartesian product, capped at MATRIX_CAP). Missing dig-plugin keys
(ipv4_address, ipv6_address, secondary_ipv4, secondary_ipv6) get documentation-
range placeholders; any other missing key fails, matching missingkey=error.
An ApplicationSet that needs more than that must be named in SKIPPED_APPSETS
with a reason; its own manifest is still schema-checked through the appsets build.

Needs on PATH: helm, kustomize, kubeconform. Chart and schema downloads use the
network. Stdlib and PyYAML only.
"""
from __future__ import annotations

import argparse
import ast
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

# Catalog commits, bumped by hand when a schema is missing or stale. A moving
# catalog would fail unrelated PRs, so these are not Renovate-managed.
CRD_CATALOG_REF = "b50f3fbc45169a14b6d2d3f767b32fd96ef4a3fa"  # pragma: allowlist secret
CRD_SCHEMA = (
    "https://raw.githubusercontent.com/datreeio/CRDs-catalog/"
    + CRD_CATALOG_REF
    + "/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
)
K8S_SCHEMA_REF = "e62c03bd5a52fd34ff6ac28d083e2a300e0ae7c1"  # pragma: allowlist secret
K8S_SCHEMA = (
    "https://raw.githubusercontent.com/yannh/kubernetes-json-schema/"
    + K8S_SCHEMA_REF
    + "/{{.NormalizedKubernetesVersion}}-standalone{{.StrictSuffix}}/"
    "{{.ResourceKind}}{{.KindSuffix}}.json"
)

# Kinds that have no usable schema in either catalog. Each needs a reason.
# These skips apply to every rendered object, repo-owned and chart output alike.
SKIP_KINDS: dict[str, str] = {
    "CustomResourceDefinition": "no apiextensions.k8s.io schema in either catalog; chart-owned CRD bodies",
}

# Per-resource fixes applied before validation: (app, kind, name) -> reason.
# Patch the broken field only; the rest of the object is still checked.
KNOWN_INVALID: dict[tuple[str, str, str], str] = {
    ("gitea", "Service", "gitea-http"): (
        "gitea chart 12.7.0 renders an empty targetPort; patched to the Service port"
    ),
}

# ApplicationSets that cannot be rendered offline. Each needs a reason.
SKIPPED_APPSETS: dict[str, str] = {
    "test-apps": "sources come from other repos' deploy/homelab.yaml through templatePatch",
}

# Dig-plugin keys only. list/git-directory keys (host, cluster, path.*) must
# come from the generator; a typo fails, matching missingkey=error.
PLACEHOLDERS: dict[str, str] = {
    "ipv4_address": "192.0.2.10",
    "ipv6_address": "2001:db8::10",
    "secondary_ipv4": "192.0.2.11",
    "secondary_ipv6": "2001:db8::11",
}

MATRIX_CAP = 64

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

def lookup(params: dict, dotted: str) -> object | None:
    cur: object = params
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def subst(obj: object, params: dict) -> object:
    """Fill {{ .name }} from params or PLACEHOLDERS; any other missing key fails."""
    if isinstance(obj, str):
        def one(m: re.Match) -> str:
            key = m.group(1)
            value = lookup(params, key)
            if value is not None:
                return str(value)
            if key in PLACEHOLDERS:
                return PLACEHOLDERS[key]
            raise ValidationError(f"missing template key {key!r}")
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


def cartesian(groups: list[list[dict]]) -> list[dict]:
    out: list[dict] = [{}]
    for group in groups:
        out = [{**a, **b} for a in out for b in group]
        if len(out) > MATRIX_CAP:
            raise ValidationError(
                f"matrix cartesian product exceeds {MATRIX_CAP} combinations; "
                "split the ApplicationSet or add it to SKIPPED_APPSETS"
            )
    return out


def generator_sets(gen: dict, root: Path, *, in_matrix: bool = False) -> list[dict]:
    """Parameter sets from one generator. Matrix children must be expandable."""
    if "matrix" in gen:
        children = gen["matrix"].get("generators") or []
        return cartesian([generator_sets(c, root, in_matrix=True) for c in children])
    if "list" in gen:
        return [dict(e) for e in gen["list"].get("elements") or []]
    if "git" in gen and gen["git"].get("directories"):
        sets: list[dict] = []
        for d in gen["git"]["directories"]:
            if d.get("exclude"):
                continue
            for match in sorted(glob.glob(str(root / d["path"]))):
                p = Path(match)
                if p.is_dir():
                    sets.append({"path": {"path": str(p.relative_to(root)), "basename": p.name}})
        return sets
    if "plugin" in gen:
        return [dict(PLACEHOLDERS)]
    if in_matrix:
        kind = next(iter(gen), "unknown")
        raise ValidationError(
            f"matrix generator {kind!r} cannot be expanded offline; "
            "add the ApplicationSet to SKIPPED_APPSETS"
        )
    return [{}]


def param_sets(generators: list[dict], root: Path) -> list[dict]:
    """Union of top-level generators; a matrix is the cartesian product of its children."""
    sets: list[dict] = []
    for gen in generators or []:
        sets.extend(generator_sets(gen, root))
    return sets or [{}]


def require_safe_token(field: str, value: str) -> str:
    """Reject a helm/argo token that would be parsed as a flag or split into arguments."""
    if value and (value.startswith("-") or any(c.isspace() for c in value)):
        raise ValidationError(f"{field} {value!r} starts with '-' or contains whitespace")
    return value


def to_source(raw: dict) -> Source:
    return Source(
        repo_url=require_safe_token("repoURL", raw.get("repoURL", "")),
        path=raw.get("path", ""),
        chart=require_safe_token("chart", raw.get("chart", "")),
        revision=require_safe_token("targetRevision", str(raw.get("targetRevision", ""))),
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

def tool_env(tmp: Path) -> dict[str, str]:
    """PATH, HOME and Helm/kubeconform cache dirs only; never the job environment."""
    home = tmp / "home"
    home.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "HELM_CACHE_HOME": str(tmp / "helm-cache"),
        "HELM_CONFIG_HOME": str(tmp / "helm-config"),
        "HELM_DATA_HOME": str(tmp / "helm-data"),
    }


def run(cmd: list[str], *, stdin: str | None = None, cwd: Path | None = None,
        env: dict | None = None, tmp: Path | None = None, retries: int = 0) -> str:
    """Run a tool with a minimal env; return stdout. Retries transient network failures."""
    if env is None:
        if tmp is None:
            tmp = Path(tempfile.mkdtemp(prefix="validate-argo-"))
        env = tool_env(tmp)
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
    require_safe_token("repoURL", src.repo_url)
    if is_oci_chart_path(src):
        return [src.repo_url]
    require_safe_token("chart", src.chart)
    if src.repo_url.startswith(("http://", "https://")):
        return [src.chart, "--repo", src.repo_url]
    if src.repo_url.startswith("oci://"):
        return [f"{src.repo_url.rstrip('/')}/{src.chart}"]
    return [f"oci://{src.repo_url.rstrip('/')}/{src.chart}"]


def is_oci_chart_path(src: Source) -> bool:
    """Argo form for an OCI chart: repoURL is the full chart ref and path is "."."""
    return src.repo_url.startswith("oci://") and not src.chart and src.path == "."


def helm_command(app: App, src: Source, kube_version: str, files: list[str], sets: list[str]) -> list[str]:
    unknown = set(src.helm) - HELM_KEYS
    if unknown:
        raise ValidationError(f"{app.origin}: {app.name}: unsupported helm keys {sorted(unknown)}")
    require_safe_token("targetRevision", src.revision)
    require_safe_token("name", app.name)
    release = require_safe_token("releaseName", str(src.helm.get("releaseName") or app.name))
    namespace = require_safe_token("namespace", app.namespace)
    cmd = ["helm", "template", release, *chart_args(src),
           "--version", src.revision, "--namespace", namespace,
           "--kube-version", kube_version]
    if not src.helm.get("skipCrds"):
        cmd.append("--include-crds")
    for f in files:
        cmd += ["-f", f]
    for s in sets:
        cmd += ["--set-string", s]
    return cmd


def under_root(root: Path, *parts: str, label: str) -> Path:
    """Join path parts under root; reject absolute parts and any resolution that leaves the repo."""
    base = root.resolve()
    for part in parts:
        if not part or Path(part).is_absolute():
            raise ValidationError(f"{label}: path {part!r} is empty or absolute")
    path = base.joinpath(*parts).resolve()
    if not path.is_relative_to(base):
        raise ValidationError(f"{label}: path escapes the repo")
    return path


def value_files(app: App, src: Source, root: Path, tmp: Path) -> list[str]:
    files: list[str] = []
    label = f"{app.origin}: {app.name}: value file"
    for vf in src.helm.get("valueFiles") or []:
        if vf.startswith("$"):
            rel = vf.split("/", 1)[1] if "/" in vf else ""
            path = under_root(root, rel, label=f"{label} {vf}")
        else:
            parts = [p for p in (src.path, vf) if p]
            path = under_root(root, *parts, label=f"{label} {vf}")
        if not path.is_file():
            raise ValidationError(f"{label} {vf} not found in the repo")
        files.append(str(path))
    inline = src.helm.get("values")
    if src.helm.get("valuesObject"):
        inline = yaml.safe_dump(src.helm["valuesObject"])
    if inline:
        fd, name = tempfile.mkstemp(suffix="-inline-values.yaml", dir=tmp)
        try:
            os.write(fd, inline.encode())
        finally:
            os.close(fd)
        files.append(name)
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
    return run(["kustomize", "build", str(target)], tmp=tmp)


def directory_manifests(path: Path, exclude: set[Path]) -> str:
    """Plain-directory source: every manifest file, except files the app uses as helm values."""
    found = sorted(p for p in path.iterdir() if p.suffix in (".yaml", ".yml", ".json") and p.is_file())
    if not found:
        raise ValidationError(f"{path}: no manifests")
    files = [p for p in found if p.resolve() not in exclude]
    return "\n---\n".join(f.read_text() for f in files)


def patch_gitea_http(doc: dict) -> dict:
    for port in (doc.get("spec") or {}).get("ports") or []:
        if isinstance(port, dict) and port.get("targetPort") in (None, ""):
            port["targetPort"] = port.get("port")
    return doc


PATCHERS = {
    ("gitea", "Service", "gitea-http"): patch_gitea_http,
}


def patch_known_invalid(app: str, text: str) -> str:
    """Apply KNOWN_INVALID field patches; keep the object so the rest is still checked."""
    keep: list[str] = []
    for chunk in re.split(r"^---[ \t]*$", text, flags=re.M):
        try:
            doc = yaml.safe_load(chunk)
        except yaml.YAMLError:
            doc = None
        if isinstance(doc, dict):
            key = (app, str(doc.get("kind")), str((doc.get("metadata") or {}).get("name")))
            patcher = PATCHERS.get(key)
            if patcher is not None:
                chunk = yaml.safe_dump(patcher(doc), sort_keys=False)
        keep.append(chunk)
    return "\n---\n".join(keep)


def render_app(app: App, root: Path, kube_version: str, tmp: Path) -> list[Rendered]:
    out: list[Rendered] = []
    values = {Path(f).resolve() for s in app.sources for f in value_files(app, s, root, tmp)}
    for src in app.sources:
        if src.chart or is_oci_chart_path(src):
            files = value_files(app, src, root, tmp)
            sets = [f"{p['name']}={p['value']}" for p in src.helm.get("parameters") or []]
            cmd = helm_command(app, src, kube_version, files, sets)
            text = patch_known_invalid(app.name, run(cmd, tmp=tmp, retries=2))
            out.append(Rendered(f"{app.name}: chart {src.chart or src.repo_url} {src.revision}", text, strict=False))
        elif src.path:
            path = under_root(root, src.path, label=f"{app.origin}: {app.name}: path")
            if not path.is_dir():
                raise ValidationError(f"{app.origin}: {app.name}: path {src.path} is not a directory")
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


def kubeconform_command(kube_version: str, strict: bool, cache: Path | None = None) -> list[str]:
    cmd = ["kubeconform", "-summary", "-kubernetes-version", kube_version,
           "-schema-location", K8S_SCHEMA, "-schema-location", CRD_SCHEMA]
    if cache is not None:
        cmd += ["-cache", str(cache)]
    if strict:
        cmd.append("-strict")
    if SKIP_KINDS:
        cmd += ["-skip", ",".join(sorted(SKIP_KINDS))]
    return [*cmd, "-"]


APPROVER_NS = "renovate-approver"


# <namespace>/<name> Ingresses allowed to omit or use a non-traefik class.
# Keep in sync with variables.exceptions in
# argo-apps/apps/utils/ingress-class-policy.yaml (enforced by
# check_ingress_class_policy and the unit test).
INGRESS_CLASS_EXCEPTIONS: frozenset[str] = frozenset()
INGRESS_CLASS_POLICY = "ingress-class-traefik"
INGRESS_CLASS_REQUIRED = "traefik"


def parse_cel_string_list(expr: object) -> frozenset[str]:
    """Parse a CEL list of strings, as written in a VAP variable expression."""
    if not isinstance(expr, str):
        raise ValidationError(f"CEL list must be a string, got {type(expr).__name__}")
    raw = expr.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1]
    try:
        data = ast.literal_eval(raw)
    except (SyntaxError, ValueError) as exc:
        raise ValidationError(f"cannot parse CEL string list {expr!r}") from exc
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise ValidationError(f"CEL string list must be a list of strings, got {expr!r}")
    return frozenset(data)


def policy_exception_list(doc: dict) -> frozenset[str]:
    for var in (doc.get("spec") or {}).get("variables") or []:
        if isinstance(var, dict) and var.get("name") == "exceptions":
            return parse_cel_string_list(var.get("expression"))
    raise ValidationError(f"{INGRESS_CLASS_POLICY}: missing variables.exceptions")


def check_ingress_class_policy(text: str, label: str) -> None:
    """The VAP exception list must match INGRESS_CLASS_EXCEPTIONS."""
    for doc in yaml.safe_load_all(text):
        if not isinstance(doc, dict) or doc.get("kind") != "ValidatingAdmissionPolicy":
            continue
        if (doc.get("metadata") or {}).get("name") != INGRESS_CLASS_POLICY:
            continue
        got = policy_exception_list(doc)
        if got != INGRESS_CLASS_EXCEPTIONS:
            raise ValidationError(
                f"{label}: {INGRESS_CLASS_POLICY} exceptions {sorted(got)} != "
                f"INGRESS_CLASS_EXCEPTIONS {sorted(INGRESS_CLASS_EXCEPTIONS)}"
            )


def check_ingress_class(
    text: str,
    label: str,
    exceptions: frozenset[str] | None = None,
) -> None:
    """Rendered Ingress objects must set spec.ingressClassName to traefik."""
    allowed = INGRESS_CLASS_EXCEPTIONS if exceptions is None else exceptions
    for doc in yaml.safe_load_all(text):
        if not isinstance(doc, dict) or doc.get("kind") != "Ingress":
            continue
        name = (doc.get("metadata") or {}).get("name") or "unnamed"
        ns = (doc.get("metadata") or {}).get("namespace")
        key = f"{ns}/{name}" if ns else None
        if key and key in allowed:
            continue
        cls = (doc.get("spec") or {}).get("ingressClassName")
        if cls != INGRESS_CLASS_REQUIRED:
            where = f"{ns}/{name}" if ns else name
            raise ValidationError(
                f"{label}: Ingress {where} must set spec.ingressClassName to "
                f"{INGRESS_CLASS_REQUIRED}, got {cls!r}"
            )


def check_no_sealed_secret(text: str, label: str) -> None:
    """SealedSecret is retired; new app secrets use ExternalSecret."""
    for doc in yaml.safe_load_all(text):
        if not isinstance(doc, dict) or doc.get("kind") != "SealedSecret":
            continue
        name = (doc.get("metadata") or {}).get("name") or "unnamed"
        ns = (doc.get("metadata") or {}).get("namespace")
        where = f"{ns}/{name}" if ns else name
        raise ValidationError(
            f"{label}: SealedSecret {where} is not allowed; use ExternalSecret"
        )


def check_approver_services(text: str, label: str) -> None:
    """Services in the renovate-approver namespace must stay ClusterIP."""
    for doc in yaml.safe_load_all(text):
        if not isinstance(doc, dict) or doc.get("kind") != "Service":
            continue
        ns = (doc.get("metadata") or {}).get("namespace")
        if ns != APPROVER_NS:
            continue
        typ = (doc.get("spec") or {}).get("type") or "ClusterIP"
        name = (doc.get("metadata") or {}).get("name") or "unnamed"
        if typ != "ClusterIP":
            raise ValidationError(
                f"{label}: Service {name} in {APPROVER_NS} must be ClusterIP, got {typ}"
            )


def check(rendered: Rendered, kube_version: str, tmp: Path) -> str:
    check_approver_services(rendered.text, rendered.label)
    check_ingress_class(rendered.text, rendered.label)
    check_ingress_class_policy(rendered.text, rendered.label)
    check_no_sealed_secret(rendered.text, rendered.label)
    cache = tmp / "kubeconform-cache"
    cache.mkdir(parents=True, exist_ok=True)
    out = run(kubeconform_command(kube_version, rendered.strict, cache), stdin=rendered.text, tmp=tmp)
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
            Rendered(rel, kustomize_build(root / rel, None, tmp, rel), True), kube_version, tmp))]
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
                (r.label, check(r, kube_version, tmp)) for r in render_app(app, root, kube_version, tmp)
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
