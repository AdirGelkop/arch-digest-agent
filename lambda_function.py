"""
ArchDigest — an always-on agent that reads engineering blogs
and drafts LinkedIn post ideas for a student builder community.

Flow: EventBridge (cron) -> this Lambda ->
      RSS feeds -> DynamoDB dedup -> Gemini API -> DynamoDB save -> SNS email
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

MAX_ARTICLES_PER_RUN = 2          # keep runs small: 2 articles -> 2 Gemini calls
GEMINI_MODEL = "gemini-flash-lite-latest"
PARAM_NAME = "/arch-digest/gemini-api-key"

TABLE_NAME = os.environ["TABLE_NAME"]          # arch-digest-articles
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]    # arn:aws:sns:...

# AWS clients are created once, outside the handler,
# so warm invocations reuse them (faster + cheaper).
ssm = boto3.client("ssm")
dynamodb = boto3.resource("dynamodb")
sns = boto3.client("sns")
table = dynamodb.Table(TABLE_NAME)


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


# ---------- Step 3: ask Gemini for drafts ----------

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


def get_gemini_key():
    resp = ssm.get_parameter(Name=PARAM_NAME, WithDecryption=True)
    return resp["Parameter"]["Value"]


def generate_drafts(api_key, article):
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={api_key}"
    )
    body = {
        "contents": [{
            "parts": [{"text": PROMPT_TEMPLATE.format(**article)}]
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
                print(f"429 from Gemini, retrying in {wait}s...")
                time.sleep(wait)
            else:
                raise


# ---------- Step 4: persist + notify ----------

def save_article(article, drafts):
    table.put_item(Item={
        "article_url": article["link"],
        "title": article["title"],
        "source": article["source"],
        "processed_at": datetime.now(timezone.utc).isoformat(),
        "drafts": drafts,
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
    api_key = get_gemini_key()

    # Collect candidate articles from all feeds (a few newest per feed)
    candidates = []
    for source_name, feed_url in RSS_FEEDS:
        try:
            candidates.extend(fetch_feed(source_name, feed_url)[:5])
        except Exception as e:
            print(f"WARN: failed to fetch {source_name}: {e}")

    # Keep only articles we haven't processed, up to the per-run cap
    fresh = [a for a in candidates if is_new(a["link"])][:MAX_ARTICLES_PER_RUN]
    print(f"Candidates: {len(candidates)}, new: {len(fresh)}")

    if not fresh:
        print("Nothing new today. Going back to sleep.")
        return {"processed": 0}

    results = []
    for article in fresh:
        try:
            time.sleep(5)   # spacing between Gemini calls
            drafts = generate_drafts(api_key, article)
            save_article(article, drafts)
            results.append((article, drafts))
        except Exception as e:
            print(f"ERROR processing {article['link']}: {e}")

    if results:
        notify(results)

    return {"processed": len(results)}
