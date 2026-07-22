# ArchDigest 🤖

An always-on AI agent that reads engineering blogs while you sleep
and drafts LinkedIn post ideas for a student builder community.

Built for the AWS Builder Center "Always-On Agent" Weekend Challenge.

## What it does
Twice a week (Sun & Wed, 07:00 Israel time) the agent wakes up,
pulls fresh articles from top engineering blogs (AWS Architecture,
Netflix, Cloudflare), skips anything it has already seen, distills
each article into: the business pain → the technical bottleneck →
the architectural breakthrough, and emails me 2 ready-to-edit
LinkedIn drafts. I review, polish, publish (human-in-the-loop).

## Architecture
EventBridge Scheduler (cron, timezone-aware)
  → AWS Lambda (Python 3.13, stdlib only — no external deps)
    → RSS feeds (urllib + ElementTree)
    → DynamoDB (dedup memory + drafts archive)
    → Google Gemini API (free tier, key in SSM Parameter Store)
    → SNS (email notification)

## Cost
$0.00. Everything runs inside AWS Always-Free tier;
LLM calls use Gemini's free tier.

## Setup
1. Store your Gemini API key in SSM Parameter Store as a
   SecureString: `/arch-digest/gemini-api-key`
2. Create a DynamoDB table `arch-digest-articles`
   (partition key: `article_url`, on-demand)
3. Create an SNS topic + email subscription
4. Deploy `lambda_function.py` (Python 3.13, arm64, 256MB,
   2 min timeout) with env vars `TABLE_NAME`, `SNS_TOPIC_ARN`
5. IAM: least-privilege role (see `iam-policy.json`)
6. Schedule: `cron(0 7 ? * 1,4 *)` in EventBridge Scheduler
