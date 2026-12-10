#!/usr/bin/env python3
"""Tests for deploy/build-on-merge/build_on_merge.py: when it builds and when it
does not. Runs main() end to end against a throwaway Git repository and a fake
Kubernetes API, so the clone, the diff and the build request are all real.
Standard library and git only. Exit non-zero on any failure. Wire into CI."""
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("bom", ROOT / "deploy/build-on-merge/build_on_merge.py")
bom = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bom)

failures = []


def check(name, got, want):
    if got != want:
        failures.append(f"{name}: got {got!r}, want {want!r}")


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, path, text):
    f = pathlib.Path(repo, path)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", path)
    return git(repo, "rev-parse", "HEAD")


def build(number, phase="Complete", commit_id=None):
    spec_ = {"revision": {"type": "Git", "git": {"commit": commit_id}}} if commit_id else {}
    return {"metadata": {"name": f"b-{number}", "annotations": {"openshift.io/build.number": str(number)}},
            "spec": spec_, "status": {"phase": phase}}


def bc(name, uri, context, watch=None):
    notes = {"dav.io/watch-paths": watch} if watch else {}
    return {"metadata": {"name": name, "annotations": notes},
            "spec": {"source": {"type": "Git", "git": {"uri": uri, "ref": "main"}, "contextDir": context}}}


class FakeCluster:
    def __init__(self, bcs, builds):
        self.bcs, self.by_bc, self.started = bcs, builds, []

    def buildconfigs(self):
        return self.bcs

    def builds(self, name):
        return self.by_bc.get(name, [])

    def instantiate(self, name, commit_id, reason):
        self.started.append((name, commit_id))
        return {"metadata": {"name": f"{name}-new"}}


# --- pure rules ---
check("touches: file under path", bom.touches(["engine/a.py"], ["engine"]), True)
check("touches: sibling prefix is not under path", bom.touches(["engine2/a.py"], ["engine"]), False)
check("touches: empty path is the whole repo", bom.touches(["README.md"], [""]), True)
check("watch-paths annotation wins over contextDir",
      bom.watched_paths(bc("x", "u", "review-console/api", "review-console/api, engine/src/dav/evaluator/compare.py")),
      ["review-console/api", "engine/src/dav/evaluator/compare.py"])
check("decide: in-progress build blocks", bom.decide([build(3, "Running")], "h", lambda c: [])[0], False)
check("decide: only binary builds means build", bom.decide([build(4)], "h", lambda c: [])[0], True)
check("decide: newest Git build is judged by build number",
      bom.decide([build(9, commit_id="h"), build(10, commit_id="old")], "h", lambda c: ["x"])[0], True)
check("decide: unknown history means build", bom.decide([build(1, commit_id="old")], "h", lambda c: None)[0], True)

# --- end to end against a real repository ---
with tempfile.TemporaryDirectory() as tmp:
    repo = pathlib.Path(tmp, "src")
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    c1 = commit(repo, "engine/a.py", "1")
    commit(repo, "review-console/ui/index.html", "1")
    c3 = commit(repo, "docs/readme.md", "1")
    uri = repo.as_uri()
    bcs = [bc("dav-engine", uri, "engine"), bc("dav-review-ui", uri, "review-console/ui"),
           bc("dav-docs-mcp", uri, "mcp/dav-docs-mcp")]
    real_cluster = bom.Cluster

    def run(builds):
        fake = FakeCluster(bcs, builds)
        bom.Cluster = lambda ns: fake
        rc = bom.main()
        bom.Cluster = real_cluster
        return rc, sorted(fake.started)

    import os
    os.environ["NAMESPACE"] = "dav"
    rc, started = run({"dav-engine": [build(5, commit_id=c1)],
                       "dav-review-ui": [build(2, commit_id=c1)],
                       "dav-docs-mcp": [build(7, commit_id=c3)]})
    check("e2e: exit code", rc, 0)
    check("e2e: only the UI changed since its last Git build", started, [("dav-review-ui", c3)])

    rc, started = run({"dav-engine": [build(5)], "dav-review-ui": [build(3, "Pending")],
                       "dav-docs-mcp": [build(1, commit_id="0" * 40)]})
    check("e2e: binary-only builds, a pending build, and an unknown commit",
          started, [("dav-docs-mcp", c3), ("dav-engine", c3)])

for f in failures:
    print("FAIL", f)
print(f"build-on-merge: {len(failures)} failure(s)")
sys.exit(1 if failures else 0)
