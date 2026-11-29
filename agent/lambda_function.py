"""
ArchDigest — an always-on agent that reads engineering blogs
and drafts LinkedIn post ideas for a student builder community.

Flow: EventBridge Scheduler -> this Lambda ->
      RSS feeds -> DynamoDB dedup -> LLM (Amazon Bedrock, or Gemini as fallback)
      -> DynamoDB save -> SNS email
"""

import json
import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import boto3

# ---------- Configuration ----------

RSS_FEEDS = [
    ("AWS Architecture Blog", "https://aws.amazon.com/blogs/architecture/feed/"),
    ("Netflix Tech Blog", "https://netflixtechblog.com/feed"),
    ("Cloudflare Blog", "https://blog.cloudflare.com/rss/"),
]

MAX_ARTICLES_PER_RUN = 2          # keep runs small: 2 articles -> 2 LLM calls

TABLE_NAME = os.environ["TABLE_NAME"]          # arch-digest-articles
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]    # arn:aws:sns:...

# LLM provider is a config switch, not a code change:
#   bedrock (default) -> Amazon Bedrock Converse API, IAM auth, no API key
#   gemini            -> Google Gemini free tier, key in SSM Parameter Store
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "bedrock").lower()
BEDROCK_MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "us.amazon.nova-lite-v1:0")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-lite-latest")
GEMINI_PARAM_NAME = os.environ.get("GEMINI_PARAM_NAME", "/arch-digest/gemini-api-key")

# AWS clients are created once, outside the handler,
# so warm invocations reuse them (faster + cheaper).
dynamodb = boto3.resource("dynamodb")
sns = boto3.client("sns")
table = dynamodb.Table(TABLE_NAME)
_bedrock = None
_ssm = None


def log(level, message, **fields):
    """One JSON object per line, so CloudWatch Logs Insights can filter
    and aggregate on fields (e.g. `filter level = "ERROR"`)."""
    print(json.dumps({"level": level, "message": message, **fields}))


# ---------- Step 1: fetch RSS ----------

def fetch_feed(source_name, url):
    """Download one RSS/Atom feed and return a list of
    {source, title, link, summary} dicts (newest first)."""
    req = urllib.request.Request(url, headers={"User-Agent": "ArchDigestAgent/1.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read()

    root = ET.fromstring(raw)
    items = []

    # RSS 2.0: <channel><item>...  |  Atom: <entry>...
    for item in root.iter():
        tag = item.tag.split("}")[-1]          # strip XML namespace
        if tag not in ("item", "entry"):
            continue
        entry = {"source": source_name, "title": "", "link": "", "summary": ""}
        for child in item:
            ctag = child.tag.split("}")[-1]
            if ctag == "title":
                entry["title"] = (child.text or "").strip()
            elif ctag == "link":
                # RSS puts the URL in text; Atom puts it in href=
                entry["link"] = (child.text or child.get("href") or "").strip()
            elif ctag in ("description", "summary", "content"):
                text = child.text or ""
                text = re.sub(r"<[^>]+>", " ", text)      # strip HTML tags
                entry["summary"] = re.sub(r"\s+", " ", text).strip()[:2000]
        if entry["link"]:
            items.append(entry)
    return items


# ---------- Step 2: dedup against DynamoDB ----------

def is_new(article_url):
    """True if we have never processed this URL before."""
    resp = table.get_item(Key={"article_url": article_url})
    return "Item" not in resp


# ---------- Step 3: ask the LLM for drafts ----------

PROMPT_TEMPLATE = """You are a content editor for a community of CS students and junior builders.
Below is an engineering article. Distill it and write LinkedIn post drafts.

Article title: {title}
Source: {source}
Article summary: {summary}
Link: {link}

First extract, in 1-2 sentences each:
1. The business/technical challenge (the pain)
2. The technical bottleneck (why it was hard)
3. The architectural breakthrough (the solution)

Then write 2 LinkedIn post drafts in English, each following this structure:
- Hook: the problem phrased as a surprising question or fact
- Under the Hood: light breakdown of the solution and the tools involved
- The Strategy Angle: why this approach at the macro level (cost? speed? automation?)
- Call to Action: a discussion question aimed at students/junior builders

Write in first person, friendly and curious tone, no marketing buzzwords.
CRITICAL: Only state technical facts that appear in the summary above.
If a technical detail is not in the summary, do not invent or assume it —
keep that part of the draft at a higher level instead.
Keep each draft under 180 words. End each draft with the article link.
Separate the two drafts with a line containing only: ---
"""


def generate_drafts_bedrock(prompt):
    """Amazon Bedrock via the Converse API. Auth is the Lambda's IAM role,
    so there is no API key to store or rotate."""
    global _bedrock
    if _bedrock is None:
        _bedrock = boto3.client("bedrock-runtime")
    resp = _bedrock.converse(
        modelId=BEDROCK_MODEL_ID,
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": 1200, "temperature": 0.5},
    )
    usage = resp.get("usage", {})
    log("INFO", "bedrock call", model=BEDROCK_MODEL_ID,
        input_tokens=usage.get("inputTokens"), output_tokens=usage.get("outputTokens"))
    return resp["output"]["message"]["content"][0]["text"]


def get_gemini_key():
    global _ssm
    if _ssm is None:
        _ssm = boto3.client("ssm")
    resp = _ssm.get_parameter(Name=GEMINI_PARAM_NAME, WithDecryption=True)
    return resp["Parameter"]["Value"]


def generate_drafts_gemini(prompt):
    api_key = get_gemini_key()
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={api_key}"
    )
    body = {
        "contents": [{
            "parts": [{"text": prompt}]
        }]
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # Free-tier APIs rate-limit. Be a polite client: retry with backoff.
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read())
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                wait = 20 * (attempt + 1)          # 20s, then 40s
                log("WARN", "429 from Gemini, backing off", wait_seconds=wait)
                time.sleep(wait)
            else:
                raise


def generate_drafts(article):
    prompt = PROMPT_TEMPLATE.format(**article)
    if LLM_PROVIDER == "gemini":
        return generate_drafts_gemini(prompt)
    return generate_drafts_bedrock(prompt)


# ---------- Step 4: persist + notify ----------

def save_article(article, drafts):
    table.put_item(Item={
        "article_url": article["link"],
        "title": article["title"],
        "source": article["source"],
        "processed_at": datetime.now(timezone.utc).isoformat(),
        "drafts": drafts,
        "llm_provider": LLM_PROVIDER,
    })


def notify(results):
    lines = [f"ArchDigest found {len(results)} new article(s) for you:\n"]
    for article, drafts in results:
        lines.append("=" * 50)
        lines.append(f"{article['title']}  [{article['source']}]")
        lines.append(article["link"])
        lines.append("")
        lines.append(drafts)
        lines.append("")
    sns.publish(
        TopicArn=SNS_TOPIC_ARN,
        Subject=f"ArchDigest: {len(results)} new post drafts ready",
        Message="\n".join(lines),
    )


# ---------- Entry point ----------

def lambda_handler(event, context):
    # Collect candidate articles from all feeds (a few newest per feed)
    candidates = []
    for source_name, feed_url in RSS_FEEDS:
        try:
            candidates.extend(fetch_feed(source_name, feed_url)[:5])
        except Exception as e:
            log("WARN", "feed fetch failed", source=source_name, error=str(e))

    # Keep only articles we haven't processed, up to the per-run cap
    fresh = [a for a in candidates if is_new(a["link"])][:MAX_ARTICLES_PER_RUN]
    log("INFO", "run started", provider=LLM_PROVIDER,
        candidates=len(candidates), new=len(fresh))

    if not candidates:
        # Every feed failed: that's an outage, not a quiet day.
        raise RuntimeError("All RSS feeds failed to fetch")

    if not fresh:
        log("INFO", "nothing new, going back to sleep")
        return {"processed": 0}

    results = []
    for article in fresh:
        try:
            if LLM_PROVIDER == "gemini":
                time.sleep(5)   # spacing between free-tier Gemini calls
            drafts = generate_drafts(article)
            save_article(article, drafts)
            results.append((article, drafts))
        except Exception as e:
            log("ERROR", "article processing failed", link=article["link"], error=str(e))

    if results:
        notify(results)

    if len(results) < len(fresh):
        # Fail the invocation so the CloudWatch Errors alarm fires,
        # instead of the failure hiding in the logs.
        raise RuntimeError(f"{len(fresh) - len(results)} of {len(fresh)} articles failed")

    return {"processed": len(results)}
