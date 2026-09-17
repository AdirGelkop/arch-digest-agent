# ArchDigest 🤖

https://medium.com/@adirgelkop/weekend-agent-challenge-archdigest-an-agent-that-reads-engineering-blogs-so-my-community-doesnt-77df82f90bf0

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

```mermaid
flowchart TD
    EB["EventBridge Scheduler<br/>cron(0 7 ? * 1,4 *)<br/>Asia/Jerusalem TZ"] -->|"invokes (Sun & Wed 07:00)"| L

    subgraph L ["AWS Lambda — arch-digest-agent"]
        direction TB
        F["1\. Fetch RSS feeds<br/>urllib + ElementTree<br/>(stdlib only, no deps)"]
        D["2\. Dedup check<br/>GetItem per article URL"]
        G["3\. Distill + draft<br/>pain → bottleneck → breakthrough<br/>2 LinkedIn drafts per article"]
        S["4\. Persist + notify"]
        F --> D --> G --> S
    end

    RSS["Engineering blogs<br/>AWS Architecture / Netflix / Cloudflare"] -->|HTTPS| F
    SSM["SSM Parameter Store<br/>SecureString: Gemini API key"] -->|GetParameter| G
    GEM["Google Gemini API<br/>gemini-flash-lite-latest<br/>free tier, retry w/ backoff"] <-->|HTTPS POST| G
    DDB[("DynamoDB<br/>arch-digest-articles<br/>PK: article_url · on-demand")] <--> D
    S -->|PutItem: drafts archive| DDB
    S -->|Publish| SNS["SNS topic<br/>arch-digest-notifications"]
    SNS -->|email| ME["Me 📱<br/>review → polish → publish<br/>(human-in-the-loop)"]
```

**Runtime:** Python 3.13 · arm64 · 256 MB · 2 min timeout · zero external dependencies
**Security:** least-privilege IAM (scoped to the 3 exact resources), encrypted API key, public-repo-safe
**Cost:** $0 — AWS Always-Free tier + Gemini free tier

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
