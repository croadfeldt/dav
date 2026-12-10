# Deploying DAV from Git

The Ansible role in `ansible/roles/dav` is the single source for every object
DAV runs. There are two ways to apply it:

| Way | Command | Use it for |
|---|---|---|
| Ansible | `ansible-playbook ansible/playbook.yaml` | A first install, secrets, and deploying a working tree |
| GitOps (Argo CD) | Sync a tree rendered by `ansible/render_manifests.py` | Keeping a cluster in step with Git |

## Rendering a site

```
ansible/render_manifests.py --vars <site-vars.yaml> --out <dir>
```

The site vars are the non-secret values from your `vars.local.yaml`. The
renderer refuses any `vault_*` value. It writes:

| Folder | What | Who applies it |
|---|---|---|
| `app/` | Everything the role keeps in step with its templates | Argo CD |
| `bootstrap/` | Cluster-scoped objects (Namespace, ClusterRoles, the Pipelines Subscription) | Once, with cluster-admin |
| `seed/` | Objects the role creates only when missing, which the app then edits (the source ConfigMaps) | Once |
| `EXCLUDED.txt` | Secrets and one-shot Jobs, with the task that makes each | `ansible-playbook ... --tags secrets` |

Images are not in the render's scope: the BuildConfigs build from Git, and
`dav-build-on-merge` rebuilds an image when `main` changes under it (see
`ansible/roles/dav/DEPLOY-NOTES.md`).

For Argo CD, the Deployments' container images are rewritten by their
ImageStream triggers, so the Application must ignore those fields:

```yaml
ignoreDifferences:
  - group: apps
    kind: Deployment
    jqPathExpressions:
      - .spec.template.spec.containers[].image
      - .spec.template.spec.initContainers[]?.image
syncPolicy:
  syncOptions: [RespectIgnoreDifferences=true]
```

## `example/`

`example/` is the render of `vars.local.yaml.example`. CI re-renders it
(`tests/check_render_manifests.py`), so a pull request that changes a template
also shows, in this folder, what it changes in the cluster. After changing the
role, run:

```
ansible/render_manifests.py --vars ansible/inventory/group_vars/all/vars.local.yaml.example --out deploy/example
```
