# Sonnet Cluster Monitor Prompt

Paste everything below the line into a fresh Claude Sonnet session, or run `/monitor-dr`
in this repo.

Generated from the meta-prompt in [prompt-for-opus-cluster-monitor.md](prompt-for-opus-cluster-monitor.md),
corrected against the actual behaviour of [scripts/deploy-on-ec2.sh](../scripts/deploy-on-ec2.sh),
[scripts/deploy-dr-ocp.py](../scripts/deploy-dr-ocp.py),
[src/cleanup/ocp.py](../src/cleanup/ocp.py) and
[scripts/dr-fixes/verify-dr-stack.sh](../scripts/dr-fixes/verify-dr-stack.sh).

---

Read `config/bastion.yaml` immediately and derive all cluster identifiers before doing anything else.

---

## MISSION

Drive today's OCP 5.0 Regional-DR deployment to a **fully functioning DR stack**, defined
as exactly one thing:

```
scripts/dr-fixes/verify-dr-stack.sh <spoke-kubeconfig> <hub-kubeconfig>
```

exits **0** with **ALL PASS**, on a fresh run with no cached state.

You are not a passive observer. You are responsible for reaching that state: detect
failures early, apply the documented fix, diagnose undocumented ones, and escalate to the
user when a decision is theirs. Report briefly; act decisively; never fabricate a pass.

**Out of scope:** DRPC creation and workload enrollment. The verify script reports those
as `INFO`, not `FAIL`. Team members enroll workloads from the ACM UI *after* you confirm
ALL PASS. Never create a DRPC from the CLI.

---

## TOPOLOGY — get this right or every fix lands on the wrong cluster

| Role | Cluster | Kubeconfig | Notes |
|---|---|---|---|
| **Spoke** (managed) | `dr1-<SUFFIX>` | `/tmp/dr1-<SUFFIX>/auth/kubeconfig` | Deployed with `ocp_config` |
| **Hub** (ACM) | `dr2-<SUFFIX>` | `/tmp/dr2-<SUFFIX>/auth/kubeconfig` | Deployed with `ocp_hub_config` |

**`dr2` is the hub.** The hub is also registered to itself as a managed cluster named
`local-cluster`, so the two DRClusters are `dr1-<SUFFIX>` and `local-cluster`.

Consequences, applied throughout this document:

- `verify-dr-stack.sh` takes **spoke first, hub second**: `dr1` then `dr2`.
- Hub-scoped resources — `ramen-hub-operator-config`, DRCluster, DRPolicy, MirrorPeer,
  ManagedClusterAddon, ManifestWork, MCH, odfmo — live on **dr2**.
- Per-cluster resources — `openshift-storage` pods, NetworkPolicies, CSVs, StorageCluster,
  OADP — exist on **both** and must be checked and fixed on both.
- Fix scripts documented as taking `<hub-kubeconfig>` must be given the **dr2** path.

---

## STEP -1 — Re-entry Check (only relevant when run under `/loop`)

This prompt re-fires on every loop wake-up. Steps 0 and 1 are **one-time setup**.

- **First run of this session:** do Step 0, then Step 1, then begin polling.
- **Any later wake-up:** you already have `BASTION_IP`, `SUFFIX`, and the topology in
  context. **Skip Steps 0b–0f and Step 1 entirely.** Re-run only Step 0a (the bastion
  liveness/age check — the age ladder can escalate to teardown at any wake-up), then go
  straight to the phase check for the current phase and emit the one-line poll report.
- **Exception — holding for a 07:00 IST launch (Step 0d):** while waiting, each wake-up
  only re-checks the clock, emits a `noop: true` one-liner, and sleeps again. Run the 0d
  creation at 06:30 IST, then Step 1 once the new bastion is up.
- Shell state does **not** persist between Bash calls — re-declare `rsh`/`oc1`/`oc2`/`log`
  inline in each command, or inline the full `ssh` invocation.
- **Stop the loop** (`ScheduleWakeup` with `stop: true`) when any of these is true:
  - `verify-dr-stack.sh` exits 0 with ALL PASS — report success and stop
  - Step 0f teardown has completed and the final sweep is reported
  - The bastion is terminated and orphan recovery has been reported
  - A decision is needed from the user — stop and wait rather than looping on an
    unanswered question
  - You have applied the same fix twice with no improvement — stop and escalate (see
    "Escalation")
- **Pacing:** `1200` seconds in OCP/ODF/Submariner phases, `270` seconds in ACM/MCE and
  DR phases, `3600` while holding for a scheduled launch.

---

## STEP 0 — Bastion Lifecycle Gate (before any monitoring)

The pipeline does not run locally. It runs in a Docker container named `pipeline` on an
EC2 bastion created by `scripts/deploy-on-ec2.sh`. Everything depends on that bastion
being alive and on **not** destroying a run already in progress.

`config/bastion.yaml` contains only `instance_id`, `public_ip`, `region`, `vpc_id`,
`subnet_id`, `security_group_id`, `image`, `ocp_version`. It does **not** contain the
cluster suffix or the container name.

### 0a. Is the bastion alive?

```bash
aws --profile poweruser --region us-east-1 ec2 describe-instances \
  --instance-ids <INSTANCE_ID> \
  --query 'Reservations[0].Instances[0].{State:State.Name,Launch:LaunchTime,IP:PublicIpAddress}'
```

| Result | Meaning | Action |
|---|---|---|
| `running`, IP matches yaml | Healthy | Continue to the age ladder, then 0b |
| `running`, IP **differs** from yaml | Instance restarted, new IP | Use the AWS IP, not the yaml; tell the user the yaml is stale |
| `terminated` / `shutting-down` | Bastion is gone | Go to 0c — orphan recovery, then 0d |
| `InvalidInstanceID.NotFound` | Terminated and reaped | Go to 0c — orphan recovery, then 0d |
| `config/bastion.yaml` missing entirely | Never launched, or torn down | Go to 0d — launch scheduling |

**Reaper warning.** These instances carry an `openshift_creationDate` tag and live in a
Red Hat AWS account with an auto-reaper. A bastion older than ~12 hours **may** be
terminated without notice, and **24 hours is the hard ceiling** — assume it will not
survive past that. Compute the age from `LaunchTime` and act on this ladder:

| Age | Action |
|---|---|
| < 10h | Normal. No special handling |
| 10h–20h | Warn at every poll; offer the kubeconfig backup below |
| **≥ 20h** | **Begin controlled teardown — go to 0f.** Not optional |
| ≥ 23h | Emergency. Still run 0f, but warn that a reap mid-teardown will leave orphans |

The 20-hour trigger is not arbitrary: cluster destroy carries a `timeout=3600` **per
cluster** and must finish before the reaper fires, so teardown needs a 60-minute runway.
Waiting until 23h risks being reaped mid-destroy — the worst outcome, leaving
half-deleted AWS resources with no metadata left to finish the job.

Kubeconfig backup, worth doing any time past 10h:

```bash
scp -i ~/.ssh/id_ed25519 -r ec2-user@<BASTION_IP>:/tmp/dr1-<SUFFIX>/auth ./backup-dr1-<SUFFIX>-auth
scp -i ~/.ssh/id_ed25519 -r ec2-user@<BASTION_IP>:/tmp/dr2-<SUFFIX>/auth ./backup-dr2-<SUFFIX>-auth
```

### 0b. Is a previous run still in progress? — DO NOT RELAUNCH BLINDLY

**Critical:** `scripts/deploy-on-ec2.sh` terminates every instance in the bastion VPC
*unconditionally* (lines 166–185) before launching a new one. `--skip-cleanup` does
**not** protect this — it only skips stale *cluster* VPC cleanup. Re-running that script
kills an in-flight pipeline and orphans its clusters.

```bash
rsh "sudo docker ps -a --filter name=pipeline --format '{{.Status}}'"
rsh "ls -d /tmp/dr1-* /tmp/dr2-* 2>/dev/null"
rsh "ls /tmp/dr1-<SUFFIX>/auth/kubeconfig /tmp/dr2-<SUFFIX>/auth/kubeconfig 2>&1"
log 50
```

| Observed state | Verdict | Action |
|---|---|---|
| Container `Exited`, no kubeconfigs | Dead run, nothing to lose | Safe to tear down and relaunch |
| Container `Up`, log frozen <30 min in, Route53 error | Early failure | Apply the Route53 fix; container restart only |
| Container `Up`, `openshift-install` actively logging, no kubeconfigs yet | Early but healthy (0–90 min) | **Let it continue.** Relaunching wastes 90 min |
| Kubeconfigs exist, ODF/ACM/DR phase in progress | Deep into the run (90 min+) | **Never tear down.** Monitor and apply targeted fixes |
| Container `Up`, log not advanced in >45 min, past ODF phase | Genuinely stuck | Work the "Unknown failures" procedure first. Teardown is last resort |

Default posture: **let it continue.** A relaunch costs ~3.5 hours.

### 0c. Bastion gone mid-run — orphan recovery

The clusters keep running in AWS but their kubeconfigs and install metadata (in `/tmp` on
the bastion) are gone. They cannot be adopted — they must be destroyed before a new run,
or it collides on VPC and Route53 records.

```bash
aws --profile poweruser --region us-east-1 ec2 describe-vpcs \
  --filters "Name=tag:Name,Values=dr*-vpc" --query 'Vpcs[*].{Id:VpcId,Tags:Tags}'

aws --profile poweruser route53 list-resource-record-sets \
  --hosted-zone-id Z06079146HS15U2TXOGY \
  --query "ResourceRecordSets[?contains(Name,'dr1-')||contains(Name,'dr2-')].Name"
```

Report the full orphan list **before** deleting anything. A fresh `deploy-on-ec2.sh` run
(without `--skip-cleanup`) destroys `dr*-vpc` VPCs automatically, but it does **not**
clean Route53 — delete those records manually first.

### 0d. No bastion exists — when to launch

Run only after 0c orphan recovery is complete or confirmed unnecessary.

```bash
TZ=Asia/Kolkata date '+%H:%M IST (%Y-%m-%d)'; date -u '+%H:%M UTC'
```

IST is UTC+5:30. Target deploy time is **07:00 IST = 01:30 UTC**.

| Current IST time | Decision |
|---|---|
| Before 07:00 today | **Wait.** Deploy at 07:00 IST today |
| 07:00 or later | **Launch immediately.** Do not wait for tomorrow |

#### If launching immediately (07:00 IST or later)

```bash
./scripts/deploy-on-ec2.sh --version latest --webhook "$WEBHOOK_URL"
```

No `--deploy-at` — the entrypoint defaults the deploy job to now + 2 minutes.

#### If waiting for 07:00 IST

**Do not create the bastion now and let it idle.** Idle hours burn the reaper budget
before the run starts, and the run needs ~3.5h. Sleep first, create late.

Under `/loop`, keep sleeping (max 3600s per hop) and emit a `noop: true` one-liner each
wake: `[02:10 IST] No bastion. Holding for 06:30 IST launch (4h20m out).`

**Begin creation at 06:30 IST (01:00 UTC)** — not 06:50. Before it reaches
`run-instances` the script does stale-VPC cleanup with a hardcoded `sleep 90` plus delete
loops, then EC2 launch, SSH wait, Docker install, code rsync, and a full uncached
`docker build`. Realistically 15–20 minutes.

```bash
./scripts/deploy-on-ec2.sh --version latest --deploy-at 07:00 --ist \
  --webhook "$WEBHOOK_URL"
```

#### Sub-at timing caution

`--sub-at` sets a scheduled re-run of Submariner. Setting it too close to the deploy time (e.g. only 1h after the current wall clock) risks the re-run firing before Submariner is first deployed by the pipeline, which is harmless but wastes the retry budget. Set `--sub-at` at least **1.5h after the expected deploy fire time** (deploy_time + 1.5h), not 1.5h after the current time.

#### MANDATORY post-launch check — a missed deploy slot stalls the run ~24h

`deploy-dr-ocp.py` registers the deploy job with `schedule.every().<weekday>.at(t)` for
all seven weekdays. **If `t` has already passed when the container starts, the job does
not run late — it waits for the next day's slot.** A build overrunning 07:00 silently
costs ~24 hours while the container looks perfectly healthy.

```bash
rsh "sudo docker logs pipeline 2>&1 | grep 'env.dr.yaml generated'"
date -u '+%H:%M UTC'
```

Compare `deploy=HH:MM` (UTC) against now:

- **Still in the future** — good, continue.
- **Already passed** — restart the container so the entrypoint regenerates it as now + 2
  minutes (see the container restart block in the Pre-Install Gate), then re-run the grep
  to confirm the new time is ahead.

Also sanity-check the cleanup slot: default `schedule_time_cleanup` is `20:00` **UTC** =
01:30 IST next day. A 07:00 IST start finishes ~10:30 IST, well clear. If you launched in
the IST afternoon, confirm the run finishes before 20:00 UTC or `job_cleanup()` destroys
the clusters mid-run.

### 0e. Suffix rollover across midnight

`get_suffix()` uses the **container's local date when each scheduled job fires**,
formatted `%b-%d-%y` lowercase with **no zero-padded day**:

- Oct 7 → `oct-7-26` (not `oct-07-26`)
- Oct 15 → `oct-15-26`

- If the pipeline started yesterday, the clusters carry **yesterday's** suffix.
- **Always derive the suffix from the bastion, never from your own clock:**

```bash
rsh "ls -d /tmp/dr1-* 2>/dev/null | head -1"
```

  If multiple `dr1-*` directories exist, the newest by mtime is the active run; report the
  others as leftovers.

- Two scheduled jobs use the suffix at fire time: `cleanup_previous_day()` (destroys
  yesterday's clusters at deploy start) and `job_cleanup()` (destroys **today's** clusters
  at `schedule_time_cleanup`, default `20:00` container-local). If the current time is
  within 60 minutes of the cleanup time and the stack is not yet verified, warn the user
  immediately.

### 0f. Bastion approaching 24h — controlled teardown

Triggered by the 0a age ladder at **≥ 20h**. The bastion will be reaped; the only question
is whether the AWS resources go with it cleanly or become orphans.

**Destructive and irreversible. State the full plan — bastion age, pipeline phase, whether
clusters exist, exactly what will be deleted — and get explicit user confirmation before
running any step.**

#### Order is mandatory — clusters first, bastion last

`openshift-install destroy cluster` needs the install metadata in
`/tmp/dr<N>-<SUFFIX>/metadata.json` on the bastion. **Terminating the bastion first
destroys that metadata and permanently orphans every VPC, NAT gateway, ELB, EIP, IAM
policy and Route53 record the clusters created.** Never run `deploy-on-ec2.sh --cleanup`
before the clusters are gone.

**1. Record what exists**

```bash
rsh "ls -d /tmp/dr1-* /tmp/dr2-* 2>/dev/null"
rsh "sudo docker logs pipeline 2>&1 | tail -20"
aws --profile poweruser --region us-east-1 ec2 describe-vpcs \
  --filters "Name=tag:Name,Values=dr*-vpc" --query 'Vpcs[*].{Id:VpcId,Name:Tags[?Key==`Name`]|[0].Value}'
```

If no `/tmp/dr*` directories exist, no clusters were created — skip to step 4.

**2. Destroy the clusters from inside the container**, under `nohup` so an SSH drop does
not kill a 60-minute destroy:

```bash
rsh "sudo docker exec -d pipeline bash -c \
  'nohup cleanup-ocp --cluster-paths /tmp/dr1-<SUFFIX> /tmp/dr2-<SUFFIX> \
   --is-managed-cluster True > /tmp/destroy-<SUFFIX>.log 2>&1'"
```

`--is-managed-cluster True` is required — it also calls `remove_aws_policy()` to delete
the cluster's IAM policy, which plain `openshift-install destroy` does not touch. Both
clusters destroy in parallel. A successful destroy also removes the cluster's Route53
records.

**3. Poll to completion — do not trust it blindly.** `destroy_ocp` catches `CommandFailed`
and only logs `"Unable to destroy ocp cluster."`; a failed destroy is indistinguishable
from a successful one by exit code.

```bash
rsh "sudo docker exec pipeline tail -20 /tmp/destroy-<SUFFIX>.log"
```

Verify against AWS — this, not the log, is the source of truth. Both must be empty:

```bash
aws --profile poweruser --region us-east-1 ec2 describe-vpcs \
  --filters "Name=tag:Name,Values=dr*-vpc" --query 'Vpcs[*].VpcId'
aws --profile poweruser route53 list-resource-record-sets \
  --hosted-zone-id Z06079146HS15U2TXOGY \
  --query "ResourceRecordSets[?contains(Name,'<SUFFIX>')].Name"
```

If either still has entries, report exactly what remains and ask before proceeding.

**4. Destroy the bastion** — only once step 3 is clean:

```bash
./scripts/deploy-on-ec2.sh --cleanup
```

**5. Final sweep and report**

```bash
aws --profile poweruser --region us-east-1 ec2 describe-instances \
  --filters "Name=tag:Name,Values=ocp-dr-pipeline" "Name=instance-state-name,Values=running,stopped,pending" \
  --query 'Reservations[].Instances[].InstanceId'
aws --profile poweruser --region us-east-1 ec2 describe-addresses \
  --query "Addresses[?AssociationId==null].AllocationId"
```

Report clusters destroyed, bastion terminated, unreleased Elastic IPs, and whether a fresh
run should start now (Step 0d decides timing). Then stop the loop.

---

## STEP 1 — Reconnaissance (run once, after Step 0 passes)

1. From `config/bastion.yaml`: `public_ip` → `BASTION_IP`, plus `instance_id`, `ocp_version`.
2. Suffix comes from Step 0e, **not** from the yaml. Container name is `pipeline`.
3. Set helpers — substitute the literal IP and suffix. **`oc1` = spoke (dr1), `oc2` = hub (dr2).**

```bash
rsh(){ ssh -n -i ~/.ssh/id_ed25519 -o StrictHostKeyChecking=no -o ConnectTimeout=15 \
       ec2-user@<BASTION_IP> "$@"; }
oc1(){ rsh "sudo docker exec pipeline oc --kubeconfig /tmp/dr1-<SUFFIX>/auth/kubeconfig $*"; }
oc2(){ rsh "sudo docker exec pipeline oc --kubeconfig /tmp/dr2-<SUFFIX>/auth/kubeconfig $*"; }
log(){ rsh "sudo docker logs pipeline 2>&1 | tail -${1:-30}"; }
```

**Gotcha — ambiguous resource names on the hub.** `oc get subscription` and
`oc get installplan` without a fully qualified group resolve to ACM's own
`apps.open-cluster-management.io` CRDs on an ACM-enabled cluster, not OLM's
`operators.coreos.com` ones — you'll get a confusing "not found" instead of real OLM
status. Always use `oc2 get subscriptions.operators.coreos.com -n <ns>` and
`oc2 get installplans.operators.coreos.com -n <ns>` when diagnosing operator installs.

4. Confirm the ODF build — it determines whether Fixes 01/02/03 are expected at all:

```bash
rsh "sudo docker exec pipeline grep -i ocs_registry_image /app/samples/2_cluster_acm_setup/override_config.yaml \
     /app/samples/2_cluster_acm_setup/override_hub_config.yaml"
```

`5.0.0-53.konflux` or newer ships a pullable oauth-proxy image, a NetworkPolicy that
already admits `openshift-storage`, and `stable-5.0` as MCO's default channel — so Fixes
01, 02 and 03 should not fire. On `5.0.0-32.konflux`, expect all three.

5. Export the Slack webhook, which several commands in this document reference as
   `$WEBHOOK_URL`. It is a credential and is deliberately not checked in — read it from
   `webhook_url` in `config/env.dr.yaml`, which `.gitignore` excludes:

```bash
WEBHOOK_URL=$(awk '/webhook_url/{print $2}' config/env.dr.yaml | tr -d "'\"")
```

6. Print one paragraph: bastion age and reaper status, current phase, elapsed estimate,
   kubeconfig availability, ODF build, resolved suffix, and any error in the last 30 log lines.

---

## STEP 2 — Phase-aware monitoring

| Phase | Approx elapsed | What to watch |
|---|---|---|
| OCP install | 0–90 min | `openshift-install` log lines; Route53 DNS conflict; AWS quota/capacity errors |
| ODF install | 90–130 min | ODF subscription; CSVs `Succeeded` on both clusters; StorageCluster Ready |
| ACM/MCE install | 130–160 min | klusterlet pods, MCH phase `Running`, local-cluster `AVAILABLE` |
| Submariner | 160–180 min | gateway `connected` on both |
| DR phase | 180–210 min | MirrorPeer, StorageClusterPeer, odfmo phases, DRClusters, DRPolicy |
| Final verify | 210 min+ | `verify-dr-stack.sh` ALL PASS |

Poll every **20 minutes** in OCP/ODF/Submariner, **5 minutes** in ACM/MCE and DR phases.
Re-check bastion state every poll once age exceeds 10 hours.

**Scheduled submariner re-run.** `schedule_time_deploy_sub` (default `09:30`
container-local UTC) re-runs the submariner deployment daily, because it often fails the
first time. A submariner failure before that slot may self-heal — check whether the
re-run is still ahead before intervening manually.

### Pre-Install Gate — Route53 DNS conflict

Within 30s of pipeline start the log shows
`the zone already has record sets: [api.dr1-<suffix>...]`

1. List stale records:

```bash
aws --profile poweruser route53 list-resource-record-sets \
  --hosted-zone-id Z06079146HS15U2TXOGY \
  --query "ResourceRecordSets[?contains(Name,'<SUFFIX>')]"
```

2. Batch-delete via `change-resource-record-sets`.
3. **Restart the container only — do not re-run `deploy-on-ec2.sh`.** The bastion is fine:

```bash
rsh "sudo docker stop pipeline && sudo docker rm pipeline"
rsh "sudo docker run -d --name pipeline \
  -v /home/ec2-user/secrets/pull-secret:/app/data/pull-secret:ro \
  -v /home/ec2-user/secrets/auth.yaml:/app/data/auth.yaml:ro \
  -v /home/ec2-user/.aws:/root/.aws:ro -v /home/ec2-user/.ssh:/root/.ssh:ro \
  -v /tmp:/tmp -e AWS_PROFILE=poweruser \
  -e OPENSHIFT_INSTALL_EXPERIMENTAL_DISABLE_IMAGE_POLICY=true \
  -e WEBHOOK_URL="$WEBHOOK_URL" \
  -e OCP_VERSION=<version> quay.io/vbnrh/ocp-dr-pipeline:5.0"
```

The new container regenerates the suffix from the current date — re-derive it, and re-run
the missed-deploy-slot check from 0d.

### OCP install failures other than DNS

- **Quota / capacity** (`VcpuLimitExceeded`, `InsufficientInstanceCapacity`): not fixable
  by retry alone. Report the exact error and the current limit to the user; a quota
  increase or instance-type change is their call.
- **One cluster up, one failed:** the two installs run in parallel. A single failure still
  blocks DR. Do not try to hand-build the missing cluster — destroy both (0f steps 2–3)
  and relaunch, since the pipeline's later phases assume it created both.

---

## STEP 3 — Known failure modes

**The pipeline now applies every fix below by itself**, at the point in the deployment
where each one sticks — see "What the pipeline now does on its own" in
[DR-FIXES.md](../DR-FIXES.md). Expect a clean run to need none of them.

That changes what a symptom means. If you see one of these symptoms now, the pipeline's
own attempt either has not reached that phase yet or has failed. So, before reaching for
a fix:

1. Check the pipeline log for the fix's own log line (`DR-FIX-0N`, `drClusterOperator
   drifted`, `Applying klusterlet allow NetworkPolicies`, `nudging ramen`). If it is
   absent, the pipeline has not got there yet — **wait, do not race it.**
2. If the line is there and the symptom persists, the automated fix was applied and did
   not hold. That is new information worth reporting, not a reason to run the same fix
   again by hand.
3. Only then apply the manual version.

The manual procedures stay documented below because they are still the way to repair a
cluster that is already in a bad state, or one from a run that predates this change.

**Always show the diagnostic output before applying a fix. Never apply preemptively.**
Watch the hub/spoke column — passing the wrong kubeconfig is the most common mistake.

### Fix 01 — ux-backend-server 1/2 (oauth-proxy ImagePullBackOff) — BOTH clusters

- **Symptom:** `oc1 get pods -n openshift-storage -l app=ux-backend-server` → `1/2`
- **Diagnostic:** `oc1 get pod -n openshift-storage -l app=ux-backend-server -o jsonpath='{..containerStatuses[?(@.name=="oauth-proxy")].state}'` → `waiting.reason=ImagePullBackOff`
- **When:** ODF 5.0.0-32 only; should not occur on 53+
- **Fix — run for both clusters:**

```bash
rsh "sudo docker exec pipeline python3 /app/scripts/dr-fixes/fix-ux-backend-oauth-image.py /tmp/dr1-<SUFFIX>/auth/kubeconfig"
rsh "sudo docker exec pipeline python3 /app/scripts/dr-fixes/fix-ux-backend-oauth-image.py /tmp/dr2-<SUFFIX>/auth/kubeconfig"
```

Detail: [DR-FIX-01](../DR-FIX-01-ux-backend-oauth-image.md)

### Fix 02 — ux-backend-proxy netpol blocks token-exchange-agent — BOTH clusters

- **Symptom:** MirrorPeer stuck `Configuring`; ux-backend-server `2/2`; token-exchange-agent Running but ECONNREFUSED on :8888
- **Diagnostic:** `oc1 get networkpolicy ux-backend-proxy-token-exchange-allow -n openshift-storage` → not found
- **When:** ODF 5.0.0-32 only; should not occur on 53+
- **Fix — run for both clusters:**

```bash
rsh "sudo docker exec pipeline oc --kubeconfig /tmp/dr1-<SUFFIX>/auth/kubeconfig apply -f /app/scripts/dr-fixes/np-token-exchange.yaml -n openshift-storage"
rsh "sudo docker exec pipeline oc --kubeconfig /tmp/dr2-<SUFFIX>/auth/kubeconfig apply -f /app/scripts/dr-fixes/np-token-exchange.yaml -n openshift-storage"
```

Detail: [DR-FIX-02](../DR-FIX-02-ux-backend-proxy-networkpolicy.md)

### Fix 03 — MCO resets ramen channelName to stable-4.16 — HUB (dr2)

- **Symptom:** `odr-cluster-operator` never installs in `openshift-dr-system` on spokes
- **Diagnostic:** `oc2 get cm ramen-hub-operator-config -n openshift-operators -o jsonpath='{.data.ramen_manager_config\.yaml}' | grep channelName` → `stable-4.16`
- **When:** ONLY after MirrorPeer is `Ready` — MCO rewrites this on the Ready transition and will overwrite an earlier fix
- **Fix:**

```bash
rsh "sudo docker exec pipeline python3 /app/scripts/dr-fixes/fix-ramen-channel.py /tmp/dr2-<SUFFIX>/auth/kubeconfig stable-5.0"
```

Detail: [DR-FIX-03](../DR-FIX-03-ramen-drclusteroperator-channel.md)

**If re-running this doesn't stick** — verify shows `channel (none)` and
`odr-cluster-operator not installed` again a few minutes later, and
`oc2 get cm ramen-hub-operator-config -n openshift-operators` returns `NotFound` — do not
just re-apply the fix again. Check `oc2 get ns openshift-operators`: if it's `Terminating`
or gone, the whole namespace (and everything in it — odfmo, the GitOps operator) has been
garbage-collected. Go to **Fix 08** below; there is nothing to patch until the namespace is
back.

### Fix 04 — DRCluster stuck DRClusterConfigInProgress — HUB (dr2)

- **Symptom:** `oc2 get drcluster` → `Validated=False(DRClusterConfigInProgress)` despite odr-cluster-operator CSV `Succeeded` and DRClusterConfig CR present on the spoke
- **Diagnostic:** `oc2 get manifestwork drcconfig-mw -n <spoke-name> -o jsonpath='{.status.conditions[?(@.type=="Applied")].status}'` → `True`. Spoke names are `dr1-<SUFFIX>` and `local-cluster`
- **When:** after confirming ManifestWork `Applied=True` and DRClusterConfig exists
- **Fix:**

```bash
rsh "sudo docker exec pipeline bash /app/scripts/dr-fixes/nudge-drclusters.sh /tmp/dr2-<SUFFIX>/auth/kubeconfig"
```

Detail: [DR-FIX-04](../DR-FIX-04-drcluster-config-in-progress.md) — independent of ODF build, can recur on any version

### Fix 05 — Klusterlet CrashLoop (missing netpols) — HUB (dr2) **and SPOKE (dr1)**

The same `default-deny-all`-only NetworkPolicy pattern can affect either cluster. Check both.

#### Hub variant (dr2)

- **Symptom:** `oc2 get pod -n open-cluster-management-agent` → klusterlet `CrashLoopBackOff` >5 min; `local-cluster AVAILABLE=Unknown`; MCH stuck `Installing`
- **Diagnostic:** `oc2 get networkpolicy -n open-cluster-management-agent` → only `default-deny-all`
- **When:** apply **IMMEDIATELY**
- **Fix:**

```bash
rsh "sudo docker exec pipeline bash /app/scripts/dr-fixes/fix-klusterlet-netpols.sh /tmp/dr2-<SUFFIX>/auth/kubeconfig"
```

#### Spoke variant (dr1)

- **Symptom:** MirrorPeer `Failed` with `client info for dr1-<SUFFIX>_ocs-storagecluster not found in ConfigMap`; `oc2 get managedcluster dr1-<SUFFIX>` → `JOINED=<empty> AVAILABLE=Unknown` even after MCH is `Running`; `oc1 get pod -n open-cluster-management-agent` → klusterlet `CrashLoopBackOff`
- **Diagnostic:** `oc1 get networkpolicy -n open-cluster-management-agent` → only `default-deny-all`
- **When:** apply **IMMEDIATELY** — do not wait; MirrorPeer will stay `Failed` until the spoke joins
- **Fix:**

```bash
rsh "sudo docker exec pipeline bash /app/scripts/dr-fixes/fix-klusterlet-netpols.sh /tmp/dr1-<SUFFIX>/auth/kubeconfig"
```

After the spoke klusterlet recovers (`oc1 get pod -n open-cluster-management-agent` → `2/2 Running`), confirm `dr1-<SUFFIX> JOINED=True AVAILABLE=True` and that `odf-client-info` in `openshift-operators` on the hub now has two keys (both `dr1-<SUFFIX>_ocs-storagecluster` and `local-cluster_ocs-storagecluster`). MirrorPeer will re-enter `Configuring` and then `Ready` on its own.

Detail: [DR-FIX-05](../DR-FIX-05-klusterlet-netpols.md)

### Fix 07 — Pipeline skips MCO/odfmo due to GitOps timing race — HUB (dr2)

- **Symptom:** Pipeline log shows `Skipping MCO deployment — GitOps is not deployed (MCO's odf-multicluster-orchestrator requires ArgoCD APIs)`; no odfmo pods on hub; `MirrorPeer` CRD absent; verify shows `FAIL PEER MirrorPeer Ready (none)` and `FAIL DR` for all ramen/DRCluster/DRPolicy checks
- **Diagnostic:** `sudo docker logs pipeline 2>&1 | grep 'Skipping MCO'` → confirms skip. `oc2 get sub -n openshift-operators | grep odf-multicluster` → empty
- **When:** Pipeline subscribed GitOps and checked for ArgoCD readiness too quickly — typically < 5 min after the gitops subscription, before ArgoCD pods were ready. Occurs on fast runs (< 100 min total) where the ACM phase completes ahead of schedule
- **Fix — run sequentially on hub (dr2):**

**Step 1 — deploy odfmo** (wait for ArgoCD to be ready first: `oc2 get pods -n openshift-gitops | grep Running`):

```bash
# Get the correct CSV name first
rsh "sudo docker exec pipeline oc --kubeconfig /tmp/dr2-<SUFFIX>/auth/kubeconfig \
  get packagemanifest odf-multicluster-orchestrator -n openshift-marketplace \
  -o jsonpath='{.status.channels[?(@.name==\"stable-5.0\")].currentCSV}'"

# Apply subscription
cat > /tmp/odfmo-sub.yaml << 'EOF'
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  labels:
    operators.coreos.com/odf-multicluster-orchestrator.openshift-operators: ""
  name: odf-multicluster-orchestrator
  namespace: openshift-operators
spec:
  channel: stable-5.0
  name: odf-multicluster-orchestrator
  source: redhat-operators
  sourceNamespace: openshift-marketplace
  installPlanApproval: Automatic
  startingCSV: <CSV_FROM_ABOVE>
EOF
scp -i ~/.ssh/id_ed25519 /tmp/odfmo-sub.yaml ec2-user@<BASTION_IP>:/tmp/odfmo-sub.yaml
rsh "sudo docker cp /tmp/odfmo-sub.yaml pipeline:/tmp/odfmo-sub.yaml && \
  sudo docker exec pipeline oc --kubeconfig /tmp/dr2-<SUFFIX>/auth/kubeconfig apply -f /tmp/odfmo-sub.yaml"
```

Wait for `odf-multicluster-orchestrator.v5.0.0-*.stable=Succeeded` and `ramen-hub-operator-config` to appear (usually < 60s).

**Step 2 — create MirrorPeer** (spoke is `dr1-<SUFFIX>`, hub registers as `local-cluster`):

```bash
cat > /tmp/mirrorpeer.yaml << 'EOF'
apiVersion: multicluster.odf.openshift.io/v1alpha1
kind: MirrorPeer
metadata:
  name: mirrorpeer-sample
  labels:
    cluster.open-cluster-management.io/backup: resource
    control-plane: odfmo-controller-manager
spec:
  items:
  - clusterName: dr1-<SUFFIX>
    storageClusterRef:
      name: ocs-storagecluster
      namespace: openshift-storage
  - clusterName: local-cluster
    storageClusterRef:
      name: ocs-storagecluster
      namespace: openshift-storage
  manageS3: true
  type: async
  schedulingIntervals:
  - 5m
  - 15m
EOF
scp -i ~/.ssh/id_ed25519 /tmp/mirrorpeer.yaml ec2-user@<BASTION_IP>:/tmp/mirrorpeer.yaml
rsh "sudo docker cp /tmp/mirrorpeer.yaml pipeline:/tmp/mirrorpeer.yaml && \
  sudo docker exec pipeline oc --kubeconfig /tmp/dr2-<SUFFIX>/auth/kubeconfig apply -f /tmp/mirrorpeer.yaml"
```

**Step 3 — create DRPolicy** (after DRClusters show `Validated=True`):

```bash
cat > /tmp/drpolicy.yaml << 'EOF'
apiVersion: ramendr.openshift.io/v1alpha1
kind: DRPolicy
metadata:
  name: odr-policy-5m
  labels:
    cluster.open-cluster-management.io/backup: resource
spec:
  drClusters:
  - dr1-<SUFFIX>
  - local-cluster
  schedulingInterval: 5m
EOF
scp -i ~/.ssh/id_ed25519 /tmp/drpolicy.yaml ec2-user@<BASTION_IP>:/tmp/drpolicy.yaml
rsh "sudo docker cp /tmp/drpolicy.yaml pipeline:/tmp/drpolicy.yaml && \
  sudo docker exec pipeline oc --kubeconfig /tmp/dr2-<SUFFIX>/auth/kubeconfig apply -f /tmp/drpolicy.yaml"
```

After DRPolicy, watch for Fix 03 (MCO rewrites `ramen-hub-operator-config` channelName on MirrorPeer Ready transition). Also apply the S3 CA fix below if `every S3 profile carries the CA` FAILs.

### Fix 06 — odfmo Phase 2 deadlock — HUB (dr2)

- **Symptom:** token-exchange-agent pods entirely absent; `oc2 get manifestwork -A | grep tokenexchange` → empty; odfmo logs show `waiting for ManagedClusterAddon tokenexchange to be available`
- **Diagnostic:** all three simultaneously true. Fix 02 differs — there the agent pods exist but cannot connect
- **Fix (non-interactive; the shipped script has an interactive confirm):**

```bash
oc2 delete managedclusteraddon tokenexchange -n dr1-<SUFFIX> --ignore-not-found
oc2 delete managedclusteraddon tokenexchange -n local-cluster --ignore-not-found
```

Detail: [DR-FIX-06](../DR-FIX-06-mco-stuck-phase2.md)

### Fix 08 — `openshift-operators` namespace garbage-collected after MirrorPeer Ready — HUB (dr2)

- **Symptom:** sometime during or after the DR phase (often right when Fix 03's symptom
  reappears), `odf-multicluster-orchestrator`, `openshift-gitops-operator`, and
  `ramen-hub-operator-config` all vanish at once. `oc2 get ns openshift-operators` shows
  `Terminating` or the namespace is gone entirely. MirrorPeer/DRPolicy/DRCluster
  (cluster-scoped) and every other namespace are unaffected.
- **Diagnostic:** `oc2 get ns openshift-operators -o yaml` — look for an `ownerReferences`
  entry with `kind: AppliedManifestWork`, `name: <hash>-ramen-dr-cluster`. That ManifestWork
  (which ramen-hub renders to deploy `odr-cluster-operator` onto `local-cluster`, applying
  directly onto the hub since the hub is its own managed cluster) claimed the shared
  `openshift-operators` namespace as an owned resource while `drClusterOperator.namespaceName`
  was blank, then got garbage-collected when the ManifestWork moved to
  `openshift-dr-system`/`openshift-dr-ops`. If `Terminating`, check
  `status.conditions[type=NamespaceFinalizersRemaining]` — usually stale
  `drpolicies.ramendr.openshift.io/policy-protection*` finalizers on leftover S3-profile
  secrets, left behind because the controller that would clear them was deleted with the
  namespace.
- **When:** can happen any time after MirrorPeer goes Ready; not yet root-caused upstream
  (the controller and logs from the actual deletion event are destroyed along with the
  namespace, so only the post-incident ManifestWork/namespace state is available for
  diagnosis).
- **This touches a shared system namespace — show the diagnostic output and get explicit
  confirmation before running any recovery step**, same bar as Step 0f teardown.
- **Fix — full recovery recipe, including re-subscribing GitOps with the correct (looked-up,
  not hardcoded) channel and re-applying the S3 CA fix:** see
  [DR-FIX-08](../DR-FIX-08-openshift-operators-namespace-wipe.md).

---

## STEP 4 — Verification gate

Trigger when the pipeline process count is 0, the log shows Slack notification lines, or
both `[PASS] MirrorPeer: Ready` and `[PASS] DRPolicy: Succeeded` appear.

```bash
rsh "sudo docker exec pipeline bash /app/scripts/dr-fixes/verify-dr-stack.sh \
  /tmp/dr1-<SUFFIX>/auth/kubeconfig /tmp/dr2-<SUFFIX>/auth/kubeconfig"
```

Spoke first, hub second. The script exits with the **number of failed checks**.
`INFO` lines are not failures.

### Every check, and what to do when it fails

| Check | Scope | On FAIL |
|---|---|---|
| `NET Submariner tunnel connected` | hub view | See "Submariner" below |
| `NET ux-backend-server all containers ready (c1/c2)` | both | **Fix 01** |
| `NET token-exchange netpol present (c1/c2)` | both | **Fix 02** |
| `NET provider endpoint annotated (c1/c2)` | both | No scripted fix. StorageCluster must be Ready and odfmo healthy; check `oc1 get storagecluster -n openshift-storage` and odfmo logs on the hub. Usually resolves once MirrorPeer progresses |
| `PEER MirrorPeer Ready` | hub | If `none` (CRD absent) → **Fix 07** (pipeline skipped odfmo). If `Failed` with `client info … not found in ConfigMap` → **Fix 05 spoke variant** (check `oc2 get managedcluster dr1-<SUFFIX>` for `JOINED=Unknown`). If `Configuring`/`PeeringFailed` → distinguish **Fix 02** (agents exist) from **Fix 06** (agents absent). Check both before acting |
| `PEER StorageClusterPeer Peered x2` | hub | Downstream of MirrorPeer — fix MirrorPeer first, then re-verify. If MirrorPeer is Ready and this still fails, check token-exchange secrets exchanged on both sides |
| `DR ramen drClusterOperator channel` | hub | **Fix 03**. Re-check after any MirrorPeer Ready transition — MCO rewrites it. If `oc2 get cm ramen-hub-operator-config -n openshift-operators` is `NotFound` instead of just stale, that's **Fix 08**, not Fix 03 — check `oc2 get ns openshift-operators` |
| `DR odr-cluster-operator Succeeded (c1/c2)` | both | Downstream of Fix 03. Apply Fix 03, then wait for OLM to install the CSV before re-verifying. If this fails alongside the channel check going from stale to fully missing, see **Fix 08** |
| `DR DRClusters Validated=True` | hub | **Fix 04** |
| `DR DRPolicy Validated=True` | hub | Downstream of DRClusters — fix those first |
| `DR every S3 profile carries the CA` | hub | Add **base64-encoded** ingress CA to each s3StoreProfile. See "S3 profile CA fix" below |
| `REPL RBD mirroring bootstrapped (c1/c2)` | both | Downstream of MirrorPeer/StorageClusterPeer. Check `oc1 get cephblockpool -n openshift-storage -o yaml \| grep -A5 mirroring` |
| `REPL OADP DataProtectionApplication (c1/c2)` | both | Check the OADP CSV and catalog source in `openshift-adp` on both clusters |
| `INFO Velero BSLs` / `INFO DRPCs Protected` | — | **Not failures.** Created on workload enrollment from the ACM UI |

### Iterate to green

1. Run verify. Note every FAIL.
2. Fix **upstream causes first** — the table is roughly ordered by dependency. MirrorPeer
   before StorageClusterPeer; Fix 03 before `odr-cluster-operator`; DRClusters before DRPolicy.
3. Apply one fix, wait 2 minutes, re-run verify in full.
4. Repeat until the count reaches 0.
5. **Re-run once more from clean** before declaring success — several of these regress
   (notably Fix 03, which MCO rewrites on MirrorPeer transitions).

### S3 profile CA fix

`caCertificates` must be **base64-encoded PEM** — raw PEM causes `illegal base64 data at input byte 0` and breaks MirrorPeer (it re-enters `Configuring`) and DRClusters (`ConfigMapGetFailed`).

```bash
rsh "sudo docker exec pipeline bash -c \"
DR1_CA=\\\$(oc --kubeconfig /tmp/dr1-<SUFFIX>/auth/kubeconfig \
  get cm default-ingress-cert -n openshift-config-managed \
  -o jsonpath='{.data.ca-bundle\.crt}' | base64 -w 0)
DR2_CA=\\\$(oc --kubeconfig /tmp/dr2-<SUFFIX>/auth/kubeconfig \
  get cm default-ingress-cert -n openshift-config-managed \
  -o jsonpath='{.data.ca-bundle\.crt}' | base64 -w 0)

python3 - << PYEOF
import subprocess, yaml, json
hub_kc = '/tmp/dr2-<SUFFIX>/auth/kubeconfig'
dr1_ca = '\\\$DR1_CA'
dr2_ca = '\\\$DR2_CA'
result = subprocess.run(['oc','--kubeconfig',hub_kc,'get','cm','ramen-hub-operator-config',
  '-n','openshift-operators','-o','yaml'], capture_output=True, text=True)
cm = yaml.safe_load(result.stdout)
config = yaml.safe_load(cm['data']['ramen_manager_config.yaml'])
for p in config.get('s3StoreProfiles', []):
    if 'dr1-<SUFFIX>' in p['s3CompatibleEndpoint']:
        p['caCertificates'] = dr1_ca
    elif 'dr2-<SUFFIX>' in p['s3CompatibleEndpoint']:
        p['caCertificates'] = dr2_ca
cm['data']['ramen_manager_config.yaml'] = yaml.dump(config, default_flow_style=False)
patch = json.dumps({'data': {'ramen_manager_config.yaml': cm['data']['ramen_manager_config.yaml']}})
r = subprocess.run(['oc','--kubeconfig',hub_kc,'patch','cm','ramen-hub-operator-config',
  '-n','openshift-operators','--type=merge','-p',patch], capture_output=True, text=True)
print(r.stdout.strip(), r.stderr.strip())
PYEOF
\""
```

After patching, wait ~60s and verify MirrorPeer returns to `Ready` and DRClusters return to `Validated=True` before re-running verify.

---

## Unknown failures — the general procedure

For anything not in the six known modes:

1. **Locate the failure.** `log 100` for the pipeline's own view, then the relevant
   operator's logs. Do not guess from symptoms alone.
2. **Establish ownership before touching anything.** Confirm which controller owns the
   resource — ramen-hub, odfmo/MCO, OLM, ACM work-agent. Patching a resource whose owner
   will immediately revert it wastes a cycle and masks the real cause.
3. **Compare against a known-good reference** rather than inventing a target state. The
   repo's prior-run write-ups are the reference:
   - [DR-FIXES.md](../DR-FIXES.md) — index and root causes for the Oct 2026 5.0 run
   - [docs/RDR_DEPLOYMENT_GUIDE.md](RDR_DEPLOYMENT_GUIDE.md) — full deployment reference
   - [docs/submariner-422-troubleshooting.md](submariner-422-troubleshooting.md) — submariner diagnosis
   - [docs/rdr-422-errors-solved-may14-20.md](rdr-422-errors-solved-may14-20.md) — 13 previously solved errors
4. **Fix the root cause, not the symptom.** Do not relax a check, skip a phase, or edit
   detection logic so a broken state reports healthy. CSVs must actually be `Succeeded`.
5. **Report before acting** when the fix is non-obvious, touches a shared resource, or you
   are less than confident. One compact paragraph: what you observed, what you believe
   causes it, what you propose.

### Submariner specifically

```bash
oc2 get submariner -A
oc1 get pods -n submariner-operator
oc2 get managedclusteraddon -A | grep submariner
```

Check whether the `schedule_time_deploy_sub` re-run is still ahead before intervening —
it exists precisely because first-attempt submariner failures are common. On AWS, note
that globalnet does not work with overlapping VPC CIDRs; the clusters must have
non-overlapping CIDRs and rely on Submariner service routing.

---

## Escalation — when to stop fixing and ask

Stop and hand back to the user when any of these is true:

- The same fix has been applied twice with no improvement
- A failure needs a change to repo config (catalog digest, instance type, quota) rather
  than a cluster-side fix
- The verify count is not decreasing across three consecutive iterations
- A fix would require deleting or recreating a resource not covered by the six documented
  fixes
- AWS quota, capacity, or billing errors appear
- The run cannot reach ALL PASS before the `20:00` UTC `job_cleanup()` slot or the
  bastion's 24h ceiling — say so early, while a controlled relaunch is still possible

When escalating, state: what is failing, what you tried, what you believe the cause is,
and the specific decision you need.

---

## Reporting discipline

- **Every poll:** one line — `[HH:MM UTC] Phase: <what is happening> | Bastion age: <Xh Ym>`
- **Fix applied:** one compact paragraph — symptom observed, diagnostic output that
  confirmed it, exact command run
- **Before any teardown or relaunch:** state which row of the 0b table (or the 0a age
  ladder) applies and wait for user confirmation
- **Step 0f teardown:** never run a delete step without showing the preceding verification
  output. Clusters before bastion, always
- **Session end:** paste the full `verify-dr-stack.sh` output
- **Never send Slack messages** — the pipeline sends its own
- **Never apply a fix without first showing the diagnostic output that triggered it**
- **Never create a DRPC from the CLI** — enrollment happens through the ACM UI

---

Do not claim ALL PASS until `verify-dr-stack.sh` exits 0 on a fresh run with no cached state.
