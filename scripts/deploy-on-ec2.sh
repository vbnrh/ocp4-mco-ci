#!/bin/bash
set -e

REGION="us-east-1"
INSTANCE_TYPE="t3.large"
DISK_SIZE=30
KEY_NAME="vm-ocp-ci-deploy"
SSH_KEY="$HOME/.ssh/id_ed25519"
VPC_CIDR="10.99.0.0/24"
VPC_NAME="ocp-ci-bastion-vpc"
SG_NAME="ocp-ci-bastion-sg"
IMAGE="quay.io/vbnrh/ocp-dr-pipeline:5.0"
BASTION_FILE="$(dirname "$0")/../config/bastion.yaml"
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
AWS_PROFILE="${AWS_PROFILE:-poweruser}"
AWS="aws --region $REGION --profile $AWS_PROFILE"
VERSION=""
SKIP_CLEANUP=false

SCHEDULE_DEPLOY=""
SCHEDULE_CLEANUP=""
SCHEDULE_SUB=""
WEBHOOK=""
USE_IST=false

# Convert IST (HH:MM) to UTC (HH:MM) by subtracting 5:30
ist_to_utc() {
  local hh="${1%%:*}"
  local mm="${1##*:}"
  mm=$((10#$mm - 30))
  hh=$((10#$hh - 5))
  if [ "$mm" -lt 0 ]; then
    mm=$((mm + 60))
    hh=$((hh - 1))
  fi
  if [ "$hh" -lt 0 ]; then
    hh=$((hh + 24))
  fi
  printf "%02d:%02d" "$hh" "$mm"
}

usage() {
  echo "Usage: $0 [OPTIONS]"
  echo "  --version <version|latest>   OCP nightly version (default: 5.0.0-0.nightly)"
  echo "  --deploy-at <HH:MM>          Schedule deploy time (default: now + 2 min)"
  echo "  --cleanup-at <HH:MM>         Schedule cleanup time (default: 20:00 IST / 14:30 UTC)"
  echo "  --sub-at <HH:MM>             Schedule submariner deploy time (default: 09:30 IST / 04:00 UTC)"
  echo "  --webhook <url>              Slack webhook URL"
  echo "  --ist                        Interpret --*-at times as IST (default: UTC)"
  echo "  --skip-cleanup               Skip AWS cluster cleanup before launch"
  echo "  --cleanup                    Terminate EC2 and delete bastion VPC"
  exit 1
}

while [[ $# -gt 0 ]]; do
  case $1 in
    --version) VERSION="$2"; shift 2 ;;
    --deploy-at) SCHEDULE_DEPLOY="$2"; shift 2 ;;
    --cleanup-at) SCHEDULE_CLEANUP="$2"; shift 2 ;;
    --sub-at) SCHEDULE_SUB="$2"; shift 2 ;;
    --webhook) WEBHOOK="$2"; shift 2 ;;
    --ist) USE_IST=true; shift ;;
    --skip-cleanup) SKIP_CLEANUP=true; shift ;;
    --cleanup) CLEANUP=true; shift ;;
    *) usage ;;
  esac
done

# Convert IST to UTC if --ist flag was passed
if [ "$USE_IST" = true ]; then
  [ -n "$SCHEDULE_DEPLOY" ] && SCHEDULE_DEPLOY=$(ist_to_utc "$SCHEDULE_DEPLOY") && echo "Deploy: $SCHEDULE_DEPLOY UTC"
  [ -n "$SCHEDULE_CLEANUP" ] && SCHEDULE_CLEANUP=$(ist_to_utc "$SCHEDULE_CLEANUP") && echo "Cleanup: $SCHEDULE_CLEANUP UTC"
  [ -n "$SCHEDULE_SUB" ] && SCHEDULE_SUB=$(ist_to_utc "$SCHEDULE_SUB") && echo "Submariner: $SCHEDULE_SUB UTC"
fi

# --- Cleanup mode ---
if [ "$CLEANUP" = true ]; then
  echo "Cleaning up bastion resources..."
  if [ -f "$BASTION_FILE" ]; then
    INST=$(grep instance_id "$BASTION_FILE" | awk '{print $2}')
    VPC=$(grep vpc_id "$BASTION_FILE" | awk '{print $2}')
    [ -n "$INST" ] && $AWS ec2 terminate-instances --instance-ids "$INST" 2>/dev/null && echo "Terminated $INST"
    sleep 30
    if [ -n "$VPC" ]; then
      for subnet in $($AWS ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC" --query 'Subnets[*].SubnetId' --output text 2>/dev/null); do
        $AWS ec2 delete-subnet --subnet-id "$subnet" 2>/dev/null || true
      done
      for igw in $($AWS ec2 describe-internet-gateways --filters "Name=attachment.vpc-id,Values=$VPC" --query 'InternetGateways[*].InternetGatewayId' --output text 2>/dev/null); do
        $AWS ec2 detach-internet-gateway --internet-gateway-id "$igw" --vpc-id "$VPC" 2>/dev/null || true
        $AWS ec2 delete-internet-gateway --internet-gateway-id "$igw" 2>/dev/null || true
      done
      for sg in $($AWS ec2 describe-security-groups --filters "Name=vpc-id,Values=$VPC" --query "SecurityGroups[?GroupName!='default'].GroupId" --output text 2>/dev/null); do
        $AWS ec2 delete-security-group --group-id "$sg" 2>/dev/null || true
      done
      $AWS ec2 delete-vpc --vpc-id "$VPC" 2>/dev/null && echo "Deleted VPC $VPC"
    fi
    rm -f "$BASTION_FILE"
  fi
  echo "Cleanup complete."
  exit 0
fi

# --- Clean up old cluster VPCs ---
if [ "$SKIP_CLEANUP" != true ]; then
  echo "Checking for stale cluster VPCs..."
  CLUSTER_VPCS=$($AWS ec2 describe-vpcs --filters "Name=tag:Name,Values=dr*-vpc" --query 'Vpcs[*].VpcId' --output text 2>/dev/null)
  if [ -n "$CLUSTER_VPCS" ] && [ "$CLUSTER_VPCS" != "None" ]; then
    echo "Found stale cluster VPCs: $CLUSTER_VPCS"
    for VPC in $CLUSTER_VPCS; do
      echo "Destroying VPC $VPC..."
      for inst in $($AWS ec2 describe-instances --filters "Name=vpc-id,Values=$VPC" "Name=instance-state-name,Values=running,stopped,pending" --query 'Reservations[].Instances[].InstanceId' --output text 2>/dev/null); do
        $AWS ec2 terminate-instances --instance-ids $inst >/dev/null 2>&1
      done
      for lb in $($AWS elbv2 describe-load-balancers --query "LoadBalancers[?VpcId=='$VPC'].LoadBalancerArn" --output text 2>/dev/null); do
        $AWS elbv2 delete-load-balancer --load-balancer-arn "$lb" 2>/dev/null || true
      done
      for clb in $($AWS elb describe-load-balancers --query "LoadBalancerDescriptions[?VPCId=='$VPC'].LoadBalancerName" --output text 2>/dev/null); do
        $AWS elb delete-load-balancer --load-balancer-name "$clb" >/dev/null 2>&1 || true
      done
      for nat in $($AWS ec2 describe-nat-gateways --filter "Name=vpc-id,Values=$VPC" --query "NatGateways[?State!='deleted'].NatGatewayId" --output text 2>/dev/null); do
        $AWS ec2 delete-nat-gateway --nat-gateway-id "$nat" >/dev/null 2>&1
      done
    done
    echo "Waiting 90s for NAT gateways to delete..."
    sleep 90
    for VPC in $CLUSTER_VPCS; do
      for eip in $($AWS ec2 describe-addresses --filters "Name=domain,Values=vpc" --query "Addresses[?AssociationId==null].AllocationId" --output text 2>/dev/null); do
        $AWS ec2 release-address --allocation-id "$eip" 2>/dev/null || true
      done
      for eni in $($AWS ec2 describe-network-interfaces --filters "Name=vpc-id,Values=$VPC" --query 'NetworkInterfaces[].NetworkInterfaceId' --output text 2>/dev/null); do
        $AWS ec2 delete-network-interface --network-interface-id "$eni" 2>/dev/null || true
      done
      for igw in $($AWS ec2 describe-internet-gateways --filters "Name=attachment.vpc-id,Values=$VPC" --query 'InternetGateways[].InternetGatewayId' --output text 2>/dev/null); do
        $AWS ec2 detach-internet-gateway --internet-gateway-id "$igw" --vpc-id "$VPC" 2>/dev/null || true
        $AWS ec2 delete-internet-gateway --internet-gateway-id "$igw" 2>/dev/null || true
      done
      for sub in $($AWS ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC" --query 'Subnets[].SubnetId' --output text 2>/dev/null); do
        $AWS ec2 delete-subnet --subnet-id "$sub" 2>/dev/null || true
      done
      for rt in $($AWS ec2 describe-route-tables --filters "Name=vpc-id,Values=$VPC" --query "RouteTables[?Associations[0].Main!=\`true\`].RouteTableId" --output text 2>/dev/null); do
        $AWS ec2 delete-route-table --route-table-id "$rt" 2>/dev/null || true
      done
      SGS=$($AWS ec2 describe-security-groups --filters "Name=vpc-id,Values=$VPC" --query "SecurityGroups[?GroupName!='default'].GroupId" --output text 2>/dev/null)
      # pass 1: strip all rules from every SG (breaks cross-references)
      for sg in $SGS; do
        RULES=$($AWS ec2 describe-security-groups --group-ids "$sg" --query 'SecurityGroups[0].IpPermissions' --output json 2>/dev/null)
        [ "$RULES" != "[]" ] && [ -n "$RULES" ] && $AWS ec2 revoke-security-group-ingress --group-id "$sg" --ip-permissions "$RULES" >/dev/null 2>&1 || true
        RULES=$($AWS ec2 describe-security-groups --group-ids "$sg" --query 'SecurityGroups[0].IpPermissionsEgress' --output json 2>/dev/null)
        [ "$RULES" != "[]" ] && [ -n "$RULES" ] && $AWS ec2 revoke-security-group-egress --group-id "$sg" --ip-permissions "$RULES" >/dev/null 2>&1 || true
      done
      # pass 2: delete them
      for sg in $SGS; do
        $AWS ec2 delete-security-group --group-id "$sg" >/dev/null 2>&1 || true
      done
      for vpce in $($AWS ec2 describe-vpc-endpoints --filters "Name=vpc-id,Values=$VPC" --query 'VpcEndpoints[].VpcEndpointId' --output text 2>/dev/null); do
        $AWS ec2 delete-vpc-endpoints --vpc-endpoint-ids "$vpce" 2>/dev/null || true
      done
      $AWS ec2 delete-vpc --vpc-id "$VPC" 2>/dev/null && echo "Deleted VPC $VPC" || echo "Failed to delete $VPC (may need manual cleanup)"
    done
  else
    echo "No stale cluster VPCs found."
  fi
fi

# --- Clean up old bastion ---
OLD_BASTION_VPC=$($AWS ec2 describe-vpcs --filters "Name=tag:Name,Values=$VPC_NAME" --query 'Vpcs[0].VpcId' --output text 2>/dev/null)
if [ -n "$OLD_BASTION_VPC" ] && [ "$OLD_BASTION_VPC" != "None" ]; then
  echo "Cleaning up old bastion VPC $OLD_BASTION_VPC..."
  for inst in $($AWS ec2 describe-instances --filters "Name=vpc-id,Values=$OLD_BASTION_VPC" "Name=instance-state-name,Values=running,stopped,pending" --query 'Reservations[].Instances[].InstanceId' --output text 2>/dev/null); do
    $AWS ec2 terminate-instances --instance-ids "$inst" >/dev/null 2>&1
    echo "Terminated $inst"
  done
  sleep 30
  for igw in $($AWS ec2 describe-internet-gateways --filters "Name=attachment.vpc-id,Values=$OLD_BASTION_VPC" --query 'InternetGateways[].InternetGatewayId' --output text 2>/dev/null); do
    $AWS ec2 detach-internet-gateway --internet-gateway-id "$igw" --vpc-id "$OLD_BASTION_VPC" 2>/dev/null || true
    $AWS ec2 delete-internet-gateway --internet-gateway-id "$igw" 2>/dev/null || true
  done
  for sub in $($AWS ec2 describe-subnets --filters "Name=vpc-id,Values=$OLD_BASTION_VPC" --query 'Subnets[].SubnetId' --output text 2>/dev/null); do
    $AWS ec2 delete-subnet --subnet-id "$sub" 2>/dev/null || true
  done
  for sg in $($AWS ec2 describe-security-groups --filters "Name=vpc-id,Values=$OLD_BASTION_VPC" --query "SecurityGroups[?GroupName!='default'].GroupId" --output text 2>/dev/null); do
    $AWS ec2 delete-security-group --group-id "$sg" 2>/dev/null || true
  done
  $AWS ec2 delete-vpc --vpc-id "$OLD_BASTION_VPC" 2>/dev/null && echo "Deleted old bastion VPC"
fi

# --- Prerequisites ---
echo "Checking prerequisites..."
for f in "$SSH_KEY" "$SSH_KEY.pub" "data/pull-secret" "data/auth.yaml" "$HOME/.aws/credentials"; do
  [ -f "$f" ] || { echo "Missing: $f"; exit 1; }
done
echo "All prerequisites found."

# --- VPC setup (idempotent) ---
VPC_ID=$($AWS ec2 describe-vpcs --filters "Name=tag:Name,Values=$VPC_NAME" --query 'Vpcs[0].VpcId' --output text 2>/dev/null)
if [ "$VPC_ID" = "None" ] || [ -z "$VPC_ID" ]; then
  echo "Creating bastion VPC..."
  VPC_ID=$($AWS ec2 create-vpc --cidr-block "$VPC_CIDR" --tag-specifications "ResourceType=vpc,Tags=[{Key=Name,Value=$VPC_NAME}]" --query 'Vpc.VpcId' --output text)
  $AWS ec2 modify-vpc-attribute --vpc-id "$VPC_ID" --enable-dns-support
  $AWS ec2 modify-vpc-attribute --vpc-id "$VPC_ID" --enable-dns-hostnames
  SUBNET_ID=$($AWS ec2 create-subnet --vpc-id "$VPC_ID" --cidr-block "$VPC_CIDR" --availability-zone "${REGION}a" --query 'Subnet.SubnetId' --output text)
  IGW_ID=$($AWS ec2 create-internet-gateway --query 'InternetGateway.InternetGatewayId' --output text)
  $AWS ec2 attach-internet-gateway --internet-gateway-id "$IGW_ID" --vpc-id "$VPC_ID"
  RT_ID=$($AWS ec2 describe-route-tables --filters "Name=vpc-id,Values=$VPC_ID" --query 'RouteTables[0].RouteTableId' --output text)
  $AWS ec2 create-route --route-table-id "$RT_ID" --destination-cidr-block "0.0.0.0/0" --gateway-id "$IGW_ID" >/dev/null
  SG_ID=$($AWS ec2 create-security-group --group-name "$SG_NAME" --description "SSH for bastion" --vpc-id "$VPC_ID" --query 'GroupId' --output text)
  $AWS ec2 authorize-security-group-ingress --group-id "$SG_ID" --protocol tcp --port 22 --cidr "0.0.0.0/0" >/dev/null
  echo "Created VPC $VPC_ID"
else
  SUBNET_ID=$($AWS ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC_ID" --query 'Subnets[0].SubnetId' --output text)
  SG_ID=$($AWS ec2 describe-security-groups --filters "Name=vpc-id,Values=$VPC_ID" "Name=group-name,Values=$SG_NAME" --query 'SecurityGroups[0].GroupId' --output text)
  echo "Reusing VPC $VPC_ID"
fi

# --- Key pair (idempotent) ---
$AWS ec2 describe-key-pairs --key-names "$KEY_NAME" >/dev/null 2>&1 || \
  $AWS ec2 import-key-pair --key-name "$KEY_NAME" --public-key-material "fileb://$SSH_KEY.pub" >/dev/null

# --- Launch EC2 ---
echo "Launching EC2 instance..."
AMI=$($AWS ec2 describe-images --owners amazon --filters "Name=name,Values=al2023-ami-2023.*-x86_64" "Name=state,Values=available" --query 'sort_by(Images, &CreationDate)[-1].ImageId' --output text)
EC2_USER="ec2-user"
INSTANCE_ID=$($AWS ec2 run-instances \
  --image-id "$AMI" --instance-type "$INSTANCE_TYPE" \
  --key-name "$KEY_NAME" --security-group-ids "$SG_ID" \
  --subnet-id "$SUBNET_ID" --associate-public-ip-address \
  --block-device-mappings "[{\"DeviceName\":\"/dev/xvda\",\"Ebs\":{\"VolumeSize\":$DISK_SIZE,\"VolumeType\":\"gp3\"}}]" \
  --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=ocp-dr-pipeline}]" \
  --query 'Instances[0].InstanceId' --output text)
echo "Instance: $INSTANCE_ID"

$AWS ec2 wait instance-running --instance-ids "$INSTANCE_ID"
EC2_IP=$($AWS ec2 describe-instances --instance-ids "$INSTANCE_ID" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
echo "Public IP: $EC2_IP"

# --- Wait for SSH ---
echo "Waiting for SSH..."
for i in $(seq 1 30); do
  ssh -o StrictHostKeyChecking=no -o ConnectTimeout=5 -i "$SSH_KEY" ${EC2_USER}@"$EC2_IP" "echo ready" 2>/dev/null && break
  sleep 10
done

# --- SCP secrets ---
echo "Copying secrets..."
ssh -i "$SSH_KEY" ${EC2_USER}@"$EC2_IP" "mkdir -p ~/secrets ~/.aws ~/.ssh"
scp -i "$SSH_KEY" data/pull-secret "${EC2_USER}@$EC2_IP:~/secrets/pull-secret"
scp -i "$SSH_KEY" data/auth.yaml "${EC2_USER}@$EC2_IP:~/secrets/auth.yaml"
scp -i "$SSH_KEY" "$HOME/.aws/credentials" "${EC2_USER}@$EC2_IP:~/.aws/credentials"
scp -i "$SSH_KEY" "$SSH_KEY" "${EC2_USER}@$EC2_IP:~/.ssh/id_ed25519"
scp -i "$SSH_KEY" "$SSH_KEY.pub" "${EC2_USER}@$EC2_IP:~/.ssh/id_ed25519.pub"
ssh -i "$SSH_KEY" ${EC2_USER}@"$EC2_IP" "chmod 600 ~/.ssh/id_ed25519"

# --- Install Docker, rsync code, build and run ---
echo "Installing Docker..."
ssh -i "$SSH_KEY" ${EC2_USER}@"$EC2_IP" "sudo dnf install -y docker && sudo systemctl start docker"

echo "Syncing pipeline code to bastion..."
rsync -az \
  --exclude='.git' --exclude='venv' --exclude='bin/installer_cache' \
  --exclude='bin/openshift-install' --exclude='bin/oc' --exclude='bin/kubectl' --exclude='bin/subctl' \
  --exclude='external' --exclude='submariner_downloader_*' \
  --exclude='*.pyc' --exclude='__pycache__' --exclude='.DS_Store' \
  --exclude='broker-info.subm' --exclude='kubeconfig' \
  --exclude='docs' --exclude='.claude' --exclude='logs' \
  -e "ssh -i $SSH_KEY -o StrictHostKeyChecking=no" \
  "$PROJECT_ROOT/" "${EC2_USER}@$EC2_IP:/tmp/build-context/"

echo "Building pipeline image on bastion (amd64)..."
ssh -i "$SSH_KEY" ${EC2_USER}@"$EC2_IP" "cd /tmp/build-context && sudo docker build -f Dockerfile.pipeline -t $IMAGE . 2>&1 | tail -3"

echo "Starting pipeline container..."
ssh -i "$SSH_KEY" ${EC2_USER}@"$EC2_IP" bash <<REMOTE
sudo docker run -d --name pipeline \
  -v /home/${EC2_USER}/secrets/pull-secret:/app/data/pull-secret:ro \
  -v /home/${EC2_USER}/secrets/auth.yaml:/app/data/auth.yaml:ro \
  -v /home/${EC2_USER}/.aws:/root/.aws:ro \
  -v /home/${EC2_USER}/.ssh:/root/.ssh:ro \
  -v /tmp:/tmp \
  -e AWS_PROFILE=poweruser \
  -e OPENSHIFT_INSTALL_EXPERIMENTAL_DISABLE_IMAGE_POLICY=true \
  -e OCP_VERSION="${VERSION}" \
  -e SCHEDULE_DEPLOY="${SCHEDULE_DEPLOY}" \
  -e SCHEDULE_CLEANUP="${SCHEDULE_CLEANUP}" \
  -e SCHEDULE_SUB="${SCHEDULE_SUB}" \
  -e WEBHOOK_URL="${WEBHOOK}" \
  $IMAGE
echo "Pipeline container started"
REMOTE

# --- Save bastion details ---
cat > "$BASTION_FILE" <<EOF
instance_id: $INSTANCE_ID
public_ip: $EC2_IP
region: $REGION
instance_type: $INSTANCE_TYPE
vpc_id: $VPC_ID
subnet_id: $SUBNET_ID
security_group_id: $SG_ID
image: $IMAGE
ocp_version: ${VERSION:-bundled}
ssh_command: ssh -i $SSH_KEY ${EC2_USER}@$EC2_IP
monitor: ssh -i $SSH_KEY ${EC2_USER}@$EC2_IP sudo docker logs -f pipeline
EOF

echo ""
echo "========================================="
echo "Pipeline running on EC2"
echo "========================================="
echo "SSH:     ssh -i $SSH_KEY ${EC2_USER}@$EC2_IP"
echo "Monitor: ssh -i $SSH_KEY ${EC2_USER}@$EC2_IP sudo docker logs -f pipeline"
echo "Cleanup: $0 --cleanup"
echo "========================================="
