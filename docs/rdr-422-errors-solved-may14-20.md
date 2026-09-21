## Errors Solved (May 14–20, 2026)

### 1. subctl join interactive gateway selection (May 14)
**Error:** `subctl join` hung waiting for user to select a gateway node, then failed with EOF because stdin was DEVNULL.
**Root cause:** subctl v0.23+ defaults to interactive gateway selection when `--label-gateway` is not specified.
**Fix:** Added `--label-gateway=false` to the `join_cluster()` command in `src/deployment/submariner.py`. The `cloud prepare aws` step creates gateway EC2 instances automatically, so no manual labeling is needed.

### 2. subctl stdin pipe failure (May 14)
**Error:** subctl v0.23+ exits immediately when stdin is a pipe (TTY detection).
**Root cause:** `subprocess.run()` was using default stdin (pipe from parent process).
**Fix:** Changed `run_subctl_cmd()` in `src/deployment/submariner.py` to use `stdin=subprocess.DEVNULL`.

### 3. subctl deploy-broker missing --kubeconfig (May 14)
**Error:** `deploy-broker` used the wrong cluster's kubeconfig because it relied on the ambient `KUBECONFIG` env var.
**Root cause:** The command didn't pass `--kubeconfig` explicitly.
**Fix:** Added explicit `--kubeconfig {kubeconfig_path}` to the `deploy_broker()` method.

### 4. subctl cloud prepare aws --profile (May 14)
**Error:** `cloud prepare aws` ignored `AWS_PROFILE` env var and defaulted to the "default" profile.
**Root cause:** subctl doesn't read `AWS_PROFILE` — it has its own `--profile` flag.
**Fix:** Added `--profile {aws_profile}` to `prepare_aws_cloud()` reading from `os.environ.get("AWS_PROFILE", "default")`.

### 5. CatalogSource TRANSIENT_FAILURE — recurring (May 14, 15, 18, 20)
**Error:** CatalogSource shows `TRANSIENT_FAILURE` — gRPC connection between OLM catalog-operator and catalog pod stalls.
**Root cause:** Known OLM issue. The ODF index image is ~1.7GB and takes ~90s for startup probe to pass. gRPC connection can stall during this window.
**Fix:** Bounce the catalog pod (`oc delete pod -n openshift-marketplace -l olm.catalogSource=<name>`) then bounce the catalog-operator pod (`oc delete pod -n openshift-operator-lifecycle-manager -l app=catalog-operator`). Both must be bounced — just the catalog pod isn't enough to clear stale gRPC state.
**Frequency:** Hit on every deployment across redhat-operators and oadp-catalog on both clusters. Sometimes self-resolves after a few minutes.

### 6. StorageClusterPeer CONNECTION_FAILED (May 14)
**Error:** StorageClusterPeer stuck at `CONNECTION_FAILED` — ceph mirroring couldn't connect across clusters.
**Root cause:** Submariner had dual gateways (both labeled `submariner.io/gateway=true`) causing split connectivity.
**Fix:** The `--label-gateway=false` fix (error #1) resolved this by ensuring `cloud prepare aws` manages the single gateway. On May 15+ deployments, StorageClusterPeers went straight to "Peered" without intervention.

### 7. MirrorPeer stuck at Configuring (May 14)
**Error:** MirrorPeer stayed at "Configuring" past the 600s timeout, causing DRPolicy to be skipped.
**Root cause:** StorageClusterPeers weren't Peered (blocked by Submariner dual-gateway issue).
**Fix:** Fixing Submariner connectivity (errors #1, #6) allowed MirrorPeer to reach Ready. Timeout was also increased from 600s to 900s in the pipeline code.

### 8. DRPolicy not created after MirrorPeer timeout (May 14)
**Error:** Pipeline skipped DRPolicy creation because MirrorPeer timed out.
**Root cause:** Pipeline flow didn't retry DRPolicy creation after MirrorPeer eventually recovered.
**Fix:** Manually created DRPolicy with `oc apply` using the correct drCluster names (local-cluster + managed-cluster-name) from template `dr_policy_acm_hub.yaml`. Also manually added CaCert to `ramen-hub-operator-config`. On May 15+ the pipeline handled both automatically.

### 9. Submariner verify_connections timing (May 15)
**Error:** `verify_connections` exhausted 5 retries × 60s because gateway EC2 instances from `cloud prepare aws` weren't Ready yet.
**Root cause:** Gateway instances take 3-5 min to fully boot and establish IPsec tunnels. The retry window was sometimes not enough.
**Fix:** Connections established on their own once gateways were Ready. This is a timing issue, not a real failure — the pipeline just needs more patience. Verified manually that connections were "connected" after the pipeline reported failure.

### 10. ArgoCD apps stuck Missing/OutOfSync (May 18, 19, 20)
**Error:** ArgoCD Applications show health=Missing, sync=OutOfSync at pipeline validation time, causing VALIDATION FAILED.
**Root cause:** Apps sync through cluster-proxy (`cluster-proxy-addon-user.multicluster-engine.svc.cluster.local:9092/<cluster>`). Initial sync of 9 apps (6 busybox-rbd + 3 VM appsets), each with 10 PVCs + 10 Deployments, takes 5-10 minutes. The pipeline's 3×120s validation window isn't always enough.
**Fix:** Apps sync successfully given enough time. This is a timing issue in the validation window, not a real failure. Apps consistently reach Healthy/Synced within ~10 min of creation.

### 11. etcdserver request timed out during workload deploy (May 19)
**Error:** `oc apply -f appset.yaml` failed with `etcdserver: request timed out`, crashing the workload deployment loop after only 1 of 6 ApplicationSets was created.
**Root cause:** Transient etcd pressure on the hub cluster during bulk resource creation. The apply partially succeeded (object created) but the response timed out, causing CommandFailed exception that stopped the loop.
**Fix:** Manually applied the remaining 5 ApplicationSets with correct PLACEHOLDER substitutions (managed cluster name: dr1-may-19-26, clusterset: default). The existing `apply_appset()` code has no retry logic for individual appset creation.

### 12. CNV HyperConverged webhook CrashLoopBackOff (May 19)
**Error:** `hco-webhook` pod in CrashLoopBackOff on dr2, causing validation to fail with "conversion webhook for hco.kubevirt.io/v1beta1 failed: connection refused".
**Root cause:** Transient startup issue — webhook pod was restarting during leader election. Pod eventually stabilized.
**Fix:** Self-resolved after a few restarts. The pod logs showed successful webhook registration before the crash, suggesting a race condition during startup.

### 13. odf-operator CrashLoopBackOff (May 19)
**Error:** `odf-operator-controller-manager` in CrashLoopBackOff on dr2, StorageCluster stuck at Progressing.
**Root cause:** Transient startup issue during initial operator reconciliation.
**Fix:** Self-resolved. Pod stabilized and StorageCluster eventually reached Ready. The Available condition was True even while Phase showed Progressing.

### 14. StorageClusterPeer stuck at ExchangingSecret — ManifestWork conflict (May 14)
**Error:** MirrorPeer phase stuck at `ExchangingSecret` with message: `failed to create and update ManifestWork storageclusterpeer-<cluster> for namespace <cluster>. error Operation cannot be fulfilled on manifestworks.work.open-cluster-management.io`.
**Root cause:** The MCO addon (odf-multicluster-orchestrator) creates a ManifestWork on the hub to push the StorageClusterPeer CR to managed clusters. When Submariner connectivity was broken (dual gateway issue), the ManifestWork kept getting updated with retries causing conflict errors.
**Fix:** Resolved by fixing Submariner connectivity (error #1/#6). Once tunnels were established, the ManifestWork applied cleanly and StorageClusterPeers moved to Peered.

### 15. RBD CSI controller plugin Error/CrashLoopBackOff (May 19)
**Error:** `openshift-storage.rbd.csi.ceph.com-ctrlplugin` pod on dr2 showed 7/8 containers ready with Error status and restarts.
**Root cause:** Transient issue during StorageCluster initialization — the ceph-csi RBD controller plugin depends on ceph cluster being fully healthy and the mon endpoints being stable. During initial ODF deployment the mons are still settling.
**Fix:** Self-resolved after ceph cluster stabilized. The pod recovered without manual intervention.

### 16. Ceph block pool mirroring not enabled until MirrorPeer reaches Ready (May 14)
**Error:** `cephblockpool ocs-storagecluster-cephblockpool` had `mirroring=false` — rbd mirroring wasn't enabled on the pool, so no images could be mirrored between clusters.
**Root cause:** Block pool mirroring is enabled by the MCO addon's MirrorPeer controller only after both StorageClusterPeers reach Peered state and bootstrap peer secrets are exchanged. The sequence is: Submariner connected → StorageClusterPeer Peered → MirrorPeer ExchangingSecret → bootstrap secrets created → block pool mirroring enabled → MirrorPeer Ready.
**Fix:** The full chain resolved once Submariner was fixed. After MirrorPeer reached Ready, `cephblockpool` showed `mirroring=true` and the rbd-mirror daemon was running. Verified with `oc get cephblockpool -n openshift-storage`.

### 17. ServiceExport creation required for StorageClusterPeer on May 14
**Error:** StorageClusterPeer stayed at CONNECTION_FAILED even after Submariner gateways were connected, because the ceph mon/OSD service discovery across clusters wasn't working.
**Root cause:** On May 14, Submariner ServiceExport resources for the ceph services weren't being created automatically. The MCO addon was supposed to create these but the dual-gateway issue prevented the export controller from functioning.
**Fix:** Manually created ServiceExport resources on May 14. On May 15+ this was no longer needed — with the clean single-gateway setup (`--label-gateway=false`), the Submariner Lighthouse agent automatically discovered and exported the ceph services.

### 18. OLM deleted mcg-operator CRDs during ocs-client-operator reinstall (May 21)
**Error:** `mcg-operator.v4.22.0-77.stable` dropped from Succeeded to Pending with `RequirementsNotMet` on dr1, ~3.5 hours after stable deployment.
**Root cause:** OLM triggered a `NeedsReinstall` on `ocs-client-operator`, which caused a cascade that deleted the `objectbucketclaims.objectbucket.io` and `objectbuckets.objectbucket.io` CRDs. These CRDs are owned by `mcg-operator`, so their deletion left mcg-operator stuck in a chicken-and-egg: it can't install because its own CRDs are missing, but it can't create them until it's installed. dr2 was unaffected — both CRDs were still present.
**Fix:** Exported both CRD definitions from dr2 (`oc get crd <name> -o yaml`) and applied them on dr1 (`oc apply -f`). mcg-operator immediately recovered to Succeeded. The noobaa pods were running throughout — only the CSV phase was affected, not the actual workload.
**Note:** This is an OLM bug — reinstalling one CSV should not delete CRDs owned by a different CSV. The `ocs-client-operator` reinstall was itself unexpected (no catalog update, no manual trigger visible).

### 19. DRPC InvalidAccessKeyId after OBC deletion cascade (May 21)
**Error:** DRPC protection error — VRG `ClusterDataProtected=False` with `UploadError`: `code: InvalidAccessKeyId, message: The AWS access key Id you provided does not exist in our records.` All PVCs failed S3 upload.
**Root cause:** The OLM CRD deletion (error #18) cascaded: CRD deleted → OBC `odrbucket-7e84e2fd8963` deleted → NooBaa account deleted → access key `nAneEPYXagOhWLFLcBaE` invalidated. The ramen S3 profile secret still referenced the old key.
**Fix (multi-step):**
1. Re-applied objectbucket CRDs on dr1 from saved dr2 exports
2. Bounced catalog-operator pod on dr1 to recover mcg-operator (Pending → Succeeded)
3. Recreated OBC `odrbucket-7e84e2fd8963` on dr1 with matching annotations (`multicluster.odf.openshift.io/mirrorpeer: mirrorpeer-sample`, `obc-type: client`)
4. Updated S3 secret `8361a9f80c42a144152d3226cf2f8c133d49198` in `openshift-operators` on hub (dr2) — this is the source of truth, owned by MirrorPeer, managed by MCO addon
5. New credentials propagated automatically to `openshift-dr-system` on both hub and dr1
**Key finding:** The S3 secret propagation chain is: `openshift-operators` on hub (MirrorPeer-owned) → `openshift-dr-system` on hub → `openshift-dr-system` on managed cluster. Updating the secret in `openshift-dr-system` directly gets reverted — must update in `openshift-operators`.
**Recovery:** DRPC immediately reached `Protected=True`, VRG `ClusterDataProtected=True`, VolumeReplication active.

### 20. ocs-client-operator cycling NeedsReinstall (May 21, recurring)
**Error:** `ocs-client-operator-controller-manager` deployment intermittently loses availability, triggering OLM `ComponentUnhealthy` → `NeedsReinstall` → reinstall cycle. Each reinstall deletes mcg-operator CRDs.
**Root cause:** The ocs-client-operator deployment becomes temporarily unavailable (pod restart, readiness probe failure). OLM detects this as `ComponentUnhealthy` and triggers a full reinstall. The reinstall cycle includes CRD deletion/recreation, which cascades to delete OBCs and invalidate NooBaa credentials.
**Timeline on dr1:** 03:26 Succeeded → 05:33 Failed/Reinstall → 05:36 Failed/Reinstall → 05:45 Failed/Reinstall (4 restarts). Each cycle completed in ~10-30s but caused collateral damage.
**Mitigation:** Restore CRDs from dr2 each time they're deleted, recreate OBC, update S3 secrets. No root cause fix — this is an OLM behavior issue.

## Improvement Trend
- **May 14:** Multiple manual interventions needed (Submariner, StorageClusterPeer, MirrorPeer, DRPolicy, CaCert)
- **May 15:** Only CatalogSource bouncing needed; pipeline handled everything else automatically
- **May 18:** Clean run, only ArgoCD sync timing issue
- **May 19:** etcd timeout crashed workload deploy (manual fix), plus transient pod crashes
- **May 20:** CatalogSource TRANSIENT_FAILURE self-resolved, ArgoCD apps all reached Healthy/Synced
- **May 21:** Zero pipeline issues; OLM CRD deletion bug + S3 credential cascade hit ~4h post-deploy on dr1. Fixed by restoring CRDs, recreating OBC, updating S3 secret source of truth in `openshift-operators` on hub
