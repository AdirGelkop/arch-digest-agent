# ArchDigest 🤖

An always-on AI agent on AWS that reads the week's AWS, AI, startup and leadership news
and emails me the **2 strongest LinkedIn post ideas** every Saturday morning.
It picks and explains ideas. It never writes the post: that part stays mine.

Originally built for the AWS Builder Center "Always-On Agent" Weekend Challenge
([v1 write-up on Medium](https://medium.com/@adirgelkop/weekend-agent-challenge-archdigest-an-agent-that-reads-engineering-blogs-so-my-community-doesnt-77df82f90bf0)).
v2 moved it to Amazon Bedrock and infrastructure as code, and changed what it sends (see Lessons learned).

## What it does
Every Saturday at 09:00 (Israel time) the agent:
1. Reads 10 feeds: AWS News, What's New, Architecture, Machine Learning and Startups blogs,
   Netflix Tech Blog, Cloudflare Blog, TechCrunch Startups, Hacker News (best) and First Round Review.
2. Keeps items from the last 7 days that it has never seen before (up to 80).
3. Makes **one** call to Amazon Bedrock (Amazon Nova Lite) to pick the 2 strongest post ideas
   for my audience, from different areas, without repeating anything sent in the last 8 weeks.
4. Drops any idea whose links did not come from this week's items (no invented URLs).
5. Emails me the 2 ideas in plain text, then remembers what it read and sent.

## Architecture

```mermaid
flowchart LR
    EB["EventBridge Scheduler<br/>cron(0 9 ? * 7 *)<br/>Asia/Jerusalem · no retries"] --> L

    subgraph L ["AWS Lambda · Python 3.13 · arm64 · stdlib only"]
        direction LR
        F["1\. Read 10 feeds<br/>RSS + Atom"] --> D["2\. Drop seen items<br/>max 80"] --> P["3\. Pick top 2<br/>one LLM call"] --> V["4\. Validate links"] --> S["5\. Email + remember"]
    end

    RSS["AWS · AI · startups<br/>leadership feeds"] -->|HTTPS| F
    DDB[("DynamoDB<br/>seen items (TTL 60d)<br/>ideas archive")] <--> D
    BR["Amazon Bedrock<br/>Nova Lite · Converse API<br/>IAM auth, no API key"] <--> P
    GEM["Fallback: Gemini<br/>key in SSM SecureString"] -.-> P
    S --> DDB
    S -->|Publish| SNS["SNS topic"] -->|email| ME["Me 📱"]
    L -->|Errors metric| CW["CloudWatch alarm"] --> SNS
```

**Infrastructure as code:** AWS CDK (Python), one stack in [`infra/`](infra/)
**Security:** least-privilege IAM (only the DynamoDB actions the code uses, Publish on one topic,
InvokeModel on one model), no long-lived secrets on the default path
**Observability:** JSON logs with item counts and token usage per run, Errors alarm to email

## Cost
About **$0.08 per year**. One Nova Lite call a week with up to ~20k input and 1.5k output tokens.
Lambda, DynamoDB, SNS, Scheduler and CloudWatch stay inside the AWS Free Tier.
Built-in caps keep it that way: one call a week, no retries, max 80 items × 300 characters,
max 1,500 output tokens, one run at a time. Switching to the Gemini free tier makes it $0.

## Deploy
Prerequisites: an AWS account with credentials, Node.js (CDK CLI) and Python 3.12+.

```bash
npm install -g aws-cdk
cd infra
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cdk bootstrap                      # once per account/region
cdk deploy -c notification_email=you@example.com
```

Confirm the SNS subscription email, then test a run from the Lambda console
(any test event) instead of waiting for Saturday.

To run on Gemini instead of Bedrock:

```bash
aws ssm put-parameter --name /arch-digest/gemini-api-key --type SecureString --value "<key>"
cdk deploy -c notification_email=you@example.com -c llm_provider=gemini
```

## Lessons learned
1. **Build it, then use it.** v1 emailed me post drafts I didn't use: too noisy. v2 sends 2 ideas a week, and the writing stays mine.
2. **Never trust a link the model gives you.** Every link is checked against the items the model was given.
3. **ClickOps doesn't scale.** Six manual console steps became one `cdk deploy`.
