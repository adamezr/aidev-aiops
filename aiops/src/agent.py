"""AIOps agent.

Starts when the disk usage alarm on the web server goes into ALARM. It collects evidence
(disk metrics, the SSH login log and the security group), asks Claude on Amazon Bedrock for
the root cause and a fixed CloudFormation template, and opens a GitHub pull request with the
fix and its evidence. It has read-only access to AWS: a person decides whether to merge.
"""

import base64
import json
import os
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import boto3

REGION = os.environ.get("AWS_REGION", "us-east-1")
MODEL_ID = os.environ["MODEL_ID"]
REPO = os.environ["GITHUB_REPO"]                     # e.g. adamezr/aidev-aiops
BASE_BRANCH = os.environ.get("GITHUB_BRANCH", "main")
TEMPLATE_PATH = os.environ.get("TEMPLATE_PATH", "infra/lamp-server.yaml")
TOKEN_SECRET = os.environ["GITHUB_TOKEN_SECRET"]
ADMIN_CIDR = os.environ["ADMIN_CIDR"]                # the only address that should reach SSH
LOG_GROUP = os.environ["AUTH_LOG_GROUP"]
NOTIFY_TOPIC = os.environ.get("NOTIFY_TOPIC_ARN", "")

cloudwatch = boto3.client("cloudwatch", region_name=REGION)
logs = boto3.client("logs", region_name=REGION)
ec2 = boto3.client("ec2", region_name=REGION)
bedrock = boto3.client("bedrock-runtime", region_name=REGION)

PROMPT = """You are an AIOps agent investigating a production alert on AWS.
A CloudWatch alarm fired. Use the evidence to find the ROOT CAUSE, not just the symptom,
then fix the CloudFormation template that deployed the server.

Evidence:
{evidence}

Current template ({path}):
<current_template>
{template}
</current_template>

Rules for the fix:
- Change only what is needed to fix the root cause and prevent it from happening again.
- Allow SSH only from {admin_cidr}.
- If log rotation is disabled, restore it.
- Lower the DiskAlarmThreshold default to 60 so the problem is caught earlier.
- Keep everything else, including the DEMO TOOLING section, the monitoring setup and all
  comments, unless a comment describes a risk you fixed (then update that comment).
- The result must be a complete, valid CloudFormation template.

Reply in exactly this format:
<diagnosis>
Root cause, symptom and how they connect, in under 150 words of plain text.
</diagnosis>
<changes>
A short bullet list of the template changes.
</changes>
<template>
The complete fixed template.
</template>
"""


def disk_evidence(instance_id):
    end = datetime.now(timezone.utc)
    stats = cloudwatch.get_metric_statistics(
        Namespace="AIDevAIOps", MetricName="disk_used_percent",
        Dimensions=[{"Name": "InstanceId", "Value": instance_id}, {"Name": "path", "Value": "/"}],
        StartTime=end - timedelta(minutes=60), EndTime=end, Period=300, Statistics=["Maximum"],
    )
    points = sorted(stats["Datapoints"], key=lambda p: p["Timestamp"])
    return [f"{p['Timestamp']:%H:%M} UTC: {p['Maximum']:.1f}%" for p in points]


def run_insights(query, minutes=60):
    end = int(time.time())
    qid = logs.start_query(logGroupName=LOG_GROUP, startTime=end - minutes * 60,
                           endTime=end, queryString=query)["queryId"]
    for _ in range(30):
        result = logs.get_query_results(queryId=qid)
        if result["status"] in ("Complete", "Failed", "Cancelled", "Timeout"):
            break
        time.sleep(1)
    return [{f["field"]: f["value"] for f in row} for row in result.get("results", [])]


def login_evidence():
    failed = r"/Failed password|Invalid user|invalid user|authenticating user/"
    totals = run_insights(f"filter @message like {failed} | stats count(*) as attempts")
    top = run_insights(
        f"filter @message like {failed} "
        r"| parse @message /from (?<ip>\d+\.\d+\.\d+\.\d+)/ "
        "| stats count(*) as attempts by ip | sort attempts desc | limit 10"
    )
    sizes = logs.describe_log_groups(logGroupNamePrefix=LOG_GROUP)["logGroups"]
    return {
        "failed_logins_last_hour": totals[0]["attempts"] if totals else "0",
        "distinct_source_ips_in_top_10": len(top),
        "top_source_ips": [f"{r.get('ip')}: {r.get('attempts')}" for r in top],
        "auth_log_stored_bytes": sizes[0].get("storedBytes", 0) if sizes else 0,
    }


def security_group_evidence(instance_id):
    reservations = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"]
    group_ids = [g["GroupId"] for g in reservations[0]["Instances"][0]["SecurityGroups"]]
    rules = []
    for group in ec2.describe_security_groups(GroupIds=group_ids)["SecurityGroups"]:
        for perm in group["IpPermissions"]:
            for rng in perm.get("IpRanges", []):
                rules.append(f"{group['GroupId']}: tcp {perm.get('FromPort')}-{perm.get('ToPort')} from {rng['CidrIp']}")
    return rules


def github(method, path, body=None):
    token = boto3.client("secretsmanager", region_name=REGION).get_secret_value(
        SecretId=TOKEN_SECRET)["SecretString"].strip()
    request = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "User-Agent": "aidev-aiops-agent"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read() or b"{}")


def ask_claude(evidence, template):
    response = bedrock.converse(
        modelId=MODEL_ID,
        messages=[{"role": "user", "content": [{"text": PROMPT.format(
            evidence=json.dumps(evidence, indent=2, default=str), path=TEMPLATE_PATH,
            template=template, admin_cidr=ADMIN_CIDR)}]}],
        inferenceConfig={"maxTokens": 8000, "temperature": 0},
    )
    text = response["output"]["message"]["content"][0]["text"]

    def section(name):
        match = re.search(rf"<{name}>\s*(.*?)\s*</{name}>", text, re.S)
        if not match:
            raise ValueError(f"Claude's reply has no <{name}> section")
        return match.group(1).strip()

    fixed = re.sub(r"^```(?:yaml)?\s*|\s*```$", "", section("template")).strip() + "\n"
    if "AWSTemplateFormatVersion" not in fixed or "Resources:" not in fixed:
        raise ValueError("Claude's template is incomplete")
    return section("diagnosis"), section("changes"), fixed


def open_pull_request(diagnosis, changes, fixed, evidence):
    branch = f"aiops/fix-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
    base_sha = github("GET", f"/git/ref/heads/{BASE_BRANCH}")["object"]["sha"]
    github("POST", "/git/refs", {"ref": f"refs/heads/{branch}", "sha": base_sha})
    current = github("GET", f"/contents/{TEMPLATE_PATH}?ref={branch}")
    github("PUT", f"/contents/{TEMPLATE_PATH}", {
        "message": "AIOps fix: restrict SSH, restore log rotation, lower disk alarm",
        "content": base64.b64encode(fixed.encode()).decode(),
        "sha": current["sha"], "branch": branch,
    })
    body = (
        "## AIOps agent diagnosis\n\n" + diagnosis +
        "\n\n## Proposed changes\n\n" + changes +
        "\n\n## Evidence\n\n```json\n" + json.dumps(evidence, indent=2, default=str) + "\n```\n\n"
        f"Model: `{MODEL_ID}`. Merging this pull request starts the pipeline, so the fix is "
        "reviewed by the AI coding agent and approved by a person before it deploys."
    )
    pr = github("POST", "/pulls", {"title": "AIOps fix: open SSH port filled the disk",
                                   "head": branch, "base": BASE_BRANCH, "body": body})
    return pr["html_url"]


def handler(event, context):
    detail = event.get("detail", {})
    if detail.get("state", {}).get("value") != "ALARM":
        return {"skipped": "not an ALARM state"}
    metric = detail["configuration"]["metrics"][0]["metricStat"]["metric"]
    instance_id = metric["dimensions"]["InstanceId"]

    evidence = {
        "alarm": detail.get("alarmName"),
        "alarm_reason": detail["state"].get("reason"),
        "instance_id": instance_id,
        "disk_used_percent_last_hour": disk_evidence(instance_id),
        "ssh_login_log": login_evidence(),
        "security_group_ingress": security_group_evidence(instance_id),
    }
    print(json.dumps(evidence, indent=2, default=str))

    template = base64.b64decode(
        github("GET", f"/contents/{TEMPLATE_PATH}?ref={BASE_BRANCH}")["content"]).decode()
    diagnosis, changes, fixed = ask_claude(evidence, template)
    print(diagnosis)
    url = open_pull_request(diagnosis, changes, fixed, evidence)
    print(f"Pull request: {url}")

    if NOTIFY_TOPIC:
        boto3.client("sns", region_name=REGION).publish(
            TopicArn=NOTIFY_TOPIC, Subject="AIOps agent: fix proposed for review",
            Message=f"{diagnosis}\n\nProposed changes:\n{changes}\n\nReview the pull request: {url}",
        )
    return {"pull_request": url}
