#!/usr/bin/env bash
# Deploys the AIOps agent stack. Run from the repository root: ./aiops/deploy.sh
set -euo pipefail
REGION=us-east-1
cd "$(dirname "$0")"

read -rsp "GitHub token (input hidden): " GITHUB_TOKEN; echo
ADMIN_CIDR="$(curl -s https://checkip.amazonaws.com)/32"
BUCKET=$(aws cloudformation describe-stacks --region $REGION --stack-name aidev-pipeline \
  --query "Stacks[0].Outputs[?OutputKey=='ArtifactBucketName'].OutputValue" --output text)
TOPIC=$(aws sns list-topics --region $REGION \
  --query "Topics[?contains(TopicArn, 'aidev-pipeline-ReviewTopic')].TopicArn | [0]" --output text)

echo "Admin address for SSH: $ADMIN_CIDR"
echo "Notification topic:    $TOPIC"

aws cloudformation package --region $REGION --template-file aiops-agent.yaml \
  --s3-bucket "$BUCKET" --s3-prefix aiops-agent --output-template-file /tmp/aiops-agent.packaged.yaml

aws cloudformation deploy --region $REGION --stack-name aidev-aiops-agent \
  --template-file /tmp/aiops-agent.packaged.yaml --capabilities CAPABILITY_IAM \
  --parameter-overrides "GitHubToken=$GITHUB_TOKEN" "AdminCidr=$ADMIN_CIDR" "NotifyTopicArn=$TOPIC"

echo "AIOps agent deployed."
