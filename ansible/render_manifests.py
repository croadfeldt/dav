#!/usr/bin/env python3
"""Render a site's DAV manifests from the Ansible role, without a cluster.

The role in ansible/roles/dav stays the single source: this walks its task
files in deploy order and renders every object it would apply, with Ansible's
own templating engine and the same variables (role defaults, then
inventory/group_vars/all/vars.yaml, then each --vars file). The output is
plain YAML for GitOps (Argo CD), sorted into:

  app/        what the role keeps in step with its templates. Argo CD syncs this.
  bootstrap/  cluster-scoped objects and objects in other namespaces
              (Namespace, ClusterRoles, the Pipelines Subscription). Apply once
              with cluster-admin; a namespaced Argo CD application cannot.
  seed/       objects the role creates only when missing (the task's `when`
              checks `resources | length == 0`): the app edits them afterwards,
              so a sync would overwrite live state. Apply once.
  EXCLUDED.txt  what is not rendered, and why: Secrets (never written to
              Git; tasks/secrets.yaml creates them from the vault) and Jobs.

Guards, so a role change cannot slip past this file:
  - a shell/command task that creates or applies objects must match a known
    handler below, or rendering fails;
  - a --vars file may not hold vault_* values;
  - two objects with the same kind and name fail;
  - node discovery for the egress firewall needs a cluster, so a site that
    enables the firewall must pin dav_egress_node_cidrs.

Usage:
  ansible/render_manifests.py --vars SITE.yaml --out DIR      write DIR
  ansible/render_manifests.py --vars SITE.yaml --out DIR --check
                                                       exit 1 if DIR differs
"""
import argparse
import difflib
import filecmp
import glob
import os
import pathlib
import shutil
import sys
import tempfile

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

HERE = pathlib.Path(__file__).resolve().parent
ROLE = HERE / "roles" / "dav"
INVENTORY_VARS = HERE / "inventory" / "group_vars" / "all" / "vars.yaml"

CLUSTER_SCOPED = {"Namespace", "ClusterRole", "ClusterRoleBinding", "CustomResourceDefinition",
                  "StorageClass", "PersistentVolume", "ClusterIssuer", "SecurityContextConstraints"}
EXCLUDE_KINDS = {"Secret": "never written to Git; tasks/secrets.yaml creates it from the vault",
                 "Job": "a one-shot run, not desired state"}
# Commands that create objects, and how to render them. Anything else that
# creates or applies objects fails the render.
APPLIED_TEMPLATE_DIRS = {"/tmp/dav-tekton-tasks"}
APPLY_STAMP = "dav.dev/last-applied-at"
CONFIGMAP_FROM_DIR = {
    "dav-test-schema": ROLE / "files" / "schema",
    "dav-baseline-corpus": ROLE / "files" / "corpus" / "baseline" / "system-policies",
}
MODULE_NAMES = ("kubernetes.core.k8s", "k8s", "ansible.builtin.template", "template",
                "ansible.builtin.shell", "shell", "ansible.builtin.command", "command",
                "ansible.builtin.set_fact", "set_fact")
TASK_KEYS = {"name", "register", "tags", "when", "loop", "with_items", "with_fileglob", "changed_when",
             "failed_when", "retries", "delay", "until", "args", "no_log", "ignore_errors", "vars",
             "environment", "loop_control", "check_mode", "become", "delegate_to"}


class RenderError(Exception):
    pass


def plain(value):
    """Ansible-tagged values -> plain Python, so yaml.safe_dump accepts them."""
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    return str(value)


class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper, data):
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_Dumper.add_representer(str, _str)


def dump(obj):
    return yaml.dump(obj, Dumper=_Dumper, sort_keys=False, default_flow_style=False,
                     width=10000, allow_unicode=True)


def registered_names(task_files):
    names = set()
    for f in task_files:
        for task in yaml.safe_load(f.read_text()) or []:
            if "register" in task:
                names.add(task["register"])
    return names


class Renderer:
    def __init__(self, var_files):
        self.loader = DataLoader()
        self.loader.set_basedir(str(ROLE))
        v = {}
        v.update(self.loader.load_from_file(str(ROLE / "defaults" / "main.yaml"), trusted_as_template=True))
        v.update(self.loader.load_from_file(str(INVENTORY_VARS), trusted_as_template=True))
        for f in var_files:
            site = self.loader.load_from_file(str(pathlib.Path(f).resolve()), trusted_as_template=True) or {}
            secrets = sorted(k for k in site if str(k).startswith("vault_"))
            if secrets:
                raise RenderError(f"{f} holds vault values ({', '.join(secrets)}); site vars for "
                                  "rendering must not contain secrets")
            v.update(site)
        v.update({"role_path": str(ROLE), "ansible_search_path": [str(ROLE)],
                  "playbook_dir": str(HERE), "dav_repo_commit": "", "dav_repo_dirty": "false",
                  # Templates stamp dav.dev/last-applied-at with the apply time. A render
                  # must be reproducible, so the stamp is dropped from the output.
                  "ansible_date_time": {"iso8601": "render"}})
        empty = {"resources": [], "changed": False, "rc": 0, "stdout": "", "stdout_lines": [],
                 "results": [], "skipped": True}
        for name in registered_names(sorted((ROLE / "tasks").glob("*.yaml"))):
            v.setdefault(name, dict(empty))
        self.vars = v
        self._resolve()
        self.objects = {}      # (kind, name) -> (section, obj)
        self.excluded = []

    def templar(self, extra=None):
        variables = dict(self.vars)
        if extra:
            variables.update(extra)
        return Templar(loader=self.loader, variables=variables)

    def _resolve(self):
        """Resolve variables that refer to other variables, as Ansible does lazily."""
        for _ in range(10):
            changed = False
            t = Templar(loader=self.loader, variables=self.vars)
            for k, val in list(self.vars.items()):
                try:
                    new = t.template(val)
                except Exception:
                    continue
                if plain(new) != plain(val):
                    self.vars[k], changed = new, True
            if not changed:
                return

    def t(self, value, extra=None):
        if isinstance(value, str):
            value = trust_as_template(value)
        return self.templar(extra).template(value)

    def when(self, task, extra=None):
        conds = task.get("when")
        if conds is None:
            return True
        conds = conds if isinstance(conds, list) else [conds]
        templar = self.templar(extra)
        for c in conds:
            if isinstance(c, bool):
                if not c:
                    return False
                continue
            if not templar.evaluate_conditional(trust_as_template(str(c))):
                return False
        return True

    def items(self, task):
        if "loop" in task:
            return list(self.t(task["loop"]))
        if "with_items" in task:
            return list(self.t(task["with_items"]))
        if "with_fileglob" in task:
            out = []
            for pattern in task["with_fileglob"]:
                pattern = str(self.t(pattern))
                if not os.path.isabs(pattern):
                    pattern = str(ROLE / "files" / pattern)
                out.extend(sorted(glob.glob(pattern)))
            return out
        return [None]

    def add(self, obj, section, source):
        if not isinstance(obj, dict) or "kind" not in obj:
            raise RenderError(f"{source}: not a Kubernetes object: {str(obj)[:120]}")
        obj = plain(obj)
        kind, meta = obj["kind"], obj.setdefault("metadata", {})
        notes = meta.get("annotations") or {}
        notes.pop(APPLY_STAMP, None)
        if "annotations" in meta and not notes:
            del meta["annotations"]
        name = meta.get("name")
        if kind in EXCLUDE_KINDS:
            self.excluded.append(f"{kind}/{name}: {EXCLUDE_KINDS[kind]} ({source})")
            return
        ns = meta.get("namespace")
        if kind in CLUSTER_SCOPED or (ns and ns != self.vars["dav_namespace"]):
            section = "bootstrap"
        key = (kind, name)
        if key in self.objects:
            raise RenderError(f"{source}: {kind}/{name} is rendered twice")
        self.objects[key] = (section, obj)

    def run_task(self, task, source):
        module = next((k for k in task if k in MODULE_NAMES), None)
        if module is None:
            return
        unknown = set(task) - TASK_KEYS - {module}
        if unknown:
            raise RenderError(f"{source}: task keys the renderer does not understand: {sorted(unknown)}")
        args = task[module]
        short = module.split(".")[-1]
        if short == "k8s" and isinstance(args.get("definition"), dict) \
                and args["definition"].get("kind") in EXCLUDE_KINDS:
            # Listed whatever its `when` says, and never templated: a Secret's
            # data reads the vault, and a Job's name carries the apply time.
            raw = args["definition"]
            name = (raw.get("metadata") or {}).get("name", "?")
            self.excluded.append(f"{raw['kind']}/{name}: {EXCLUDE_KINDS[raw['kind']]} ({source})")
            return
        for item in self.items(task):
            extra = {"item": item} if item is not None else None
            if not self.when(task, extra):
                continue
            if short == "set_fact":
                for k, val in args.items():
                    self.vars[k] = self.t(val, extra)
            elif short == "k8s":
                if (args.get("state") or "present") != "present":
                    continue
                if "definition" not in args:
                    raise RenderError(f"{source}: k8s task without a definition")
                when_text = " ".join(map(str, task.get("when") or [])) if isinstance(task.get("when"), list) \
                    else str(task.get("when") or "")
                section = "seed" if "resources | length == 0" in when_text else "app"
                raw = args["definition"]
                rendered = self.t(raw, extra)
                if isinstance(rendered, str):   # the k8s module also takes a YAML string
                    rendered = [o for o in yaml.safe_load_all(rendered) if o]
                for obj in (rendered if isinstance(rendered, list) else [rendered]):
                    if obj:
                        self.add(obj, section, source)
            elif short == "template":
                dest = str(self.t(args["dest"], extra))
                if os.path.dirname(dest) not in APPLIED_TEMPLATE_DIRS:
                    continue
                src = str(self.t(args["src"], extra))
                text = self.t("{{ lookup('template', '" + src + "') }}", extra)
                for obj in yaml.safe_load_all(str(text)):
                    if obj:
                        self.add(obj, "app", f"{source} ({os.path.basename(src)})")
            elif short in ("shell", "command"):
                cmd = " ".join(str(args if isinstance(args, str) else args.get("cmd", "")).split())
                if not any(w in cmd for w in ("oc apply", "oc create", "kubectl apply", "kubectl create")):
                    continue
                if any(f"oc apply -f {d}/" in cmd for d in APPLIED_TEMPLATE_DIRS):
                    continue
                for cm, folder in CONFIGMAP_FROM_DIR.items():
                    if f"oc create configmap {cm} " in cmd:
                        data = {p.name: p.read_text() for p in sorted(folder.iterdir()) if p.is_file()}
                        self.add({"apiVersion": "v1", "kind": "ConfigMap",
                                  "metadata": {"name": cm, "namespace": self.vars["dav_namespace"]},
                                  "data": data}, "app", source)
                        break
                else:
                    raise RenderError(f"{source}: a command creates objects the renderer cannot "
                                      f"render; add a handler: {cmd[:160]}")

    def run(self):
        if self.vars.get("dav_egress_firewall_enabled") and self.vars.get("dav_egress_discover_nodes"):
            raise RenderError("dav_egress_firewall_enabled with dav_egress_discover_nodes needs a cluster; "
                              "set dav_egress_discover_nodes: false and pin dav_egress_node_cidrs")
        for imp in yaml.safe_load((ROLE / "tasks" / "main.yaml").read_text()):
            if "never" in (imp.get("tags") or []):
                continue
            f = ROLE / "tasks" / imp["ansible.builtin.import_tasks"]
            # Loaded through Ansible so inline definitions are templated as Ansible would.
            for i, task in enumerate(self.loader.load_from_file(str(f), trusted_as_template=True) or []):
                self.run_task(task, f"tasks/{f.name}: {task.get('name', '#' + str(i))}")

    def write(self, out):
        out = pathlib.Path(out)
        if out.exists():
            shutil.rmtree(out)
        sections = {}
        for (kind, name), (section, obj) in self.objects.items():
            sections.setdefault(section, []).append((kind, name, obj))
        for section, objs in sorted(sections.items()):
            d = out / section
            d.mkdir(parents=True)
            files = []
            for kind, name, obj in sorted(objs, key=lambda x: (x[0], x[1])):
                fname = f"{kind.lower()}-{name}.yaml"
                (d / fname).write_text(dump(obj))
                files.append(fname)
            (d / "kustomization.yaml").write_text(dump({
                "apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
                "resources": files}))
        (out / "EXCLUDED.txt").write_text(
            "Rendered by ansible/render_manifests.py. Not in this tree:\n"
            + "".join(f"- {line}\n" for line in sorted(self.excluded)))


def tree_diff(a, b):
    lines = []
    cmp = filecmp.dircmp(a, b)

    def walk(c, rel):
        for f in c.left_only:
            lines.append(f"only in the new render: {rel}{f}")
        for f in c.right_only:
            lines.append(f"only in the committed tree: {rel}{f}")
        for f in c.diff_files:
            old = (pathlib.Path(c.right) / f).read_text().splitlines()
            new = (pathlib.Path(c.left) / f).read_text().splitlines()
            lines.extend(difflib.unified_diff(old, new, f"committed/{rel}{f}", f"rendered/{rel}{f}", lineterm=""))
        for name, sub in c.subdirs.items():
            walk(sub, f"{rel}{name}/")
    walk(cmp, "")
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--vars", action="append", default=[], help="site vars file (repeatable; later wins)")
    ap.add_argument("--out", required=True, help="output directory")
    ap.add_argument("--check", action="store_true", help="do not write; exit 1 if --out differs")
    a = ap.parse_args(argv)
    try:
        r = Renderer(a.vars)
        r.run()
    except RenderError as e:
        print(f"RENDER FAILED: {e}", file=sys.stderr)
        return 2
    counts = {}
    for section, _ in r.objects.values():
        counts[section] = counts.get(section, 0) + 1
    summary = ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + f", excluded {len(r.excluded)}"
    if a.check:
        with tempfile.TemporaryDirectory() as tmp:
            r.write(pathlib.Path(tmp) / "render")
            if not pathlib.Path(a.out).is_dir():
                print(f"CHECK FAILED: {a.out} does not exist")
                return 1
            diff = tree_diff(pathlib.Path(tmp) / "render", a.out)
        if diff:
            print("\n".join(diff[:400]))
            print(f"CHECK FAILED: {a.out} is not the render of the current role ({len(diff)} diff lines)")
            return 1
        print(f"render matches {a.out} ({summary})")
        return 0
    r.write(a.out)
    print(f"rendered into {a.out}: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
