# Submariner Troubleshooting on OCP 4.22 (New AWS Account)

## Environment
- **Hub cluster**: `dr-422-hub` in us-west-2 (AWS account 856480643509, profile `poweruser`)
- **Managed cluster**: `dr-422-mgd` in us-east-2 (same account)
- **Base domain**: `odf.devcluster.openshift.com`
- **Parent zone**: `devcluster.openshift.com` — public zone hosted on the default/old AWS account
- **Submariner version**: v0.23.1 (upstream)
- **OCP version**: 4.22.0-0.nightly (CAPI-based installer)
- **Infra IDs**: hub=`dr-422-hub-qqmdj`, managed=`dr-422-mgd-nrtwr`

---

## Problem 1: `subctl cloud prepare aws` — VPC Not Found

### Symptom
```
subctl cloud prepare aws --ocp-metadata /tmp/dr-422-hub/metadata.json --region us-west-2
Error: no VPC found for infraID dr-422-hub-qqmdj
```

### Diagnosis Step-by-Step

**Step 1: Verified the VPC actually exists on the correct account.**

```bash
AWS_PROFILE=poweruser aws ec2 describe-vpcs --region us-west-2 \
  --filters "Name=tag:Name,Values=dr-422-hub-qqmdj-vpc" \
  --query 'Vpcs[].{VpcId:VpcId,Name:Tags[?Key==`Name`].Value|[0]}' --output table
```
Result: VPC `vpc-0ffc7b4ad4a66467d` exists with correct name `dr-422-hub-qqmdj-vpc` and CAPI ownership tag `sigs.k8s.io/cluster-api-provider-aws/cluster/dr-422-hub-qqmdj = owned`. The VPC is real and correctly tagged.

**Step 2: Checked what credentials `subctl` was actually using.**

Ran `subctl` with `--profile default` explicitly — it found no VPC either. Ran with `--profile poweruser` — it worked. This confirmed `subctl` was using the wrong AWS profile.

**Step 3: Investigated how `subctl` handles AWS credentials.**

Reviewed `submariner-io/cloud-prepare` source code (`pkg/aws/vpcs.go`). Found that `subctl` does NOT read the `AWS_PROFILE` environment variable. It has its own `--profile` CLI flag that defaults to `"default"`. Our deployment framework sets `AWS_PROFILE=poweruser` in the environment, but `subctl` ignores this and uses the `default` profile — which points to the old AWS account.

**Step 4: Confirmed the fix.**

```bash
subctl cloud prepare aws \
  --kubeconfig /tmp/dr-422-hub/auth/kubeconfig \
  --ocp-metadata /tmp/dr-422-hub/metadata.json \
  --region us-west-2 \
  --profile poweruser
```
This succeeded. Repeated for the managed cluster in us-east-2 — also succeeded.

### Root Cause

`subctl` has its own `--profile` flag for AWS credential selection and does **not** honor the `AWS_PROFILE` environment variable. When `--profile` is not specified, it defaults to `"default"`, which on this machine points to the old/original AWS account. Our clusters live on the new account (856480643509) accessible via the `poweruser` profile.

The `subctl` VPC lookup code in `cloud-prepare` calls `ec2:DescribeVpcs` with tag filters. Since it was querying the wrong account, the VPC simply didn't exist there.

### Code Fix (src/deployment/submariner.py)

Before (broken):
```python
prepare_cmd = (
    f'cloud prepare aws --kubeconfig {kubeconfig_path}'
    f' --ocp-metadata {cluster.ENV_DATA["cluster_path"]}/metadata.json'
    f' --region {cluster.ENV_DATA["region"]}'
)
```

After (fixed):
```python
@retry(CommandFailed, tries=5, delay=30, backoff=1)
def prepare_aws_cloud(self, cluster):
    infra_id = get_infra_id(cluster.ENV_DATA["cluster_path"])
    kubeconfig_path = get_kube_config_path(cluster.ENV_DATA['cluster_path'])
    # subctl ignores AWS_PROFILE env var and defaults to "default" profile,
    # so we must pass --profile explicitly when a non-default profile is set.
    aws_profile = os.environ.get("AWS_PROFILE", "default")
    prepare_cmd = (
        f'cloud prepare aws --kubeconfig {kubeconfig_path}'
        f' --ocp-metadata {cluster.ENV_DATA["cluster_path"]}/metadata.json'
        f' --region {cluster.ENV_DATA["region"]}'
        f' --profile {aws_profile}'
    )
    run_subctl_cmd(prepare_cmd)
```

### Fallback Option
If VPC lookup still fails, `subctl` supports `--vpc-name` to bypass the lookup entirely by passing the VPC ID directly (despite the flag name, it takes the VPC ID):
```bash
subctl cloud prepare aws \
  --infra-id dr-422-hub-qqmdj \
  --region us-west-2 \
  --profile poweruser \
  --vpc-name vpc-0ffc7b4ad4a66467d \
  --control-plane-security-group <SG_NAME> \
  --worker-security-group <SG_NAME>
```

---

## Problem 2: Inter-Cluster DNS Resolution Failure (CoreDNS "server misbehaving")

This was the hardest issue to diagnose. After successfully deploying the broker (on hub) and joining both clusters, the managed cluster's submariner-operator could not reach the hub's broker API, preventing gateway and all other submariner components from deploying.

### Symptom
Submariner operator logs on the managed cluster showed repeated errors:
```
error building an authorized RestConfig for the broker: Get
"https://api.dr-422-hub.odf.devcluster.openshift.com:6443/api/v1/namespaces/submariner-k8s-broker/secrets/any":
dial tcp: lookup api.dr-422-hub.odf.devcluster.openshift.com on 172.30.0.10:53:
server misbehaving
```

The hub and managed clusters were in very different states despite both having completed `subctl cloud prepare` and `subctl join`:

**Hub cluster (us-west-2)** — all submariner components running:
```
NAME                                             READY   STATUS    RESTARTS   AGE
submariner-gateway-tnpd8                         1/1     Running   0          23m
submariner-lighthouse-agent-6b8c597b65-972rt     1/1     Running   0          23m
submariner-lighthouse-coredns-8655dbcc6c-hqp2k   1/1     Running   0          23m
submariner-lighthouse-coredns-8655dbcc6c-jvz9p   1/1     Running   0          23m
submariner-metrics-proxy-sg4dl                   1/1     Running   0          23m
submariner-operator-cbc999754-458jq              1/1     Running   0          14h
submariner-routeagent-{7b9l2,9878l,...}          1/1     Running   0          23m   (8 pods)
```
Gateway pod running, `subctl show connections` showed "No connections found" (waiting for the other side).

**Managed cluster (us-east-2)** — only the operator pod, nothing else:
```
NAME                                  READY   STATUS    RESTARTS   AGE
submariner-operator-cbc999754-5l9tm   1/1     Running   0          20m
```
No gateway, no routeagent, no lighthouse, no metrics-proxy. The operator was stuck in a reconcile loop.

**Why the asymmetry?** The hub cluster is also the broker. When `subctl join` runs on the hub, the operator only needs to reach itself (`api.dr-422-hub.odf.devcluster.openshift.com`) — which resolves fine via its own private zone within its own VPC. So the hub's operator reconciled successfully and deployed all components.

The managed cluster's operator, however, needs to reach the **hub's** broker API (`api.dr-422-hub.odf.devcluster.openshift.com`) to fetch the broker configuration and secrets from the `submariner-k8s-broker` namespace. Since the hub's private zone is only visible inside the hub's VPC (us-west-2), the managed cluster's CoreDNS in us-east-2 could not resolve it. Without broker connectivity, the operator cannot create the gateway DaemonSet, lighthouse, routeagent, or any other component.

**The gateway EC2 nodes existed on both clusters** — `subctl cloud prepare aws` had successfully created them with public IPs and proper security groups:
```
Hub:     dr-422-hub-qqmdj-submariner-gw-us-west-2b-49kn7   Public IP: 54.218.116.23
Managed: dr-422-mgd-nrtwr-submariner-gw-us-east-2c-rrlmf   Public IP: 18.217.220.160
```
The infrastructure was ready on both sides. The gateway **pods** just couldn't deploy on the managed cluster because the operator couldn't reach the broker to get its instructions.

### Diagnosis Step-by-Step

**Step 1: Compared pod state between clusters — identified the asymmetry.**

Checked both clusters and found the hub had all components while managed had only the operator. Checked operator logs on the managed cluster and saw the DNS error. This ruled out a submariner version issue, a join failure, or a security group problem — the issue was specifically DNS resolution of the hub's API from within the managed cluster.

**Step 2: Tested DNS resolution from local machine.**
```bash
$ dig +short api.dr-422-hub.odf.devcluster.openshift.com
44.228.119.150
35.84.229.106
...
```
Resolved fine from local machine. Initially seemed like a cluster-internal issue only — the problem was specific to DNS resolution from inside the managed cluster's VPC.

**Step 3: Listed all Route53 hosted zones on the poweruser account (856480643509).**
```bash
AWS_PROFILE=poweruser aws route53 list-hosted-zones
```
Found 5 zones — ALL private, zero public:
```
PRIVATE  /hostedzone/Z04039302L27HXPT4KUTI   odf-client-1.odf.devcluster.openshift.com.
PRIVATE  /hostedzone/Z05880143SHX8F9OW4595   dr-422-mgd.odf.devcluster.openshift.com.
PRIVATE  /hostedzone/Z06008411879U7V8BVPXZ   odf-client-1.hypershift.local.
PRIVATE  /hostedzone/Z03514473NQTWH6C80242   odf-provider-422.odf.devcluster.openshift.com.
PRIVATE  /hostedzone/Z04534058KIPHR1DCLD     dr-422-hub.odf.devcluster.openshift.com.
```

**Key finding**: The OCP 4.22 CAPI installer created ONLY private zones on this account. No public zones at all.

**Step 4: Checked which VPC each private zone is associated with.**
```bash
AWS_PROFILE=poweruser aws route53 get-hosted-zone --id Z04534058KIPHR1DCLD  # hub
# VPC: vpc-0ffc7b4ad4a66467d in us-west-2

AWS_PROFILE=poweruser aws route53 get-hosted-zone --id Z05880143SHX8F9OW4595  # managed
# VPC: vpc-031e85636bfef28e0 in us-east-2
```

**Key finding**: Each private zone is only visible within its own VPC. The hub's private zone is NOT visible from the managed cluster's VPC, and vice versa. This means pods in the managed cluster can't resolve `api.dr-422-hub.odf.devcluster.openshift.com` via the private zone.

**Step 5: Checked the hub's private zone DNS records.**
```bash
AWS_PROFILE=poweruser aws route53 list-resource-record-sets --hosted-zone-id Z04534058KIPHR1DCLD
```
```
dr-422-hub.odf.devcluster.openshift.com.             NS/SOA
api-int.dr-422-hub.odf.devcluster.openshift.com.     A  -> dr-422-hub-qqmdj-int-*.elb.us-west-2.amazonaws.com (INTERNAL LB)
api.dr-422-hub.odf.devcluster.openshift.com.         A  -> dr-422-hub-qqmdj-int-*.elb.us-west-2.amazonaws.com (INTERNAL LB)
*.apps.dr-422-hub.odf.devcluster.openshift.com.      A  -> a2747da292d8e483fa456b5896a2647f-*.elb.us-west-2.amazonaws.com
```

**Key finding**: Even within the hub's private zone, `api.` points to the **internal** NLB (`-int-` in the name), not the external one.

**Step 6: Checked if external NLBs exist at all.**
```bash
AWS_PROFILE=poweruser aws elbv2 describe-load-balancers --region us-west-2
```
```
dr-422-hub-qqmdj-ext   internet-facing   dr-422-hub-qqmdj-ext-2df51e0359cc3271.elb.us-west-2.amazonaws.com
dr-422-hub-qqmdj-int   internal          dr-422-hub-qqmdj-int-81b1b2a33b7fd211.elb.us-west-2.amazonaws.com
```
```bash
AWS_PROFILE=poweruser aws elbv2 describe-load-balancers --region us-east-2
```
```
dr-422-mgd-nrtwr-ext   internet-facing   dr-422-mgd-nrtwr-ext-70d479f50141ba5f.elb.us-east-2.amazonaws.com
dr-422-mgd-nrtwr-int   internal          dr-422-mgd-nrtwr-int-1de5ac081c70768a.elb.us-east-2.amazonaws.com
```

**Key finding**: Both clusters DO have internet-facing external NLBs. The clusters are externally accessible — there's just no public DNS pointing to these NLBs.

**Step 7: Checked the parent zone on the default/old AWS account.**
```bash
aws route53 list-resource-record-sets --hosted-zone-id Z3URY6TWQ91KVV \
  --query "ResourceRecordSets[?contains(Name, 'odf.devcluster')]"
```
```
odf.devcluster.openshift.com.   NS -> ns-1092.awsdns-08.org, ns-961.awsdns-56.net,
                                      ns-1650.awsdns-14.co.uk, ns-152.awsdns-19.com
```

**Key finding**: The parent zone `devcluster.openshift.com` has an NS delegation for `odf.devcluster.openshift.com` pointing to four AWS nameservers. But these nameservers belong to a zone that no longer exists (possibly deleted during a previous cleanup).

**Step 8: Queried the delegated nameservers directly.**
```bash
$ dig @ns-1092.awsdns-08.org api.dr-422-hub.odf.devcluster.openshift.com A +short
(empty — no response)

$ dig @ns-1092.awsdns-08.org api.dr-422-mgd.odf.devcluster.openshift.com A +short
(empty — no response)
```

**Key finding**: The NS servers in the delegation return NOTHING. The zone they served is gone. This confirms the delegation is stale — any DNS resolver following the chain hits these dead nameservers and gets SERVFAIL, which CoreDNS translates to "server misbehaving".

**Step 9: Confirmed DNS fails from inside the managed cluster too.**

Earlier `dig` from local machine had resolved the names — that was cached results from before the old zone was deleted. Verified from inside the cluster:
```bash
$ oc debug node/ip-10-0-68-192.us-east-2.compute.internal -- chroot /host \
    nslookup api.dr-422-hub.odf.devcluster.openshift.com
# Initially: server misbehaving (before fix)
```

**Step 10: Confirmed managed cluster access works via external LB directly.**
```bash
KUBECONFIG=/tmp/dr-422-mgd/auth/kubeconfig oc get nodes \
  --server=https://dr-422-mgd-nrtwr-ext-70d479f50141ba5f.elb.us-east-2.amazonaws.com:6443 \
  --insecure-skip-tls-verify
# 8 nodes, all Ready
```
The cluster is alive and healthy — only DNS is broken.

### Root Cause

The DNS resolution chain was broken at every level:

```
Pod in managed cluster
  → CoreDNS (172.30.0.10)
    → Upstream: VPC DNS resolver (10.0.0.2)
      → Private zone lookup: no match (hub's private zone is NOT associated with managed VPC)
      → Public DNS recursive resolution:
        → devcluster.openshift.com NS → Route53
          → odf.devcluster.openshift.com NS → ns-1092.awsdns-08.org (STALE/DEAD)
            → SERVFAIL
              → CoreDNS returns "server misbehaving"
```

Three things conspired:
1. OCP 4.22 CAPI installer created **only private zones** on the poweruser account (no public zones)
2. Each private zone is scoped to its own VPC only — cross-VPC resolution doesn't work
3. The parent zone on the old account had **stale NS delegation** for `odf.devcluster.openshift.com` pointing to a deleted zone's nameservers

### Fix Step-by-Step

**Fix Step 1: Created a new public hosted zone** for `odf.devcluster.openshift.com` on the poweruser account.
```bash
AWS_PROFILE=poweruser aws route53 create-hosted-zone \
  --name odf.devcluster.openshift.com \
  --caller-reference "odf-public-$(date +%s)"
```
Result:
- Zone ID: `Z02407762NFLU1406GND5`
- Assigned NS servers: `ns-1264.awsdns-30.org`, `ns-840.awsdns-41.net`, `ns-249.awsdns-31.com`, `ns-1800.awsdns-33.co.uk`

**Fix Step 2: Added DNS records** for both clusters in the new public zone — API endpoints pointing to external NLBs, and apps wildcards pointing to ingress LBs.

Four records created:
| Record | Type | Target (Alias) |
|--------|------|-----------------|
| `api.dr-422-hub.odf.devcluster.openshift.com` | A | `dr-422-hub-qqmdj-ext-*.elb.us-west-2.amazonaws.com` (HZ: Z18D5FSROUN65G) |
| `*.apps.dr-422-hub.odf.devcluster.openshift.com` | A | `a2747da292d8e483fa456b5896a2647f-*.us-west-2.elb.amazonaws.com` (HZ: Z1H1FL5HABSF5) |
| `api.dr-422-mgd.odf.devcluster.openshift.com` | A | `dr-422-mgd-nrtwr-ext-*.elb.us-east-2.amazonaws.com` (HZ: ZLMOA37VPKANP) |
| `*.apps.dr-422-mgd.odf.devcluster.openshift.com` | A | `a938fc44e1170468bb906ebcbb1b60b0-*.us-east-2.elb.amazonaws.com` (HZ: Z3AADJGX6KTTL2) |

Important: The API records point to the **external** (`-ext`) NLBs, not the internal ones. The private zones already handle internal resolution within each VPC.

```bash
AWS_PROFILE=poweruser aws route53 change-resource-record-sets \
  --hosted-zone-id Z02407762NFLU1406GND5 \
  --change-batch file:///tmp/dns-changes.json
```

**Fix Step 3: Updated NS delegation** in the parent zone on the old/default account to point to the new zone's nameservers (replacing the stale ones).

```bash
# On default account (not poweruser)
aws route53 change-resource-record-sets --hosted-zone-id Z3URY6TWQ91KVV \
  --change-batch '{
    "Changes": [{
      "Action": "UPSERT",
      "ResourceRecordSet": {
        "Name": "odf.devcluster.openshift.com",
        "Type": "NS",
        "TTL": 300,
        "ResourceRecords": [
          {"Value": "ns-1264.awsdns-30.org"},
          {"Value": "ns-840.awsdns-41.net"},
          {"Value": "ns-249.awsdns-31.com"},
          {"Value": "ns-1800.awsdns-33.co.uk"}
        ]
      }
    }]
  }'
```

Old (stale) NS: `ns-1092.awsdns-08.org, ns-961.awsdns-56.net, ns-1650.awsdns-14.co.uk, ns-152.awsdns-19.com`
New (working) NS: `ns-1264.awsdns-30.org, ns-840.awsdns-41.net, ns-249.awsdns-31.com, ns-1800.awsdns-33.co.uk`

**Fix Step 4: Verified DNS resolution from the new authoritative NS.**
```bash
$ dig @ns-1264.awsdns-30.org api.dr-422-hub.odf.devcluster.openshift.com A +short
35.84.229.106
34.210.61.115
44.228.119.150
35.160.224.54

$ dig @ns-1264.awsdns-30.org api.dr-422-mgd.odf.devcluster.openshift.com A +short
3.18.205.33
3.149.92.6
3.147.155.152
```

**Fix Step 5: Verified DNS resolution from inside the managed cluster node.**
```bash
$ oc debug node/ip-10-0-68-192.us-east-2.compute.internal -- chroot /host \
    nslookup api.dr-422-hub.odf.devcluster.openshift.com
Server:    10.0.0.2
Address:   10.0.0.2#53

Non-authoritative answer:
Name:    api.dr-422-hub.odf.devcluster.openshift.com
Address: 35.84.229.106
Address: 44.228.119.150
Address: 35.160.224.54
Address: 34.210.61.115
```
DNS now resolves from inside the managed cluster's VPC via the VPC resolver.

**Fix Step 6: Restarted the submariner operator pod** to force an immediate retry (it was in exponential backoff with ~5 minute intervals).
```bash
oc delete pod -n submariner-operator submariner-operator-cbc999754-5l9tm \
  --server=https://dr-422-mgd-nrtwr-ext-70d479f50141ba5f.elb.us-east-2.amazonaws.com:6443 \
  --insecure-skip-tls-verify
```

**Fix Step 7: Verified all submariner components came up.**

Within ~100 seconds of operator restart, all components deployed:
```
NAME                                             READY   STATUS    RESTARTS   AGE
submariner-gateway-qjspx                         1/1     Running   0          101s
submariner-lighthouse-agent-7888698fbb-ds2l5     1/1     Running   0          101s
submariner-lighthouse-coredns-5b96bdd4d5-4j8kd   1/1     Running   0          101s
submariner-lighthouse-coredns-5b96bdd4d5-62mqw   1/1     Running   0          101s
submariner-metrics-proxy-l4jhw                   1/1     Running   0          101s
submariner-operator-cbc999754-kx5mt              1/1     Running   0          23s
submariner-routeagent-4j4r4                      1/1     Running   0          101s
submariner-routeagent-7r8d2                      1/1     Running   0          101s
submariner-routeagent-b8zlk                      1/1     Running   0          101s
submariner-routeagent-bjmc8                      1/1     Running   0          101s
submariner-routeagent-cmcdn                      1/1     Running   0          101s
submariner-routeagent-fhs4v                      1/1     Running   0          101s
submariner-routeagent-tbw96                      1/1     Running   0          101s
submariner-routeagent-znns8                      1/1     Running   0          101s
```

**Fix Step 8: Verified cross-cluster connections.**
```
=== HUB (subctl show connections) ===
GATEWAY           CLUSTER      REMOTE IP        NAT   CABLE DRIVER   SUBNETS                        STATUS      RTT avg.
ip-10-0-112-147   dr-422-mgd   18.217.220.160   yes   libreswan      172.30.0.0/16, 10.128.0.0/14   connected   55.085951ms

=== MANAGED (subctl show connections) ===
GATEWAY           CLUSTER      REMOTE IP       NAT   CABLE DRIVER   SUBNETS                        STATUS      RTT avg.
ip-10-0-141-141   dr-422-hub   54.218.116.23   yes   libreswan      172.31.0.0/16, 10.132.0.0/14   connected   55.181882ms
```

Submariner fully connected. ~55ms RTT between us-west-2 and us-east-2.

---

## Key Takeaways for New AWS Account Deployments

### The `--profile` problem
- `subctl` does NOT honor `AWS_PROFILE` env var — it has its own `--profile` flag defaulting to `"default"`
- When deploying on a non-default AWS profile, you MUST pass `--profile <name>` to every `subctl cloud prepare aws` command
- This affects `cloud prepare`, `cloud cleanup`, and any other subctl command that talks to AWS APIs directly

### The DNS problem (CAPI installer + cross-account)
When deploying OCP 4.22 (CAPI-based installer) on a **different AWS account** than the one owning the parent DNS zone:

1. The installer creates **only private** hosted zones on the new account — no public zones
2. Private zones are scoped to their own VPC — cross-VPC resolution doesn't work
3. The installer cannot modify the parent zone on the old account to add/update NS delegation
4. If the parent zone has **stale NS delegation** from a previous deployment, DNS will SERVFAIL

**Manual steps required after every new cluster deployment on the new account:**
1. Check if a public zone for your subdomain (`odf.devcluster.openshift.com`) exists on the new account — create one if not
2. Add `api.<cluster>` and `*.apps.<cluster>` alias records pointing to the **external** NLBs
3. Verify the NS delegation in the parent zone on the old account matches the public zone's NS servers — update if stale
4. Verify from inside the cluster that DNS resolves before proceeding with submariner join

### Diagnosing "server misbehaving" from CoreDNS
When CoreDNS returns "server misbehaving", the resolution chain is:
```
Pod → CoreDNS (172.30.0.10) → VPC resolver (10.0.0.2) → private zone (miss) → public recursive DNS → SERVFAIL
```
Check in order:
1. Is there a public zone? (`aws route53 list-hosted-zones` — look for `PrivateZone: false`)
2. Does the parent zone have correct NS delegation? (`aws route53 list-resource-record-sets`)
3. Do the delegated NS servers respond? (`dig @ns-xxxx.awsdns-xx.org <name> A +short`)
4. Can the VPC resolver reach it? (`oc debug node/... -- chroot /host nslookup <name>`)
