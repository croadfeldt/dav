# Operator Runbook — Deploy + Validate + Run

This runbook covers the path from an empty cluster to a completed DAV-against-DCM corpus run with structured findings. Single deployable artifact. Sequential phases; each phase has a verification gate.

**Target cluster:** OpenShift 4.18+, Pipelines operator pre-installed
**DAV repo:** local clone of your DAV repo (this codebase)
**Inference endpoint:** OpenAI-compatible `/v1` endpoint, LAN-reachable from cluster pods
**Spec repo:** Your consumer spec repo (DCM for first run)
**Corpus repo:** Your consumer corpus repo (`dcm-self-test-corpus` for first run)

This runbook uses shell variables for site-specific values. Set them once at the start of your session:

```bash
# Set these to your actual values
export DAV_CLUSTER_API="https://api.your-cluster.example.com:6443"
export DAV_INFERENCE_ENDPOINT="http://your-inference-host.local:8000/v1"
export DAV_SPEC_REPO="https://github.com/your-org/dcm.git"
export DAV_CORPUS_REPO="https://github.com/your-org/dcm-self-test-corpus.git"
export DAV_WEBHOOK_HOST="dav-webhook.apps.your-cluster.example.com"
export DAV_REPO_DIR="$HOME/git/dav"            # local checkout of DAV
export DAV_CORPUS_DIR="$HOME/git/dcm-self-test-corpus"  # local checkout of corpus
```

Subsequent commands in this runbook reference these variables. Copy-paste verbatim works.

**Estimated wall time end-to-end (verification mode, cache on):** ~30 min deploy + ~15 min smoke test + ~10 min webhook setup + ~1-3 hours real run for a moderate corpus = **half-day total**, most of which is the real run running unattended. Wall time scales with corpus size, UC complexity, and inference backend; calibrate against your own first run before committing to schedule.

---

## Phase 0: Pre-flight

Before touching the cluster.

### 0.0 — Create site-specific config (`vars.local.yaml`)

Site-specific values (inference endpoint, cluster apps domain, consumer repo URLs, in-cluster service DNS) are **not** committed to the repo. They live in `vars.local.yaml`, gitignored, auto-loaded by Ansible.

```bash
cd ${DAV_REPO_DIR}
cp ansible/inventory/group_vars/all/vars.local.yaml.example \
   ansible/inventory/group_vars/all/vars.local.yaml

$EDITOR ansible/inventory/group_vars/all/vars.local.yaml
```

Required values (all 5 must be filled in or the playbook will fail-fast at the first task):

| Variable | Example | Notes |
|----------|---------|-------|
| `inference_primary_endpoint` | `http://your-host.local:8000/v1` | LAN-reachable from cluster pods |
| `consumer_spec_repo_url` | `https://github.com/your-org/your-spec-repo.git` | Architecture spec repo (DCM for first run) |
| `consumer_corpus_repo_url` | `https://github.com/your-org/your-corpus-repo.git` | Use case corpus repo |
| `dav_webhook_hostname` | `dav-webhook.apps.<cluster>.<basedomain>` | Tekton EventListener route hostname |
| `review_console_hostname` | `dav-review.apps.<cluster>.<basedomain>` | Review console UI route hostname |

Optional:

| Variable | Example | Notes |
|----------|---------|-------|
| `inference_fallback_endpoint` | `http://your-fallback.example/v1` | Engine retries here when primary errors. Leave unset to disable failover. The bundled in-cluster vLLM is opt-in via `--tags vllm`; see §1c. |
| `dav_workspace_pvc_storage_class` | `ocs-storagecluster-cephfs` | RWX storage class for the workspace PVC. Required if your cluster default is RWO (most are: Ceph RBD, AWS EBS, GCP PD, Azure Disk). See `vars.local.yaml.example` for class names by provider. |

**Prerequisite — RWX storage class:** the workspace PVC must support `ReadWriteMany`. Both the Tekton pipeline pods (any worker node) and the review-console API pod (read-only mount) attach it simultaneously. With RWO storage, `cleanup-workspace` fails with Multi-Attach after a 5-minute timeout when the two pods land on different nodes. List your cluster's RWX-capable classes with:

```bash
oc get sc -o custom-columns=NAME:.metadata.name,PROVISIONER:.provisioner,DEFAULT:'.metadata.annotations.storageclass\.kubernetes\.io/is-default-class'
# Confirm RWX support; usual candidates: *-cephfs, *-efs, *-azurefile, *-filestore, *-nfs
```

If the cluster default supports RWX, leave `dav_workspace_pvc_storage_class` unset. Otherwise override it explicitly.

**Verification gate:** `git status` should NOT show `vars.local.yaml` as new/modified (it's gitignored). All 5 required vars filled in with real values; the fallback endpoint is optional. RWX storage class is mandatory if cluster default is RWO.

### 0.1 — Re-encrypt the vault

The bundled `ansible/inventory/group_vars/all/vault.yaml` contains stale values from prior deployments. Decide what's current and re-encrypt.

```bash
cd ${DAV_REPO_DIR}

# View current contents (will prompt for old vault password)
ansible-vault view ansible/inventory/group_vars/all/vault.yaml
```

Expected vault keys (verify each is present and current):

| Key | Purpose | If wrong |
|-----|---------|----------|
| `github_webhook_secret` | HMAC signing secret for GitHub webhook deliveries | Generate new (`openssl rand -hex 32`); update GitHub webhook config to match |
| `review_console_oauth_client_id` | OAuth client ID for review console UI | Get from your OpenShift OAuth client config |
| `review_console_oauth_client_secret` | OAuth client secret | Same |
| `review_console_db_password` | Postgres password for review console | Generate new (`openssl rand -base64 24`) |
| `review_console_session_secret` | Session signing key | Generate new (`openssl rand -hex 32`) |

If any are stale, edit:

```bash
ansible-vault edit ansible/inventory/group_vars/all/vault.yaml
```

If you want a clean slate (recommended for a fresh deploy):

```bash
# Back up the current encrypted file
cp ansible/inventory/group_vars/all/vault.yaml{,.bak}

# Use the example as a template
cp ansible/inventory/group_vars/all/vault.yaml.example /tmp/new-vault.yaml

# Edit values
$EDITOR /tmp/new-vault.yaml

# Encrypt with your password
ansible-vault encrypt /tmp/new-vault.yaml \
    --output ansible/inventory/group_vars/all/vault.yaml

rm /tmp/new-vault.yaml
```

**Verification gate:** `ansible-vault view ansible/inventory/group_vars/all/vault.yaml` shows the values you expect, no errors.

### 0.1a — Create the vault password file

`ansible.cfg` at the repo root points to `.vault_pass` for unattended vault unlock. Create the file:

```bash
cd ${DAV_REPO_DIR}
echo "your-vault-password-here" > .vault_pass
chmod 600 .vault_pass
```

`.vault_pass` is gitignored — verify it's not staged with `git status` (should not appear). After this, `ansible-playbook ansible/playbook.yaml` runs without `--ask-vault-pass` because the cfg auto-loads the password from this file.

If you'd rather type the password every time, skip this step and add `--ask-vault-pass` to all `ansible-playbook` invocations in this runbook.

### 0.2 — Add `dav-version.yaml` to the corpus repo

> **Note on M11a+ multi-source corpus.** Once the operator (or the API) has
> projected the corpus registry into the multi-source `dav-source-corpus`
> ConfigMap shape, the `git-clone-corpus` init container on `dav-review-api`
> is a no-op (Tekton's `dav-git-sync-multi-corpus` task owns the real clone
> at run start). This is expected: the API pod's `/data/repo` will be empty
> until the first pipeline run completes, and the legacy single-source
> `repo_url`/`repo_branch` keys on the ConfigMap are no longer present.

The engine reads `dav-version.yaml` from the corpus root to populate `consumer_version` in every Analysis output. Without it, `consumer_version` is empty and analyses can't be tied to a specific corpus state.

```bash
cd ${DAV_CORPUS_DIR}
cat > dav-version.yaml <<'EOF'
# DAV consumer version manifest. Read by the engine to populate
# AnalysisMetadata.consumer_version on every analysis output.
consumer_id: dcm
consumer_version: 1.0.0
EOF
git add dav-version.yaml
git commit -m "Add dav-version.yaml for consumer_version provenance"
git push
```

Bump `consumer_version` whenever the corpus or its supporting spec content changes meaningfully. SemVer is fine.

**Verification gate:** `dav-version.yaml` is on `main` of `${DAV_CORPUS_REPO}`.

### 0.3 — Confirm the inference endpoint is reachable from your laptop

```bash
curl -sf ${DAV_INFERENCE_ENDPOINT}/models
```

Expected: a JSON response listing the loaded model. If this fails, the cluster won't reach it either — fix it before deploying.

### 0.4 — Confirm cluster login

```bash
oc whoami
oc cluster-info
```

Expected: your user, the your cluster API cluster API URL.

### 0.5 — Confirm `dav` namespace doesn't already exist

```bash
oc get ns dav 2>&1 | grep "NotFound" && echo "good — namespace will be created fresh"
```

If `dav` already exists from a prior run, decide whether to delete it (`oc delete ns dav`) or keep it. The playbook is idempotent and will work either way, but a fresh namespace eliminates state-drift questions.

### 0.3 — Multi-user auth, RBAC & external access (optional, v0.13.0)

All OFF by default (single-user passthrough behind the OCP oauth-proxy). To turn on app-native multi-user + RBAC, set in `vars.local.yaml` and re-run `--tags review-console`:

| Var | Purpose |
|---|---|
| `review_console_require_auth: true` | API enforces sessions / approval gate / RBAC. **Flip last**, after confirming the default admin works. |
| `review_console_relaxed_proxy: true` | oauth-proxy lets the app login + `/api/auth/*` through (needed for non-OCP users). |
| `review_console_default_admin_email` | **Dedicated** break-glass admin (keep distinct from a real person; e.g. `admin@dav.local`). Password from `vault_review_console_default_admin_password` (else `changeme`). |
| `review_console_loadbalancer_enabled: true` + `_ip` | Host externally on a MetalLB IP + `_loadbalancer_port` (e.g. 8843). Requires `require_auth: true`. nginx terminates TLS with a **DNS-01** cert from `review_console_loadbalancer_cert_issuer` (an existing DNS-01 ClusterIssuer; `create_cert: true`). Internal DNS + firewall point the hostname at the MetalLB IP:port. |
| `dav_egress_firewall_enabled: true` | Namespace OVN EgressFirewall: the dav pods may reach only a tight set of `/32`s + the public internet; the rest of RFC1918 (lateral homelab) is denied. Node InternalIPs are **auto-discovered** as `/32`s (`dav_egress_discover_nodes: true`) so the pod can reply to kubelet health probes (omitting them crash-loops the pod, exit 137) **without** opening the whole node subnet — the rest of `10.0.0.0/24` (API VIP, gateway, your other hosts) stays denied. **Edit `dav_egress_allow_cidrs`** (specific `/32`s only) to add a new internal API/MCP endpoint. Verify after deploy: `oc get egressfirewall default -n dav -o jsonpath='{.status.status}'` → `EgressFirewall Rules applied`, the rule list shows node `/32`s (not a `/24`), and the API pod stays `1/1` with 0 restarts. |
| `dav_docs_mcp_lb_enabled: true` (+ `vault_dav_docs_mcp_token`) | **Secure the dav-docs-mcp server** (otherwise its `*.apps` Route serves the whole DCM corpus unauthenticated — see security-audit.md H7). Fronts it with an nginx bearer-token TLS sidecar on a dedicated internal MetalLB IP (`dav_docs_mcp_lb_ip`, default `10.0.90.23`, host `dav_docs_mcp_hostname`), DNS-01 cert, FastMCP bound to `127.0.0.1`, public Route removed. The API self-registers the secured URL + token on boot. **Needs a WATCHED first rollout** (cert issuance + OpenShift-UID-sensitive sidecar). After verifying `https://<host>/sse` returns 401 without the bearer and 200 with it, **drop `10.0.0.70/32`** from `dav_egress_allow_cidrs` and **add `10.0.90.23/32`**. |
| `dav_api_token_audience` / `dav_pipeline_service_account` / `dav_api_networkpolicy_enabled` (all defaulted) | **Engine→API service auth** (managed-UC fetch). Once `require_auth` is on, the engine authenticates its in-cluster `/api/use-cases` fetch with its **ServiceAccount projected token** (audience `dav-api`, validated by the API via TokenReview) — no shared secret. Requires the API SA's `system:auth-delegator` binding (ships in `--tags review-console`) and the projected-token volume on the run-corpus task (`--tags engine`). `dav_pipeline_service_account` defaults to `pipeline` (the OpenShift Pipelines default SA the run pods actually use — **not** `dav-pipeline-sa`); override only if you set a custom `taskRunTemplate.serviceAccountName`. `dav_api_networkpolicy_enabled` adds a defense-in-depth ingress fence so only in-namespace pods reach the API on `:8000`. **Without this, an All-set / managed-UC run silently drops every managed UC (401) and analyzes only corpus matches.** See review-console-design.md §Service-to-service auth. |

**MCP server auth (any server):** in Config → Integrations, an MCP server can carry
a **Bearer token** (stored Fernet-encrypted, masked). DAV sends it on the health
poll (and future tool calls). `openshift-mcp`/`frc-scheduler-mcp` are no longer
seeded (DAV doesn't use them).

**Model endpoints — `*.llm` convention:** local models should point at the
dedicated `*.llm.ocp.roadfeldt.com` router (`10.0.90.20`), not `*.apps`, so the
egress allowlist needn't include the shared apps ingress. `qwen3-32b` and
`qwen36-27b` have `*.llm` routes; **`qwen3-coder-30b` has no `*.llm` route yet** —
create one in `llm-serving` (mirror `qwen3-32b-public`/`qwen36-27b-public`) before
repointing its model in Config → AI Models. Models are UI-managed (no seed).

**First login:** sign in as the default admin → change password → **Users & roles**: create accounts (no password ⇒ emailed activation invite), assign roles, and add yourself a **project** role on each project whose data you need (platform admins see all projects but must be *members* to access data). Roles compose the granular privilege catalog (use-cases / runs / arch-review / enhancement / catalog / models / integrations / repos) — e.g. give a teammate **Project Edit** for full analysis workflow without external-PR or config rights, or build a custom "Run Operator" from `data.read` + `runs.execute`. See [review-console-design.md](review-console-design.md) §RBAC / §Projects for the full model.

---

## Phase 1: Deploy

```bash
cd ${DAV_REPO_DIR}
ansible-playbook ansible/playbook.yaml
```

Type vault password when prompted. The playbook runs through:

1. OpenShift Pipelines operator check (no-op if already installed)
2. Namespace, RBAC, PVCs (`dav-workspace`, `dav-model-cache`)
3. Source ConfigMaps for spec + corpus repos
4. MCP server build + deploy (`dav-docs-mcp`)
5. Engine image build + Tekton task install
6. Tekton pipeline + triggers + event listener + webhook route
7. Review console (UI + API + Postgres)
8. Validation tasks

> **LLM-bound endpoint timeouts (M12+).** The playbook configures three
> layers between the browser and the API with a 600s timeout: the
> OpenShift Route (`haproxy.router.openshift.io/timeout=600s` on
> `review-console-ui-route.yaml.j2`), the oauth-proxy sidecar
> (`--upstream-timeout=600s` on `review-console-ui-deployment.yaml.j2`),
> and the nginx sidecar (`proxy_read_timeout 600s` on the `/api/`
> location in `review-console-ui-nginx-cm.yaml.j2`). This is the
> ceiling for long-running LLM calls — bulk UC extract on a real
> transcript, wizard generate against frontier models, and refine round
> trips — and matches the 600s `httpx` timeout used by
> `uc_assist.extract_bulk`. The three values are currently hardcoded in
> the templates above; edit them in lock-step if your cluster needs a
> different ceiling. Symptom of a too-short timeout: long calls return
> 502 with the only useful diagnostic being `oauth-proxy`'s
> `"timeout awaiting response headers"` log line.

> **Engine env vars worth knowing about (post-M12 follow-ups).** All are
> set on the `dav-run-corpus` Tekton task via `ansible/roles/dav/templates/tekton-tasks/dav-run-corpus.yaml.j2`
> and operator-tunable from there:
>   * **`DAV_STAGE2_TWO_PASS`** — `"1"` (default) runs two-pass analyses
>     (explore → findings → synthesize with MCP re-fetch). Set to `"0"`
>     to fall back to single-pass for A/B comparison or debugging.
>   * **`DAV_MODEL_CONTEXT_LIMIT`** — defaults to `86016`, must match the
>     deployed vLLM `--max-model-len`. The agent uses this to compute
>     `available_for_output` per turn and force-emit a final answer when
>     room is tight, instead of letting vLLM 400 the request.
>   * **`DAV_MODEL_CONTEXT_SAFETY`** — defaults to `256`, a tokenizer-drift
>     cushion. Raise if you observe sporadic 400s near the ceiling.
>   * **`DAV_SPEC_NAMESPACES_FILTER`** — set automatically by the Tekton
>     task from the New Run modal's spec-source per-run filter. Soft
>     enforcement (prompt hint); per-UC `spec_namespaces` in the corpus
>     YAML is the hard-enforced override.
>   * **`DAV_TURNS_MAX_FIELD_BYTES`** — defaults to `262144` (256 KB),
>     the per-field cap on per-turn JSONL records. Bump for stress tests
>     or very verbose models.

(In-cluster vLLM fallback is opt-in via `--tags vllm`; see §1c.)

**Estimated time:** 15-30 minutes. Most of it is image builds (engine, MCP, review console UI/API). If image builds succeed quickly and pods come up, total can be under 15 min.

### 1a — First-time secrets

The `secrets.yaml` task is tagged `never` and doesn't run on a normal invocation. Seed secrets with:

```bash
ansible-playbook ansible/playbook.yaml --tags secrets
```

Verify:

```bash
oc get secret github-webhook-secret -n dav
oc get secrets -n dav | grep -E "review-console|oauth"
```

### 1d — Optional: enable multi-user (LDAP approval + roles)

By default the console is **single-user** with no role gating — every
identity the oauth-proxy passes through is treated as an admin. To gate
access by LDAP group membership and assign roles, supply the optional
`dav-ldap` Secret. The API deployment already mounts it via
`envFrom` (`optional: true`), so you only create/fill the Secret and
restart the API.

**Safety property:** the access gate is a **no-op** until ALL of:
`DAV_LDAP_ENFORCE=true` AND LDAP is configured AND a sync has succeeded.
Configuring LDAP therefore cannot lock you out before you've verified the
approved-user list. Configure first, verify, then flip enforcement on.

```bash
cd ${DAV_REPO_DIR}/review-console/deploy

# 1. Copy the example and fill in real values (LDAP URL, group DN, bind DN/pw,
#    bootstrap admins, etc.). Leave DAV_LDAP_ENFORCE=false for now.
cp dav-ldap-secret.example.yaml dav-ldap-secret.yaml
$EDITOR dav-ldap-secret.yaml

# 2. Apply and restart the API so it picks up the env vars:
oc apply -f dav-ldap-secret.yaml -n dav
oc rollout restart deploy/dav-review-api -n dav
```

`dav-ldap-secret.yaml` is operator-local (don't commit it). Env vars it
carries: `DAV_LDAP_URL`, `DAV_LDAP_BIND_DN`, `DAV_LDAP_BIND_PASSWORD`,
`DAV_LDAP_USER_BASE`, `DAV_LDAP_GROUP_DN`, `DAV_LDAP_USER_ATTR`,
`DAV_LDAP_MAIL_ATTR`, `DAV_LDAP_NAME_ATTR`, `DAV_LDAP_MEMBER_ATTR`,
`DAV_LDAP_START_TLS`, `DAV_LDAP_ENFORCE`, `DAV_LDAP_BOOTSTRAP_ADMINS`.
Set `DAV_LDAP_BOOTSTRAP_ADMINS` to your own oauth username/email so you
remain admin even before the LDAP role mapping resolves.

**Verify before enforcing:**

```bash
# LDAP reachable + a sync has run?
oc exec deploy/dav-review-api -n dav -c api -- curl -sf http://localhost:8000/api/ldap/status

# (optional) force an immediate sync rather than waiting for the 10-min loop:
oc exec deploy/dav-review-api -n dav -c api -- curl -sf -X POST http://localhost:8000/api/ldap/sync
```

In the UI, open **Config → Users & Access** (admin-only): confirm the
expected approved users appear and assign per-user roles
(admin / editor / viewer). Once the list looks right, flip enforcement:

```bash
# Set DAV_LDAP_ENFORCE=true in dav-ldap-secret.yaml, then:
oc apply -f dav-ldap-secret.yaml -n dav
oc rollout restart deploy/dav-review-api -n dav
```

**Verification gate:** `GET /api/me` reports `ldap_enabled: true` and the
correct `role`/`is_admin`/`approved` for your identity; non-approved
accounts are rejected; bootstrap admins still have access.

**Projects (multi-project).** With multi-user enabled, an admin can carve
data into projects from **Config → Users & Access → Projects** (create /
archive, assign members from the LDAP-approved list with per-project
roles). A `default` project is always seeded and all existing data is
backfilled into it, so this is purely additive — no action required if a
single project is enough. The masthead **project switcher** sets the
active project (sent as the `X-DAV-Project` header) and scopes UCs, runs,
sets, results, and cached Review/Enhancement output.

### 1c — Optional: deploy in-cluster vLLM fallback

DAV's engine supports an optional fallback inference endpoint that the
client retries against when the primary errors. The Ansible role ships
a `vllm-tier3` deployment template (NVIDIA GPU node-bound) that you can
deploy as a fallback if you want failover for transient primary outages.

This is **opt-in** — the default deployment does not run vLLM in-cluster.
To deploy:

```bash
# 1. Set the fallback endpoint in vars.local.yaml:
#    inference_fallback_endpoint: "http://vllm-tier3.{{ dav_namespace }}.svc:8000/v1"
#
# 2. Deploy the in-cluster vLLM:
ansible-playbook ansible/playbook.yaml --tags vllm
```

The deployment uses a `nodeSelector` of `nvidia.com/gpu.present: "true"`,
so the pod stays Pending on clusters without a GPU node — harmless but
also non-functional. Verify the GPU node label exists before deploying:

```bash
oc get nodes -l nvidia.com/gpu.present=true
```

If you don't need failover (primary is reliable, or you're OK with
transient primary failures failing UCs), leave `inference_fallback_endpoint`
unset and skip this section. Continue-on-error at the corpus level
(default) means individual UC failures don't block the rest of the run.

### 1b — Verify the deploy

```bash
# All pods up?
oc get pods -n dav
# Expect: dav-docs-mcp, dav-review-api, dav-review-db, dav-review-ui all Running.
# vllm-tier3 only appears if you deployed it explicitly via --tags vllm.

# Pipeline registered?
oc get pipeline.tekton.dev dav-stage2 -n dav
oc get task -n dav
# Expect dav-git-sync and dav-run-corpus tasks.

# Engine→API service auth wired? (only relevant once require_auth is on)
oc get clusterrolebinding dav-review-api-auth-delegator-dav \
  -o jsonpath='{.roleRef.name}{"\n"}'                       # → system:auth-delegator
oc get task dav-run-corpus -n dav -o jsonpath=\
'{.spec.volumes[?(@.name=="dav-api-token")].projected.sources[0].serviceAccountToken.audience}{"\n"}'  # → dav-api
# Prove the TokenReview path from an in-namespace pod (no token=401, valid SA
# token=200, wrong audience=401):
UUID=$(oc exec deploy/dav-review-db -n dav -- psql -U dav_review -d dav_review \
  -tAc "SELECT uuid FROM managed_use_cases LIMIT 1;" | tr -d '[:space:]')
TOK=$(oc create token pipeline -n dav --audience dav-api --duration=10m)
oc exec deploy/dav-review-ui -c nginx -n dav -- sh -c \
  "curl -s -o /dev/null -w '%{http_code}\n' http://dav-review-api:8000/api/use-cases/$UUID;
   curl -s -o /dev/null -w '%{http_code}\n' -H 'Authorization: Bearer $TOK' http://dav-review-api:8000/api/use-cases/$UUID"
# Expect: 401 then 200.

# MCP server healthy?
oc exec -n dav deploy/dav-docs-mcp -- curl -sf http://localhost:8080/health
# Expect: 200 OK with health JSON.

# Webhook route admitted?
oc get route dav-webhook -n dav -o jsonpath='{.spec.host}{"\n"}'
# Expect: ${DAV_WEBHOOK_HOST}

# Workspace PVC is RWX?
oc get pvc dav-workspace -n dav -o jsonpath='{.spec.accessModes}{" / "}{.spec.storageClassName}{"\n"}'
# Expect: ["ReadWriteMany"] / <your RWX storage class>
# If you see ReadWriteOnce, the cluster default is RWO — override
# dav_workspace_pvc_storage_class in vars.local.yaml (see §0.0) and
# re-run the playbook.

# Run-detail metrics endpoint healthy?
# Queries thanos-querier via the API SA bearer token and the
# service-CA bundle ConfigMap mounted in the pod.
oc exec deploy/dav-review-api -n dav -c api -- curl -sf http://localhost:8000/api/metrics/snapshot \
    | python3 -c "import sys,json; d=json.loads(sys.stdin.read()); print('available:', d.get('available'),
                  '· gpus:', len(d.get('gpus',[])), '· vllm_keys:', len((d.get('vllm') or {})),
                  '· errors:', list((d.get('errors') or {}).keys()))"
# Expect: available: True · gpus: <count> · vllm_keys: 8 · errors: []
# If gpus is empty: the AMD GPU exporter isn't publishing (operator not
# installed, DeviceConfig.metricsExporter.enable false, or no GPU nodes).
# If vllm_keys is non-empty but the values are all None: no vLLM
# ServiceMonitor exists yet — that's OK if you haven't deployed inference.
# If errors is non-empty: typically RBAC or TLS — verify the
# dav-review-api SA has the cluster-monitoring-view ClusterRoleBinding
# and the dav-review-service-ca ConfigMap is populated.
```

**Verification gate (mandatory before Phase 2):**
- All expected pods Running
- `dav-stage2` pipeline registered
- MCP `/health` returns 200
- Webhook route admitted (host resolves)
- Workspace PVC is `ReadWriteMany`
- `/api/metrics/snapshot` returns `available: True` with no errors

If any fails, **stop**. Diagnose before proceeding. Common causes:
- Pod ImagePullBackOff → BuildConfig failed; check `oc get builds -n dav`
- MCP unhealthy → spec ConfigMap wrong or git clone failing in init-container; check `oc logs -n dav deploy/dav-docs-mcp -c init-clone`
- Webhook route not admitted → cluster ingress controller issue; check `oc describe route dav-webhook -n dav`
- Workspace PVC is RWO → cluster default class doesn't support RWX. Set `dav_workspace_pvc_storage_class` in `vars.local.yaml` (see §0.0 for class names by provider). Re-run with `--tags namespace`. **Pipeline runs will fail with `cleanup-workspace` Multi-Attach timeouts** if this isn't fixed before triggering a run.
- `/api/metrics/snapshot` returns `available: False` → SA token unreachable; check `oc describe sa dav-review-api -n dav` and the pod's `/var/run/secrets/...` mount.
- `/api/metrics/snapshot` returns errors with `http_403` → ClusterRoleBinding missing; verify `oc get clusterrolebinding dav-review-api-cluster-monitoring-view`.
- `gpus: 0` and you have AMD GPU nodes → metrics-exporter not running; check `oc get pods -n openshift-amd-gpu` and `DeviceConfig.spec.metricsExporter.enable=true`. Recommended ServiceMonitor `interval: 10s` (operator default of 60s is too coarse for the run-detail drawer's 3 s polling).

---

## Phase 2: Smoke Test (BookCatalog Exemplar)

Before pointing at the real DCM corpus, prove the pipeline works end-to-end with a known-good synthetic UC. The two BookCatalog exemplars under `examples/exemplar-ucs/` are designed for this.

### 2.1 — Run via the engine pod (manual, fast)

```bash
# Open a shell in the engine container
oc run -n dav --rm -it \
    --image="image-registry.openshift-image-registry.svc:5000/dav/dav-engine:latest" \
    --restart=Never \
    --serviceaccount=dav-pipeline-sa \
    smoke-test \
    -- /bin/bash

# (now inside the pod)
mkdir -p /tmp/smoke
python -m dav.stages.stage2_analyze \
    --use-case /workspace/dav/examples/exemplar-ucs/exemplar-bookcatalog-register-happy-path.yaml \
    --output /tmp/smoke/analysis.yaml \
    --inference-endpoint ${DAV_INFERENCE_ENDPOINT} \
    --inference-model qwen \
    --mcp-url http://dav-docs-mcp.dav.svc:8080 \
    --mode reproduce \
    --no-enable-thinking \
    --max-tool-calls 30

cat /tmp/smoke/analysis.yaml
```

**Expected wall time (calibrated against dual-R9700 split-layer Q8_0 32B with prompt caching enabled):**
- Reproduce mode (N=1, cache off): ~30-40 min per UC for moderate-complexity UCs (cold prefill on every turn)
- Verification mode (N=3, cache on): ~5-10 min per UC for moderate-complexity UCs

The agent's per-turn latency depends heavily on whether the LLM server's prompt cache is enabled. With cache enabled (verification/explore default), each turn extends the previous request's prompt by a small delta — the KV cache is reused, prefill cost is paid once per UC. With cache disabled (reproduce default), the server re-prefills the full conversation history on every turn, scaling linearly with context: a 50k-token context takes ~5-9 min just to prefill on split-layer 32B.

This is why **reproduce mode is intentionally slow**: byte-identical reruns require cold prefill. Use it for audit exemplars and bisection, not for routine corpus runs. Use verification for everything else.

For a 2-UC BookCatalog smoke test:
- **Verification mode (default, cache on):** ~10-20 min total. Comfortably within the default Tekton PipelineRun 1h timeout.
- **Reproduce mode (cache off):** ~60-80 min total. The default 1h timeout is too short; pass `--pipeline-timeout 24h` on `tkn pipeline start` to avoid mid-run timeouts.

The runbook examples below pass `--pipeline-timeout 24h` unconditionally so the same command works for either mode.

If you want a faster smoke-test feedback loop, run a single UC out of the engine pod via `oc run` ad-hoc (option 2.1 above) — that path can complete one UC in similar time but skips Tekton overhead, and you get clearer engine logs for debugging.

If you don't have `oc run` access to ad-hoc image, alternative is to trigger the full pipeline against the BookCatalog UC (slower but more representative):

### 2.2 — Run via the Tekton pipeline (production path)

```bash
tkn pipeline start dav-stage2 \
    -n dav \
    --workspace name=shared-data,claimName=dav-workspace \
    --param consumer-spec-repo-url=${DAV_SPEC_REPO} \
    --param consumer-spec-repo-branch=main \
    --param consumer-corpus-repo-url=${DAV_REPO} \
    --param consumer-corpus-repo-branch=main \
    --param corpus-uc-subpath=examples/exemplar-ucs \
    --param mode=reproduce \
    --pipeline-timeout 24h \
    --serviceaccount dav-pipeline-sa \
    --use-param-defaults \
    --showlog
```

(Note the corpus parameters point at the DAV repo itself for the smoke test, since the BookCatalog exemplars live there. After smoke test, switch to the real DCM corpus.)

**Expected:** PipelineRun goes through `cleanup-workspace` → `sync-spec` ∥ `sync-corpus` → `run-corpus`. The cleanup task wipes any prior `spec/` and `corpus/` directories from the shared PVC; the sync tasks fresh-clone in parallel; then run-corpus iterates the UCs. Two analyses written to the workspace under `/results/<run-id>/analyses/`. Both should have non-error verdicts.

To inspect after:

```bash
# Find the latest PipelineRun
LATEST_PR=$(oc get pipelinerun -n dav --sort-by=.status.startTime -o name | tail -1)
oc describe -n dav $LATEST_PR

# Tekton's `tkn pr logs` shows logs:
tkn pr logs -f $(echo $LATEST_PR | cut -d/ -f2) -n dav
```

### 2.3 — Verification gate

The smoke test passed if:
- ✅ The reproduce-mode run completes without runner errors
- ✅ The output Analysis YAML validates against the schema (no parse errors when re-loading it)
- ✅ The verdict is plausible (`supported` for happy-path, `partially_supported` or `not_supported` for policy-violation)
- ✅ MCP tool calls appear in agent logs (the agent grounded its analysis in spec content)
- ✅ Wall time is under 15 min for a single UC at reproduce mode

If any of these fail, **diagnose before Phase 3**. Common smoke-test failure modes:

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| MCP tool calls fail with `connection refused` | DNS or service routing in `dav` namespace | Check `oc get svc -n dav dav-docs-mcp`; service should expose port 8080 |
| Agent runs but analysis has no `components_required` etc. | Prompt isn't generating valid output (model mismatch, thinking-mode token leak) | Confirm `--no-enable-thinking` is set; check raw agent output in logs |
| JSON schema validation fails on output | Model returning malformed JSON | Increase `--max-tool-calls` if it's running out before producing final answer; or check for guided-JSON support on the inference endpoint |
| Engine crashes on import | Image was built against a broken commit | `oc get builds -n dav`; a merge to `main` rebuilds it within 10 minutes (`dav-build-on-merge`); to rebuild now: `oc start-build dav-engine -n dav`, or from a working tree `ansible-playbook ... --tags engine` |
| Wall time > 30 min | Inference endpoint slow or saturated | `curl ${DAV_INFERENCE_ENDPOINT}/models` from inside a cluster pod (`oc rsh` then curl); check llama.cpp is responsive |

---

## Phase 3: Webhook Setup

Real run will be triggered by webhook on push/PR to the corpus repo. Set this up before the run.

### 3.1 — Get the webhook URL

```bash
oc get route dav-webhook -n dav -o jsonpath='https://{.spec.host}{"\n"}'
# Expected: https://${DAV_WEBHOOK_HOST}
```

### 3.2 — Get the webhook secret

```bash
ansible-vault view ansible/inventory/group_vars/all/vault.yaml | grep github_webhook_secret
# Or from the running secret:
oc get secret github-webhook-secret -n dav -o jsonpath='{.data.secret}' | base64 -d; echo
```

### 3.3 — Configure the webhook on GitHub

For `${DAV_CORPUS_REPO}`:

1. GitHub repo → Settings → Webhooks → Add webhook
2. **Payload URL:** `https://${DAV_WEBHOOK_HOST}`
3. **Content type:** `application/json`
4. **Secret:** paste the value from 3.2
5. **SSL verification:** Enable
6. **Events:** Just the push event, OR push + pull_request if you want both
7. **Active:** ✅
8. Save

### 3.4 — Verify webhook delivery

GitHub → Webhooks → click the new hook → Recent Deliveries tab.

Trigger a delivery (push a tiny commit to the corpus, or click "Redeliver" on the test ping):

```bash
cd ${DAV_CORPUS_DIR}
echo "" >> README.md  # trivial change
git commit -am "Trigger webhook delivery test"
git push
```

Expected:
- GitHub side: green checkmark, response 200
- Cluster side: `oc get pipelinerun -n dav --sort-by=.status.startTime` shows a new PR with `generateName: dav-stage2-`

If GitHub shows a 401, the secret is wrong (re-check the vault value matches what you put in GitHub). If 5xx, the EventListener pod is having trouble — `oc logs -n dav deploy/el-dav-repo-listener`.

**Don't proceed to Phase 4 until webhook delivery returns 200 and a PipelineRun starts.**

---

## Phase 4: Real Run

Real run = full DCM corpus, verification mode (N=3), all-criteria-on success target.

### 4.1 — Confirm the corpus state

```bash
cd ${DAV_CORPUS_DIR}
git pull
ls use-cases/        # Or whatever subdirectory holds the UCs
cat dav-version.yaml # Confirm 1.0.0 from Phase 0.2

# Validate locally before deploying
cd ${DAV_REPO_DIR}
python <<'EOF'
import yaml
from pathlib import Path
from dav.core.use_case_schema import UseCase
from dav.core.consumer_profile import get_generic_reference_profile

p = get_generic_reference_profile()
corpus = Path("${DAV_CORPUS_DIR}/use-cases")
for path in sorted(corpus.glob("*.yaml")):
    if path.name == "README.yaml":
        continue
    with open(path) as f:
        data = yaml.safe_load(f)
    uc = UseCase.from_dict(data)
    errors = uc.validate(p)
    print(f"{'OK' if not errors else 'FAIL'} {path.name}")
    for e in errors:
        print(f"   - {e}")
EOF
```

If any UC fails validation, fix the corpus before running. Validation failure during the run wastes inference time (each UC starts before realizing schema is wrong).

### 4.2 — Trigger the run

**Option A: Manual `tkn`** (recommended for first real run, even with webhook configured — gives you direct visibility and explicit param control):

```bash
tkn pipeline start dav-stage2 \
    -n dav \
    --workspace name=shared-data,claimName=dav-workspace \
    --param consumer-spec-repo-url=${DAV_SPEC_REPO} \
    --param consumer-spec-repo-branch=main \
    --param consumer-corpus-repo-url=${DAV_CORPUS_REPO} \
    --param consumer-corpus-repo-branch=main \
    --param mode=verification \
    --param sample-count=3 \
    --pipeline-timeout 24h \
    --serviceaccount dav-pipeline-sa \
    --use-param-defaults \
    --showlog
```

**Option B: Webhook trigger** — push a commit to the corpus repo. Useful for the operational pattern but provides less visibility into params.

### 4.3 — Monitor the first 30 minutes

The run-loop usually goes: kick off, first 2-3 UCs complete, surface any operational bugs, run continues. Watch for:

```bash
# In one terminal — follow the PipelineRun logs
LATEST_PR=$(oc get pipelinerun -n dav --sort-by=.status.startTime -o name | tail -1)
tkn pr logs -f $(echo $LATEST_PR | cut -d/ -f2) -n dav

# In another terminal — watch pod status
watch -n 5 'oc get pods -n dav -l tekton.dev/pipelineRun'

# Check inference endpoint isn't getting wedged
watch -n 30 'curl -sf ${DAV_INFERENCE_ENDPOINT}/models | head -c 100; echo'
```

**Triage triggers — when to abort vs let it finish:**

| Signal | Action |
|--------|--------|
| First UC takes > 60 min wall time | **Abort.** Inference endpoint is slow or hung. Investigate before retrying. |
| Multiple UCs in a row produce schema-validation errors | **Abort.** Output format is broken; running 6 more UCs won't fix it. |
| Single UC fails with traceback in `failures/` but next one succeeds | **Let it finish.** Per-UC failure isolation is working as designed. |
| Wall time creeping but UCs completing | **Let it finish.** Variance is normal for verification mode. |
| MCP timeout on a specific UC | **Let it finish unless it repeats.** One timeout is transient; three in a row means MCP is wedged. |
| EventListener / pipeline pod restart mid-run | **Abort and investigate.** Pipeline interruption corrupts run state. |

To abort cleanly:

```bash
tkn pr cancel $(echo $LATEST_PR | cut -d/ -f2) -n dav
```

### 4.4 — Capture findings

When the run completes, capture results:

```bash
LATEST_PR=$(oc get pipelinerun -n dav --sort-by=.status.startTime -o name | tail -1)

# Get the workspace PVC and copy results out
# (DAV writes to /workspace/runs/<run-id>/ inside the pod)
RUN_POD=$(oc get pod -n dav -l tekton.dev/pipelineRun=$(basename $LATEST_PR) -o name | head -1)

# Find the run-id
RUN_ID=$(oc exec -n dav $RUN_POD -- ls /workspace/runs | head -1)

# Copy results to your laptop
mkdir -p ~/dav-runs/$RUN_ID
oc cp -n dav $(echo $RUN_POD | cut -d/ -f2):/workspace/runs/$RUN_ID/ ~/dav-runs/$RUN_ID/

# Inspect
cat ~/dav-runs/$RUN_ID/run-summary.yaml
ls ~/dav-runs/$RUN_ID/analyses/
ls ~/dav-runs/$RUN_ID/failures/   # ideally empty
```

### 4.5 — Findings template

For each UC, capture:

| UC | Verdict | Confidence | Notable gaps | Wall time | Anomalies |
|----|---------|------------|--------------|-----------|-----------|
| uc001 | supported | high | — | 12m | none |
| uc008 | partially_supported | medium | atomic onboarding undefined | 38m | sample-vote 2:1 |
| ... | | | | | |

Plus per-run summary:
- **Total wall time:** (sum from `run-summary.yaml`)
- **Successful UCs:** N/total
- **Failed UCs:** list with error from `failures/`
- **Verdict distribution:** how many `supported` / `partially_supported` / `not_supported`
- **Compared to Phase 1a/1b prior:** verdicts shifted? Stayed stable?
- **Surprises:** anything the analyzer found you didn't expect; anything it missed that you did expect

That's the structured artifact this whole arc was building toward — the per-UC architectural findings against the current DCM spec, with confidence calibrated by ensemble vote.

### 4.6 — Specific UC to scrutinize: `uc008`

You flagged `uc008` (atomic onboarding) earlier as a real architectural gap surfaced in Phase 1b, queued behind migration. The run will produce a fresh analysis. Compare:

- **Phase 1b finding:** partial support, medium confidence, gap = compound onboarding model not specified
- **Fresh run finding:** ?

If the fresh run agrees, the gap is real and stable across analyzer iterations — strong signal to address in DCM spec work. If it disagrees, that's interesting too — figure out why before treating it as ground truth.

---

## Phase 5: After the Run

Decisions for what comes next based on what the run surfaced.

### If the run succeeded cleanly

- Architectural findings are the deliverable. Write them up against your DCM spec workstream priorities.
- Tag the corpus with the version that ran (`git tag -a dav-run-2026-04-25 -m "Full DCM corpus run, verification mode"`) so future runs have a reference point.
- Decide if you want this run scheduled (cronjob → tkn pipeline start) or only PR-triggered (webhook).

### If the run surfaced bugs (most likely outcome)

- Fix the bug in the relevant code path
- Merge the fix; `dav-build-on-merge` rebuilds the affected image within 10 minutes. To deploy an unmerged tree: `ansible-playbook ... --tags engine` for engine fixes, `--tags mcp` for MCP fixes
- Re-run

### If wall time was way off the estimate

- Profile inference endpoint independently — `curl` directly to llama.cpp with a sample prompt, measure latency
- Consider mode change: maybe `reproduce` (N=1) is enough for regression and verification (N=3) is overkill for routine runs
- Or: corpus is bigger than estimated; budget accordingly

### If verdicts disagree with Phase 1a/1b prior

- Read the disagreeing analyses carefully. Did the prompt change between then and now? (Check `STAGE2_PROMPT_VERSION` in the analyses.) Did the spec content change? Did the model change?
- One disagreement is interesting; multiple disagreements signal a calibration drift. Re-baseline if needed.

---

## Quick reference: full command list

If you just want the commands inline without prose:

```bash
# Phase 0
cp ansible/inventory/group_vars/all/vars.local.yaml.example \
   ansible/inventory/group_vars/all/vars.local.yaml
$EDITOR ansible/inventory/group_vars/all/vars.local.yaml   # fill in 6 required vars
ansible-vault edit ansible/inventory/group_vars/all/vault.yaml
echo "your-vault-password" > .vault_pass && chmod 600 .vault_pass
cd ${DAV_CORPUS_DIR}
echo -e "consumer_id: dcm\nconsumer_version: 1.0.0" > dav-version.yaml
git add dav-version.yaml && git commit -m "Add dav-version.yaml" && git push
cd -
# Replace with your actual primary inference endpoint URL
curl -sf "$(grep inference_primary_endpoint ansible/inventory/group_vars/all/vars.local.yaml | awk -F'"' '{print $2}')/models"
oc whoami

# Phase 1
ansible-playbook ansible/playbook.yaml
ansible-playbook ansible/playbook.yaml --tags secrets
oc get pods -n dav
oc get pipeline.tekton.dev dav-stage2 -n dav
oc exec -n dav deploy/dav-docs-mcp -- curl -sf http://localhost:8080/health
oc get route dav-webhook -n dav

# Phase 2 (smoke test, manual run)
oc run -n dav --rm -it --image="image-registry.openshift-image-registry.svc:5000/dav/dav-engine:latest" --restart=Never --serviceaccount=dav-pipeline-sa smoke-test -- /bin/bash
# (inside pod)
python -m dav.stages.stage2_analyze --use-case /workspace/dav/examples/exemplar-ucs/exemplar-bookcatalog-register-happy-path.yaml --output /tmp/smoke.yaml --inference-endpoint ${DAV_INFERENCE_ENDPOINT} --inference-model qwen --mcp-url http://dav-docs-mcp.dav.svc:8080 --mode reproduce --no-enable-thinking --max-tool-calls 30

# Phase 3 (webhook setup is GitHub UI work; commands here are verification only)
oc get route dav-webhook -n dav -o jsonpath='https://{.spec.host}{"\n"}'
oc get secret github-webhook-secret -n dav -o jsonpath='{.data.secret}' | base64 -d

# Phase 4 (real run)
tkn pipeline start dav-stage2 -n dav \
    --workspace name=shared-data,claimName=dav-workspace \
    --param consumer-spec-repo-url=${DAV_SPEC_REPO} \
    --param consumer-spec-repo-branch=main \
    --param consumer-corpus-repo-url=${DAV_CORPUS_REPO} \
    --param consumer-corpus-repo-branch=main \
    --param mode=verification \
    --param sample-count=3 \
    --pipeline-timeout 24h \
    --serviceaccount dav-pipeline-sa --use-param-defaults --showlog
```

---

## Pre-deploy static checks (v0.19.1+)

Before a `--tags review-console` deploy that touches the UI, run the UI lint — it catches
undefined-reference bugs (`ReferenceError`) that `node --check` does NOT (e.g. a handler
calling a non-existent function):

```sh
./review-console/ui/lint.sh   # node --check + eslint no-undef on the inline JS
```

For Python: `python3 -c "compile(open('review-console/api/app/main.py').read(),'main.py','exec')"`.

## Post-deploy validation (v0.19.0+)

After a `--tags review-console` deploy, run the in-pod smoke harness — it exercises the
real code against the live DB + run-workspace PVC; all write tests run in a throwaway
project that is deleted (CASCADE) so production data is untouched:

```sh
POD=$(oc get pods -n dav -o name | grep review-api | grep -v build | head -1 | cut -d/ -f2)
oc cp review-console/api/validation/qa_validate.py "dav/$POD:/tmp/qa_validate.py"
oc exec -n dav "$POD" -- python3 /tmp/qa_validate.py   # expect "N PASS / 0 FAIL"
```

**Build dependency (v0.19.0):** the API image **vendors the engine's analysis comparator**
(`engine/src/dav/evaluator/compare.py`) at build time into `app/_vendor/compare.py` (an
Ansible step in `roles/dav/tasks/review_console.yaml`, single source in `engine/`). The
monorepo always has `engine/` alongside `review-console/`, so no extra action is needed —
but a deploy from a partial checkout missing `engine/` would skip the comparator (the
static-A/B endpoint then returns 503; the app still boots — the import is guarded).
