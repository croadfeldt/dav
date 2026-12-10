#!/usr/bin/env python3
"""Tests for ansible/render_manifests.py, and the gate that keeps deploy/example
equal to the render of the current role.

  1. deploy/example matches a fresh render of vars.local.yaml.example;
  2. no Secret is ever rendered, and no vault value can reach the output;
  3. the guards refuse: vault_* site vars, node discovery without a cluster,
     and a command that creates objects the renderer has no handler for.
Needs ansible-core and pyyaml. Exit non-zero on any failure. Wire into CI."""
import importlib.util
import pathlib
import subprocess
import sys
import tempfile

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
RENDER = ROOT / "ansible" / "render_manifests.py"
EXAMPLE_VARS = ROOT / "ansible" / "inventory" / "group_vars" / "all" / "vars.local.yaml.example"
failures = []


def check(name, cond, detail=""):
    if not cond:
        failures.append(f"{name} {detail}".strip())


def render(*args):
    return subprocess.run([sys.executable, str(RENDER), *args], capture_output=True, text=True)


# 1. the committed example is the render of the current role
r = render("--vars", str(EXAMPLE_VARS), "--out", str(ROOT / "deploy" / "example"), "--check")
check("deploy/example is current (re-render it, see deploy/README.md)", r.returncode == 0,
      (r.stdout + r.stderr)[-1500:])

with tempfile.TemporaryDirectory() as tmp:
    tmp = pathlib.Path(tmp)
    # 2. secrets never rendered
    out = tmp / "out"
    r = render("--vars", str(EXAMPLE_VARS), "--out", str(out))
    check("example renders", r.returncode == 0, r.stderr[-800:])
    kinds = {yaml.safe_load(p.read_text())["kind"] for p in out.rglob("*.yaml") if p.name != "kustomization.yaml"}
    check("no Secret in the render", "Secret" not in kinds, str(sorted(kinds)))
    for section in ("app", "bootstrap", "seed"):
        k = yaml.safe_load((out / section / "kustomization.yaml").read_text())
        listed = set(k["resources"])
        files = {p.name for p in (out / section).glob("*.yaml")} - {"kustomization.yaml"}
        check(f"{section}/kustomization.yaml lists every file", listed == files)

    # 3a. vault values refused
    bad = tmp / "vault.yaml"
    bad.write_text(EXAMPLE_VARS.read_text() + "\nvault_review_console_db_password: do-not-render\n")
    r = render("--vars", str(bad), "--out", str(tmp / "x"))
    check("vault_* site var is refused", r.returncode == 2 and "vault" in r.stderr, r.stderr[-300:])

    # 3b. node discovery needs a cluster
    nodes = tmp / "nodes.yaml"
    nodes.write_text(EXAMPLE_VARS.read_text() + "\ndav_egress_firewall_enabled: true\ndav_egress_discover_nodes: true\n")
    r = render("--vars", str(nodes), "--out", str(tmp / "y"))
    check("firewall with node discovery is refused", r.returncode == 2 and "dav_egress_node_cidrs" in r.stderr,
          r.stderr[-300:])

# 3c. an object-creating command with no handler is refused
spec = importlib.util.spec_from_file_location("render_manifests", RENDER)
rm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rm)
renderer = rm.Renderer([str(EXAMPLE_VARS)])
try:
    renderer.run_task({"name": "x", "ansible.builtin.shell": {"cmd": "oc apply -f /tmp/elsewhere/ -n dav"}}, "test")
    check("unknown oc apply is refused", False)
except rm.RenderError:
    pass
try:
    renderer.run_task({"name": "x", "ansible.builtin.command": {"cmd": "oc rollout restart deployment/x"}}, "test")
except rm.RenderError:
    check("a command that creates nothing is ignored", False)

for f in failures:
    print("FAIL", f)
print(f"render-manifests: {len(failures)} failure(s)")
sys.exit(1 if failures else 0)
