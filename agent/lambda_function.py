"""
ArchDigest v2 — a weekly agent that scans AWS, AI, startup and leadership
feeds and emails me the 2 strongest LinkedIn post IDEAS of the week.
It never drafts posts: writing stays with me.

Flow: EventBridge Scheduler (Sat 09:00) -> this Lambda ->
      fetch feeds -> drop already-seen items (DynamoDB) ->
      ONE LLM call picks the top 2 ideas (Amazon Bedrock, Gemini fallback) ->
      validate links -> save ideas + seen items (DynamoDB) -> SNS email
"""

import json
import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import boto3
from boto3.dynamodb.conditions import Key

# ---------- Configuration ----------

FEEDS = [
    ("AWS News Blog", "https://aws.amazon.com/blogs/aws/feed/"),
    ("AWS What's New", "https://aws.amazon.com/about-aws/whats-new/recent/feed/"),
    ("AWS Architecture Blog", "https://aws.amazon.com/blogs/architecture/feed/"),
    ("AWS Machine Learning Blog", "https://aws.amazon.com/blogs/machine-learning/feed/"),
    ("AWS Startups Blog", "https://aws.amazon.com/blogs/startups/feed/"),
    ("Netflix Tech Blog", "https://netflixtechblog.com/feed"),
    ("Cloudflare Blog", "https://blog.cloudflare.com/rss/"),
    ("TechCrunch Startups", "https://techcrunch.com/category/startups/feed/"),
    ("Hacker News (best)", "https://hnrss.org/best"),
    ("First Round Review", "https://review.firstround.com/feed.xml"),
]

LOOKBACK_DAYS = 7          # only items published in the last week
MAX_PER_FEED = 8           # newest N items per feed
MAX_ITEMS = 80             # hard cap on what goes to the model
SUMMARY_CHARS = 300        # per-item summary length sent to the model
MIN_NEW_ITEMS = 5          # fewer than this = "quiet week" email, no LLM call
NO_REPEAT_WEEKS = 8        # past ideas the model must not repeat
SEEN_TTL_DAYS = 60         # DynamoDB TTL for seen items
MAX_OUTPUT_TOKENS = 1500

TABLE_NAME = os.environ["TABLE_NAME"]
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]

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

ABOUT_ADIR = (
    "Adir Gelkop is an AWS Student Builder Group Leader at Reichman University (M.Sc. CS), "
    "where he founded and runs a weekly AWS club for students, and a volunteer mentor in "
    "Flip the Script Israel, guiding juniors into AWS and DevOps roles. He builds serverless "
    "projects on AWS, including this agent. In 2027 his LinkedIn focuses on: AWS and cloud news, "
    "community building, AI/ML and models, startups and the tech industry, and above all "
    "interpersonal skills, leadership and taking initiative. His audience is students, juniors "
    "and early-career engineers in Israel's tech scene. He wants ideas he can turn into posts "
    "with a personal take, not news recaps."
)


def log(level, message, **fields):
    """One JSON object per line, so CloudWatch Logs Insights can filter
    and aggregate on fields (e.g. `filter level = "ERROR"`)."""
    print(json.dumps({"level": level, "message": message, **fields}))


# ---------- Step 1: fetch feeds ----------

def _parse_date(text):
    text = (text or "").strip()
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)            # RSS: RFC 822
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))   # Atom: ISO 8601
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")       # strip HTML tags
    return re.sub(r"\s+", " ", text).strip()


def fetch_feed(source_name, url):
    """Download one RSS/Atom feed and return a list of
    {source, title, link, summary, published} dicts."""
    req = urllib.request.Request(url, headers={"User-Agent": "ArchDigestAgent/2.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read()

    root = ET.fromstring(raw)
    items = []
    # RSS 2.0: <channel><item>...  |  Atom: <entry>...
    for item in root.iter():
        if item.tag.split("}")[-1] not in ("item", "entry"):
            continue
        entry = {"source": source_name, "title": "", "link": "", "summary": "", "published": None}
        for child in item:
            ctag = child.tag.split("}")[-1]          # strip XML namespace
            if ctag == "title":
                entry["title"] = _clean(child.text)
            elif ctag == "link" and not entry["link"]:
                # RSS puts the URL in text; Atom puts it in href=
                entry["link"] = (child.text or child.get("href") or "").strip()
            elif ctag in ("description", "summary") and not entry["summary"]:
                entry["summary"] = _clean(child.text)[:SUMMARY_CHARS]
            elif ctag in ("pubDate", "published", "updated", "date") and not entry["published"]:
                entry["published"] = _parse_date(child.text)
        if entry["link"] and entry["title"]:
            items.append(entry)
    return items


def collect_candidates(now):
    cutoff = now - timedelta(days=LOOKBACK_DAYS)
    candidates, failed = [], []
    for source_name, url in FEEDS:
        try:
            items = fetch_feed(source_name, url)
        except Exception as e:
            failed.append(source_name)
            log("WARN", "feed fetch failed", source=source_name, error=str(e))
            continue
        recent = [i for i in items if i["published"] is None or i["published"] >= cutoff]
        candidates.extend(recent[:MAX_PER_FEED])
    if len(failed) == len(FEEDS):
        # Every feed failed: that's an outage, not a quiet week.
        raise RuntimeError("All feeds failed to fetch")
    return candidates, failed


# ---------- Step 2: memory (DynamoDB) ----------
# One table, two kinds of items:
#   pk="seen#<url>", sk="-"         an item already sent to the model (TTL 60 days)
#   pk="idea",       sk="<date>#n"  an idea already emailed (kept as an archive)

def is_seen(url):
    return "Item" in table.get_item(Key={"pk": f"seen#{url}", "sk": "-"})


def recent_idea_titles(now):
    since = (now - timedelta(weeks=NO_REPEAT_WEEKS)).date().isoformat()
    resp = table.query(KeyConditionExpression=Key("pk").eq("idea") & Key("sk").gte(since))
    return [i["title"] for i in resp.get("Items", [])]


def mark_seen(items, now):
    expires = int((now + timedelta(days=SEEN_TTL_DAYS)).timestamp())
    with table.batch_writer() as batch:
        for i in items:
            batch.put_item(Item={"pk": f"seen#{i['link']}", "sk": "-", "expires_at": expires})


def save_ideas(ideas, now):
    day = now.date().isoformat()
    for n, idea in enumerate(ideas, start=1):
        table.put_item(Item={
            "pk": "idea",
            "sk": f"{day}#{n}",
            "title": idea["title"],
            "area": idea["area"],
            "what_happened": idea["what_happened"],
            "why_it_fits": idea["why_it_fits"],
            "links": idea["links"],
            "llm_provider": LLM_PROVIDER,
        })


# ---------- Step 3: one LLM call picks the top 2 ideas ----------

PROMPT_TEMPLATE = """You help Adir pick LinkedIn post topics. You do NOT write posts.

About Adir:
{about}

Below are {count} items published this week. Pick the 2 strongest post IDEAS for Adir.
An idea can come from one item or connect several items.

How to choose:
1. Fit with Adir's 2027 LinkedIn focus (see above). Leadership, community and initiative angles are a plus.
2. Prefer fresh, concrete news or trends he can have an opinion on, over generic how-to content.
3. The 2 ideas must be from different areas.
4. Do NOT repeat any of these recent topics: {recent}

Rules:
- Use only facts stated in the items below. Do not invent numbers, names or details.
- Do not write a post, hook, call to action or hashtags. Describe the idea only.
- "links" must be copied exactly from the items' "link" fields. 1 to 3 links per idea.

Return ONLY this JSON, nothing else:
{{"ideas": [
  {{"title": "short idea title, max 12 words",
    "area": "one of: AWS, AI/ML, Startups, Tech industry, Leadership, Community",
    "what_happened": "2-3 sentences: the news or trend, facts from the items only",
    "why_it_fits": "1 sentence: why this fits Adir's audience or experience",
    "links": ["..."]}},
  {{...}}
]}}

Items (JSON lines):
{items}
"""


def build_prompt(candidates, recent_titles):
    lines = "\n".join(
        json.dumps({"source": c["source"], "title": c["title"],
                    "summary": c["summary"], "link": c["link"]}, ensure_ascii=False)
        for c in candidates
    )
    recent = "; ".join(recent_titles) if recent_titles else "(none yet)"
    return PROMPT_TEMPLATE.format(about=ABOUT_ADIR, count=len(candidates),
                                  recent=recent, items=lines)


def call_bedrock(prompt):
    """Amazon Bedrock via the Converse API. Auth is the Lambda's IAM role,
    so there is no API key to store or rotate."""
    global _bedrock
    if _bedrock is None:
        _bedrock = boto3.client("bedrock-runtime")
    resp = _bedrock.converse(
        modelId=BEDROCK_MODEL_ID,
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": MAX_OUTPUT_TOKENS, "temperature": 0.4},
    )
    usage = resp.get("usage", {})
    log("INFO", "bedrock call", model=BEDROCK_MODEL_ID,
        input_tokens=usage.get("inputTokens"), output_tokens=usage.get("outputTokens"))
    return resp["output"]["message"]["content"][0]["text"]


def call_gemini(prompt):
    global _ssm
    if _ssm is None:
        _ssm = boto3.client("ssm")
    api_key = _ssm.get_parameter(Name=GEMINI_PARAM_NAME, WithDecryption=True)["Parameter"]["Value"]
    url = ("https://generativelanguage.googleapis.com/v1beta/models/"
           f"{GEMINI_MODEL}:generateContent?key={api_key}")
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": MAX_OUTPUT_TOKENS, "temperature": 0.4,
                             "responseMimeType": "application/json"},
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    # Free-tier APIs rate-limit. Be a polite client: retry with backoff.
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read())
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                wait = 20 * (attempt + 1)
                log("WARN", "429 from Gemini, backing off", wait_seconds=wait)
                time.sleep(wait)
            else:
                raise


def call_llm(prompt):
    return call_gemini(prompt) if LLM_PROVIDER == "gemini" else call_bedrock(prompt)


def parse_ideas(text, candidates):
    """Parse the model's JSON and keep only ideas that are complete and whose
    links all came from this week's items (no invented URLs)."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError("LLM returned no JSON")
    ideas = json.loads(match.group(0)).get("ideas", [])
    allowed = {c["link"] for c in candidates}
    valid = []
    for idea in ideas:
        fields = ("title", "area", "what_happened", "why_it_fits")
        links = idea.get("links") or []
        if not all(isinstance(idea.get(f), str) and idea[f].strip() for f in fields):
            log("WARN", "idea dropped: missing field", idea=idea)
        elif not links or not all(l in allowed for l in links):
            log("WARN", "idea dropped: link not from this week's items", links=links)
        else:
            valid.append({**{f: idea[f].strip() for f in fields}, "links": links[:3]})
    return valid[:2]


# ---------- Step 4: email ----------

RULE = "=" * 40


def week_label(now):
    return f"{now:%b} {now.day}, {now.year}"


def format_email(ideas, scanned, source_count, now):
    lines = ["ArchDigest - your 2 post ideas for this week", f"Week of {week_label(now)}", ""]
    for n, idea in enumerate(ideas, start=1):
        lines += ["", RULE, f"IDEA {n}: {idea['title']}", f"Area: {idea['area']}", RULE, "",
                  "What happened", idea["what_happened"], "",
                  "Why it fits you", idea["why_it_fits"], "",
                  "Sources"] + [f"- {link}" for link in idea["links"]] + [""]
    lines += ["", "-" * 40, f"Scanned {scanned} items from {source_count} sources.",
              "ArchDigest v2 - github.com/AdirGelkop/arch-digest-agent"]
    return "\n".join(lines)


def send(subject, body):
    sns.publish(TopicArn=SNS_TOPIC_ARN, Subject=subject[:100], Message=body)


# ---------- Entry point ----------

def lambda_handler(event, context):
    now = datetime.now(timezone.utc)
    candidates, failed = collect_candidates(now)
    sources_ok = len(FEEDS) - len(failed)

    # Drop items already sent to the model in earlier weeks, dedupe by URL,
    # newest first, capped so the prompt (and the bill) stays small.
    unique = {c["link"]: c for c in candidates}.values()
    fresh = [c for c in unique if not is_seen(c["link"])]
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    fresh.sort(key=lambda c: c["published"] or oldest, reverse=True)
    fresh = fresh[:MAX_ITEMS]
    log("INFO", "run started", provider=LLM_PROVIDER, candidates=len(candidates),
        new=len(fresh), feeds_failed=failed)

    if len(fresh) < MIN_NEW_ITEMS:
        send(f"ArchDigest: quiet week ({week_label(now)})",
             f"Only {len(fresh)} new items this week, so no strong ideas to send.\n"
             f"See you next Saturday.\n\nArchDigest v2")
        mark_seen(fresh, now)
        return {"ideas": 0, "new_items": len(fresh)}

    prompt = build_prompt(fresh, recent_idea_titles(now))
    ideas = parse_ideas(call_llm(prompt), fresh)
    if len(ideas) < 2:
        # Fail the run so the CloudWatch alarm emails me, instead of a half email.
        raise RuntimeError(f"Only {len(ideas)} valid ideas returned by the model")

    send(f"ArchDigest: 2 post ideas for the week of {week_label(now)}",
         format_email(ideas, len(fresh), sources_ok, now))
    # Persist only after the email went out, so a failed run retries
    # the same items next week instead of losing them.
    save_ideas(ideas, now)
    mark_seen(fresh, now)
    log("INFO", "run finished", ideas=[i["title"] for i in ideas])
    return {"ideas": len(ideas), "new_items": len(fresh)}
