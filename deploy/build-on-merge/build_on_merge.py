#!/usr/bin/env python3
"""Build on merge: start an image build when main has a commit that touches it.

The cluster takes no inbound traffic from GitHub, so a webhook cannot reach a
BuildConfig. This runs inside the cluster on a schedule instead, and only makes
outbound calls: a clone without file contents (commits and trees only) to
find the head of the branch and the paths that changed, and the Kubernetes API.

For every BuildConfig labelled dav.io/build-on-merge=true it:
  1. finds the commit of that BuildConfig's newest build that came from Git
     (builds uploaded from a working tree carry no commit and are ignored, so
     a developer's binary build stays until the next merge that touches it);
  2. builds when there is no such build, or when a path under the
     BuildConfig's watched paths changed between that commit and the head;
  3. never starts a second build while one is new, pending or running.

Watched paths: the annotation dav.io/watch-paths (comma-separated), else the
BuildConfig's contextDir. Standard library only.
"""
import json
import os
import ssl
import subprocess
import sys
import tempfile
import urllib.request

ACTIVE = {"New", "Pending", "Running"}
SA = "/var/run/secrets/kubernetes.io/serviceaccount"


def watched_paths(bc):
    note = (bc["metadata"].get("annotations") or {}).get("dav.io/watch-paths", "")
    paths = [p.strip().strip("/") for p in note.split(",") if p.strip()]
    if not paths:
        ctx = (bc["spec"]["source"].get("contextDir") or "").strip("/")
        paths = [ctx]
    return paths


def touches(changed, paths):
    """True when any changed file sits under one of the paths ('' = whole repo)."""
    for f in changed:
        for p in paths:
            if p == "" or f == p or f.startswith(p + "/"):
                return True
    return False


def decide(builds, head, changed_since):
    """Return (build?, reason). builds: this BuildConfig's builds, any order.
    changed_since(commit) -> list of changed paths, or None if unknown."""
    if any(b["status"].get("phase") in ACTIVE for b in builds):
        return False, "a build is already in progress"
    from_git = [b for b in builds
                if ((b["spec"].get("revision") or {}).get("git") or {}).get("commit")]
    if not from_git:
        return True, "no build from Git yet"
    newest = max(from_git, key=lambda b: int((b["metadata"].get("annotations") or {})
                                             .get("openshift.io/build.number", "0")))
    last = newest["spec"]["revision"]["git"]["commit"]
    if last == head:
        return False, f"already built {head[:12]}"
    changed = changed_since(last)
    if changed is None:
        return True, f"{last[:12]} is not an ancestor of {head[:12]}"
    return (True, f"changes since {last[:12]}") if changed else (False, f"nothing changed since {last[:12]}")


class Cluster:
    def __init__(self, namespace):
        self.ns = namespace
        self.base = f"https://{os.environ['KUBERNETES_SERVICE_HOST']}:{os.environ['KUBERNETES_SERVICE_PORT']}"
        self.ctx = ssl.create_default_context(cafile=f"{SA}/ca.crt")

    def call(self, method, path, body=None):
        with open(f"{SA}/token") as f:
            token = f.read().strip()
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, context=self.ctx, timeout=30) as r:
            return json.load(r)

    def buildconfigs(self):
        return self.call("GET", f"/apis/build.openshift.io/v1/namespaces/{self.ns}/buildconfigs"
                                "?labelSelector=dav.io%2Fbuild-on-merge%3Dtrue")["items"]

    def builds(self, bc_name):
        return self.call("GET", f"/apis/build.openshift.io/v1/namespaces/{self.ns}/builds"
                                f"?labelSelector=openshift.io%2Fbuild-config.name%3D{bc_name}")["items"]

    def instantiate(self, bc_name, commit, reason):
        return self.call("POST", f"/apis/build.openshift.io/v1/namespaces/{self.ns}/buildconfigs/"
                                 f"{bc_name}/instantiate",
                         {"kind": "BuildRequest", "apiVersion": "build.openshift.io/v1",
                          "metadata": {"name": bc_name},
                          "revision": {"type": "Git", "git": {"commit": commit}},
                          "triggeredBy": [{"message": f"dav-build-on-merge: {reason}, building {commit[:12]}"}]})


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def main():
    ns = os.environ.get("NAMESPACE") or open(f"{SA}/namespace").read().strip()
    cluster = Cluster(ns)
    bcs = cluster.buildconfigs()
    if not bcs:
        print("no BuildConfig is labelled dav.io/build-on-merge=true")
        return 0
    failed = 0
    clones = {}
    for bc in sorted(bcs, key=lambda b: b["metadata"]["name"]):
        name = bc["metadata"]["name"]
        src = bc["spec"]["source"].get("git") or {}
        if not src.get("uri"):
            print(f"{name}: skipped, its source is not Git")
            continue
        uri, ref = src["uri"], src.get("ref") or "main"
        try:
            if (uri, ref) not in clones:
                work = tempfile.mkdtemp(prefix="bom-")
                git("clone", "--quiet", "--filter=blob:none", "--no-checkout",
                    "--single-branch", "--branch", ref, uri, work)
                clones[(uri, ref)] = (git("rev-parse", "HEAD", cwd=work).strip(), work)
            head, work = clones[(uri, ref)]

            def changed_since(commit, work=work, head=head, paths=watched_paths(bc)):
                try:
                    git("merge-base", "--is-ancestor", commit, head, cwd=work)
                except subprocess.CalledProcessError:
                    return None
                files = git("diff", "--no-renames", "--name-only", commit, head, cwd=work).split()
                return [f for f in files if touches([f], paths)]

            build, reason = decide(cluster.builds(name), head, changed_since)
            if build:
                started = cluster.instantiate(name, head, reason)
                print(f"{name}: started {started['metadata']['name']} ({reason})")
            else:
                print(f"{name}: no build ({reason})")
        except Exception as exc:  # one BuildConfig's failure must not stop the rest
            failed += 1
            print(f"{name}: ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
