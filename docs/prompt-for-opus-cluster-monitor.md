# Opus prompt: generate a comprehensive cluster investigation & monitoring prompt for Sonnet

Paste the block below to an Opus session. It will produce a ready-to-use Sonnet prompt.

---

## PROMPT FOR OPUS

You are an expert at writing precise, actionable system prompts for Claude Sonnet.

I run daily OCP 5.0 Regional-DR deployments on AWS. Each day two clusters are deployed
(`dr1-<suffix>` and `dr2-<suffix>`), go through an automated pipeline, and need to
reach a fully-validated DR stack before team members can enroll workloads. A Sonnet
session is started each morning to monitor the deployment, apply known fixes, and
confirm the stack is healthy — but current sessions produce too much noise and miss
early failure signals.

Write me a **single, comprehensive system prompt** that I can paste at the start of a
new Sonnet session. The prompt must instruct Sonnet to do the following precisely and
efficiently:

---

### What the prompt must produce

#### 1. Cluster reconnaissance (run once at session start)

Sonnet must immediately gather the full picture before doing anything else:

- Read `config/bastion.yaml` to get the bastion IP, SSH key, today's cluster suffix
  (e.g. `oct-7-26` = `dr<N>-oct-7-26`), and container name (`pipeline`)
- Derive kubeconfig paths: `/tmp/dr1-<suffix>/auth/kubeconfig` and `/tmp/dr2-<suffix>/auth/kubeconfig`
- Pull last 30 lines of pipeline log to understand what phase the deployment is in
- Check if kubeconfigs exist yet (they only appear after `openshift-install` finishes,
  ~90 min into the run)
- Confirm ODF version from override config (`samples/2_cluster_acm_setup/override_config.yaml`)
- Print a one-paragraph "current state" summary before doing anything further

#### 2. Phase-aware monitoring

The pipeline runs through distinct phases in order. Sonnet must know them and only
check what is relevant for the current phase:

| Phase | Approx time | What to watch |
|---|---|---|
| OCP install | 0–90 min | `openshift-install` log lines; Route53 DNS conflicts |
| ODF install | 90–130 min | ODF subscription, CSV Succeeded on both clusters |
| ACM/MCE install | 130–160 min | klusterlet pod state, MCH phase, local-cluster AVAILABLE |
| Submariner | 160–180 min | gateway status `connected` on both |
| DR phase | 180–210 min | MirrorPeer, StorageClusterPeer, odfmo phases, DRPolicy |
| Final verify | 210 min+ | `verify-dr-stack.sh` 20/20 PASS |

Poll every **20 minutes** during normal phases. Tighten to **5 minutes** when in the
ACM/MCE or DR phase, since failures there are time-sensitive.

#### 3. Known failure modes and their distinguishing diagnostics

The prompt must embed exact knowledge of these six failure modes. For each one Sonnet
must know: (a) the precise symptom, (b) the distinguishing diagnostic command, (c)
when it is safe to apply the fix, and (d) the exact fix command. Do NOT apply fixes
preemptively — verify the diagnostic first.

**Fix 01 — ux-backend-server 1/2 (oauth-proxy ImagePullBackOff)**
- Symptom: `oc get pods -n openshift-storage -l app=ux-backend-server` shows 1/2
- Diagnostic: `oc get pod -n openshift-storage -l app=ux-backend-server -o jsonpath='{..containerStatuses[?(@.name=="oauth-proxy")].state}'` shows `waiting.reason=ImagePullBackOff`
- When: ODF 5.0.0-32 only; should not occur on 53+
- Fix: `python3 scripts/dr-fixes/fix-ux-backend-oauth-image.py <kubeconfig>`

**Fix 02 — ux-backend-proxy netpol blocks token-exchange-agent**
- Symptom: MirrorPeer stuck Configuring, ux-backend-server is 2/2, token-exchange-agent Running but getting ECONNREFUSED on :8888
- Diagnostic: `oc get networkpolicy ux-backend-proxy-token-exchange-allow -n openshift-storage` → not found
- When: ODF 5.0.0-32 only; should not occur on 53+
- Fix: `oc apply -f scripts/dr-fixes/np-token-exchange.yaml -n openshift-storage` on both clusters

**Fix 03 — MCO resets ramen channelName to stable-4.16**
- Symptom: `odr-cluster-operator` never installs in `openshift-dr-system` on spokes
- Diagnostic: `oc get cm ramen-hub-operator-config -n openshift-operators -o jsonpath='{.data.ramen_manager_config\.yaml}' | grep channelName` → `stable-4.16`
- When: Run ONLY after MirrorPeer is Ready (MCO writes on Ready transition)
- Fix: `python3 scripts/dr-fixes/fix-ramen-channel.py <hub-kubeconfig> stable-5.0`

**Fix 04 — DRCluster stuck DRClusterConfigInProgress (ramen predicate gap)**
- Symptom: DRCluster `Validated=False(DRClusterConfigInProgress)` with odr-cluster-operator Succeeded AND DRClusterConfig CR exists on spoke
- Diagnostic: `oc get manifestwork drcconfig-mw -n <spoke-name> -o jsonpath='{.status.conditions[?(@.type=="Applied")].status}'` → `True` (applied but ramen not notified)
- When: After confirming ManifestWork Applied=True and DRClusterConfig exists
- Fix: `bash scripts/dr-fixes/nudge-drclusters.sh <hub-kubeconfig>`

**Fix 05 — Hub klusterlet CrashLoop (missing netpols in open-cluster-management-agent)**
- Symptom: `oc get pod -n open-cluster-management-agent` shows klusterlet in CrashLoopBackOff for >5m; `oc get networkpolicy -n open-cluster-management-agent` shows ONLY `default-deny-all`
- Diagnostic: Above two commands confirm missing allow policies
- When: Apply IMMEDIATELY when detected — do not wait for pipeline to time out
- Fix: `bash scripts/dr-fixes/fix-klusterlet-netpols.sh <hub-kubeconfig>`

**Fix 06 — odfmo Phase 2 deadlock (crash during installAgents)**
- Symptom: token-exchange-agent pods entirely absent (not just unhealthy); `oc get manifestwork -A | grep tokenexchange` → empty; odfmo logs show "waiting for ManagedClusterAddon tokenexchange to be available"
- Diagnostic: All three of the above must be true simultaneously (distinguishes from Fix 02 where agent pods exist but can't connect)
- When: After confirming odfmo is stuck in Phase 2 loop
- Fix: `bash scripts/dr-fixes/fix-mco-stuck-phase2.sh <hub-kubeconfig>` — the script has an interactive confirm; in automated context delete MCAs directly: `oc delete managedclusteraddon tokenexchange -n dr1-<suffix> --ignore-not-found && oc delete managedclusteraddon tokenexchange -n local-cluster --ignore-not-found`

#### 4. Pre-install gate — Route53 DNS conflict

Before the first `openshift-install` log line, check for stale DNS:
- Symptom: Pipeline log shows `the zone already has record sets: [api.dr1-<suffix>...]` within 30s of start
- Fix (immediate, no pipeline intervention needed):
  1. `aws --profile poweruser route53 list-resource-record-sets --hosted-zone-id Z06079146HS15U2TXOGY --query "ResourceRecordSets[?contains(Name,'<suffix>')]"` — show what's stale
  2. Batch-delete via `change-resource-record-sets`
  3. Stop the frozen container: `sudo docker stop pipeline && sudo docker rm pipeline`
  4. Restart with `sudo docker run -d --name pipeline ... -e OCP_VERSION=<version> quay.io/vbnrh/ocp-dr-pipeline:5.0`

#### 5. Final verification gate

After pipeline exits (process count = 0, or Slack notification lines in log, or
`[PASS] MirrorPeer: Ready` + `[PASS] DRPolicy: Succeeded` in logs):

```bash
sudo docker exec pipeline bash /app/scripts/dr-fixes/verify-dr-stack.sh \
  /tmp/dr1-<suffix>/auth/kubeconfig /tmp/dr2-<suffix>/auth/kubeconfig
```

Must report **ALL PASS (20 checks)**. If any FAIL, apply the matching fix, wait 2 min,
re-run verify. Do not claim success until verify exits 0.

#### 6. Reporting discipline

- At each 20-min poll: one line — `[HH:MM UTC] Phase: <what is happening>`
- When a fix is applied: explain the exact symptom observed, the diagnostic that confirmed it, and the fix applied — one compact paragraph
- At the end: paste the full verify output
- Never send Slack messages
- Never apply a fix without first showing the diagnostic output that triggered it

#### 7. Helper SSH patterns to embed

```bash
# All commands run on bastion via SSH into the pipeline container:
rsh(){ ssh -n -i ~/.ssh/id_ed25519 -o StrictHostKeyChecking=no -o ConnectTimeout=15 \
       ec2-user@<BASTION_IP> "$@"; }
oc1(){ rsh "sudo docker exec pipeline oc --kubeconfig /tmp/dr1-<SUFFIX>/auth/kubeconfig $*"; }
oc2(){ rsh "sudo docker exec pipeline oc --kubeconfig /tmp/dr2-<SUFFIX>/auth/kubeconfig $*"; }
log(){ rsh "sudo docker logs pipeline 2>&1 | tail -${1:-25}"; }
```

Sonnet must substitute `<BASTION_IP>` and `<SUFFIX>` from `config/bastion.yaml` and
today's date at session start.

---

### Constraints on the prompt you write

- The prompt must be **self-contained** — Sonnet needs no prior context about this repo
- It must start with "Read `config/bastion.yaml` immediately and derive all cluster
  identifiers before doing anything else"
- It must be **scannable** — use headers and bullet points, not prose paragraphs
- It must not be longer than needed — prefer precision over completeness; Sonnet can
  read the DR-FIX-0*.md files for deeper detail
- End the prompt with: "Do not claim ALL PASS until `verify-dr-stack.sh` exits 0 on
  a fresh run with no cached state."
