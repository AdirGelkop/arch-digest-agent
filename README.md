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
    EB["EventBridge Scheduler<br/>cron(0 7 ? * 1,4 *)<br/>Asia/Jerusalem TZ · no retries"] -->|"invokes (Sun & Wed 07:00)"| L

    subgraph L ["AWS Lambda — ArchDigest agent"]
        direction TB
        F["1\. Fetch RSS feeds<br/>urllib + ElementTree<br/>(stdlib only, no deps)"]
        D["2\. Dedup check<br/>GetItem per article URL"]
        G["3\. Distill + draft<br/>pain → bottleneck → breakthrough<br/>2 LinkedIn drafts per article"]
        S["4\. Persist + notify"]
        F --> D --> G --> S
    end

    RSS["Engineering blogs<br/>AWS Architecture / Netflix / Cloudflare"] -->|HTTPS| F
    BR["Amazon Bedrock<br/>Amazon Nova Lite · Converse API<br/>IAM auth, no API key"] <-->|InvokeModel| G
    GEM["Fallback: Google Gemini<br/>key in SSM SecureString<br/>(LLM_PROVIDER=gemini)"] -.-> G
    DDB[("DynamoDB<br/>PK: article_url · on-demand")] <--> D
    S -->|PutItem: drafts archive| DDB
    S -->|Publish| SNS["SNS topic"]
    SNS -->|email| ME["Me 📱<br/>review → polish → publish<br/>(human-in-the-loop)"]
    L -->|Errors metric| CW["CloudWatch alarm"] -->|alert| SNS
    BUD["AWS Budget<br/>$1/month"] -->|email at 50% actual / 100% forecast| ME
```

**Runtime:** Python 3.13 · arm64 · 256 MB · 2 min timeout · zero external dependencies
**Infrastructure as code:** AWS CDK (Python), one stack in [`infra/`](infra/)
**Security:** least-privilege IAM generated per resource (DynamoDB GetItem/PutItem on one table, Publish on one topic, InvokeModel on one model), no long-lived secrets on the default path
**Observability:** structured JSON logs (CloudWatch Logs Insights ready), Errors alarm to email, token usage logged per call

## Cost
About **$0.002 per month**. Each run makes 2 LLM calls (≈1k input + ≈0.5k output tokens each),
about 8 runs a month, on Amazon Nova Lite. Lambda, DynamoDB, SNS, Scheduler and CloudWatch
stay inside the free tier. A $1 monthly AWS Budget emails a warning long before anything real is billed.
Switching to the Gemini free tier brings it back to $0 with one config value.

## Deploy
Prerequisites: an AWS account, AWS CLI credentials, Node.js (for the CDK CLI) and Python 3.12+.

```bash
npm install -g aws-cdk
cd infra
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cdk bootstrap                      # once per account/region
cdk deploy -c notification_email=you@example.com
```

Confirm the SNS subscription email AWS sends you. That's it: the schedule is live.

To run on Gemini instead of Bedrock, store the key once as a SecureString and redeploy:

```bash
aws ssm put-parameter --name /arch-digest/gemini-api-key --type SecureString --value "<key>"
cdk deploy -c notification_email=you@example.com -c llm_provider=gemini
```

To test a run without waiting for Sunday, invoke the function from the Lambda console
(any test event works) and watch the email arrive.

## Lessons learned
- **Free-tier LLM APIs rate-limit hard.** The first version hit HTTP 429 from Gemini, which is why
  the code caps a run at 2 articles, spaces calls 5 s apart, and retries with backoff (20 s, then 40 s).
  Moving to Bedrock removed the problem and the API key with it.
- **LLMs fill gaps with confident fiction.** RSS summaries are short, and early drafts "added" technical
  details the article never said. The prompt now says to state only facts present in the summary and
  stay high-level otherwise. For content that goes out under my name, this rule matters more than style.
- **"RSS" is not one format.** Feeds mix RSS 2.0 (URL in the link text) and Atom (URL in `href`).
  The parser strips XML namespaces and handles both, with the standard library only, so the function
  has zero dependencies and no layer to maintain.
- **Dedup is what makes it an agent and not a cron spammer.** A DynamoDB GetItem per URL is the entire
  memory of the agent, costs nothing, and doubles as an archive of every draft.
- **Silent failures are the real risk of "always-on".** The first version caught every error and printed it,
  so a broken run looked exactly like a quiet day. Now a run that fails raises, the Errors alarm emails me,
  and the schedule does not retry (no duplicate emails).
- **ClickOps doesn't scale past one person.** The original setup was six manual console steps.
  Rewriting it in CDK made the least-privilege IAM, the alarm and the budget part of the design
  instead of a checklist someone has to remember.
- **Build it, then use it.** Running it for weeks showed the digest is still too noisy for me to use
  every time. Next step: filter by an interest profile before drafting.
