import schedule
import datetime
import time
import os
import fnmatch
import yaml

with open('./config/env.dr.yaml', 'r') as env_file:
    environment = yaml.safe_load(env_file)

def get_suffix():
    nowtime = datetime.datetime.now()
    month = nowtime.strftime("%b").lower()
    day = str(nowtime.day)
    year = str(nowtime.year)[2:]
    return month + '-' + day + '-' + year

def resolve_cached_installer(cache_version):
    cache_dir = os.path.join('.', 'bin', 'installer_cache')
    if not os.path.isdir(cache_dir):
        return None
    pattern = f"openshift-install-{cache_version}"
    matches = []
    for f in os.listdir(cache_dir):
        if fnmatch.fnmatch(f, pattern) and os.path.isfile(os.path.join(cache_dir, f)):
            matches.append(f)
    if not matches:
        return None
    matches.sort(reverse=True)
    version = matches[0].replace("openshift-install-", "", 1)
    print(f"[cache] Resolved {cache_version} -> {version}")
    return version

def cleanup_previous_day():
    yesterday = datetime.datetime.now() - datetime.timedelta(days=1)
    month = yesterday.strftime("%b").lower()
    day = str(yesterday.day)
    year = str(yesterday.year)[2:]
    suffix = month + '-' + day + '-' + year
    dr1_path = f"/tmp/dr1-{suffix}"
    dr2_path = f"/tmp/dr2-{suffix}"
    if os.path.exists(dr1_path) or os.path.exists(dr2_path):
        print(f"[pre-deploy] Cleaning up previous day's clusters: dr1-{suffix}, dr2-{suffix}")
        os.system(f"cleanup-ocp --cluster-paths {dr1_path} {dr2_path} --is-managed-cluster True")
    else:
        print(f"[pre-deploy] No previous day clusters found ({suffix})")

def job():
    try:
        print("executing")
        cleanup_previous_day()
        if environment.get('use_installer_cache') and environment.get('cache_version'):
            resolved = resolve_cached_installer(environment['cache_version'])
            if resolved:
                os.environ['OCP_INSTALLER_VERSION'] = resolved
            else:
                print(f"[cache] No match for '{environment['cache_version']}' in bin/installer_cache/")
        suffix = get_suffix()
        multicluster_cmd =  "deploy-ocp multicluster 2"
        if 'webhook_url' in environment:
            multicluster_cmd += f" --webhook-url '{environment['webhook_url']}'"
        if 'email_ids' in environment:
            multicluster_cmd += f" --email-ids {environment['email_ids']}"
        deploy_cmd = multicluster_cmd + (f" --cluster1 --cluster-name dr1-{suffix} --cluster-path /tmp/dr1-{suffix} --ocp4mcoci-conf {environment['ocp_config']}"
            f" --cluster2 --cluster-name dr2-{suffix} --cluster-path /tmp/dr2-{suffix} --ocp4mcoci-conf {environment['ocp_hub_config']}"
        )
        os.system(deploy_cmd)
    except Exception:
        pass
    
def job_cleanup():
    try:
        print("executing cleanup")
        suffix = get_suffix()
        os.system(f"cleanup-ocp --cluster-paths /tmp/dr1-{suffix} /tmp/dr2-{suffix} --is-managed-cluster True")
    except Exception:
        pass

def job_submariner():
    try:
        print("executing")
        suffix = get_suffix()
        multicluster_cmd =  "deploy-ocp multicluster 2"
        if 'webhook_url' in environment:
            multicluster_cmd += f" --webhook-url '{environment['webhook_url']}'"
        if 'email_ids' in environment:
            multicluster_cmd += f" --email-ids {environment['email_ids']}"
        deploy_cmd = multicluster_cmd + (f" --cluster1 --cluster-name dr1-{suffix} --cluster-path /tmp/dr1-{suffix} --ocp4mcoci-conf {environment['ocp_sub_config']}"
            f" --cluster2 --cluster-name dr2-{suffix} --cluster-path /tmp/dr2-{suffix} --ocp4mcoci-conf {environment['ocp_hub_sub_config']}"
        )
        os.system(deploy_cmd)
    except Exception:
        pass

for i in [environment['schedule_time_deploy']]:
    schedule.every().monday.at(i).do(job)
    schedule.every().tuesday.at(i).do(job)
    schedule.every().wednesday.at(i).do(job)
    schedule.every().thursday.at(i).do(job)
    schedule.every().friday.at(i).do(job)
    schedule.every().saturday.at(i).do(job)
    schedule.every().sunday.at(i).do(job)

# rerun submariner script, Most of the time submariner won't be deployed successfully on previous cron job.
for i in [environment['schedule_time_deploy_sub']]:
    schedule.every().monday.at(i).do(job_submariner)
    schedule.every().tuesday.at(i).do(job_submariner)
    schedule.every().wednesday.at(i).do(job_submariner)
    schedule.every().thursday.at(i).do(job_submariner)
    schedule.every().friday.at(i).do(job_submariner)
    schedule.every().saturday.at(i).do(job_submariner)
    schedule.every().sunday.at(i).do(job_submariner)

for i in [environment['schedule_time_cleanup']]:
    schedule.every().monday.at(i).do(job_cleanup)
    schedule.every().tuesday.at(i).do(job_cleanup)
    schedule.every().wednesday.at(i).do(job_cleanup)
    schedule.every().thursday.at(i).do(job_cleanup)
    schedule.every().friday.at(i).do(job_cleanup)
    schedule.every().saturday.at(i).do(job_cleanup)
    schedule.every().sunday.at(i).do(job_cleanup)

while True:
    schedule.run_pending()
    time.sleep(1)

