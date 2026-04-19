#!/usr/bin/env python3
"""
Market Research Pipeline
Searches Reddit and public forums for workflow pain points, scores them with Claude,
pushes results to Notion. Runs every 2 days via GitHub Actions.

Duplicate detection: queries Notion for existing Post Link URLs at startup.
No local state file needed — Notion is the source of truth.
"""

import json
import logging
import os
import time
from datetime import date
from pathlib import Path

from openai import OpenAI
from dotenv import load_dotenv
from firecrawl.v2.client import FirecrawlClient
from notion_client import Client as NotionClient
from notion_client.errors import APIResponseError

# ─── Bootstrap ────────────────────────────────────────────────────────────────

load_dotenv()

LOG_FILE = Path(__file__).parent / "pipeline.log"
NOTION_DB_ID = "a3106ff043674011990de3cbd4685b8f"

# ─── Logging ──────────────────────────────────────────────────────────────────

def setup_logging():
    handlers = [logging.StreamHandler()]
    # Only write a log file when running locally
    if not os.getenv("GITHUB_ACTIONS"):
        from logging.handlers import RotatingFileHandler
        handlers.append(RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )

log = logging.getLogger(__name__)

# ─── Search queries ───────────────────────────────────────────────────────────

QUERIES = [
    # Repetitive manual work
    'site:reddit.com "I manually" "every week" workflow -crypto -trading -investing',
    'site:reddit.com "copy paste" "takes hours" automation -crypto -trading',
    'site:reddit.com "spreadsheet" "tedious" "wish there was" -crypto -investing',
    'site:reddit.com "I have to" "every day" "annoying" task business -trading',
    # Tool frustration
    'site:reddit.com "no way to automate" OR "can\'t automate" workflow tool -crypto',
    'site:reddit.com "why doesn\'t" software "automatically" frustration business',
    'site:reddit.com "workaround" "annoying" "should be built in" productivity',
    # Small business / ops pain
    'site:reddit.com "small business" "time consuming" process workflow -trading -crypto',
    'site:reddit.com "freelancer" OR "solopreneur" "repetitive" task hours -trading',
    'site:reddit.com "pain point" workflow automation entrepreneur -crypto -investing',
    # Additional high-signal patterns
    'site:reddit.com "manually export" OR "manually copy" OR "manually update" business',
    'site:reddit.com "takes so long" "simple task" automation tool -crypto',
]

EXCLUDED_KEYWORDS = [
    "trading", "investing", "crypto", "bitcoin", "ethereum", "forex", "stocks",
    "nsfw", "porn", "adult content", "gambling", "casino", "betting",
    "illegal", "piracy", "drugs", "deepfake", "video generation",
]

# ─── Claude prompts ───────────────────────────────────────────────────────────

SYSTEM_PROMPT = (
    "You are a market research analyst evaluating online posts for workflow pain points "
    "that represent automation or SaaS product opportunities. You are strict and sceptical. "
    "You reject anything vague, emotional without a specific workflow, or out of scope."
)

USER_PROMPT_TEMPLATE = """Evaluate this post for automation and SaaS product opportunity.

Title: {title}
Snippet: {snippet}
URL: {url}

STEP 1 — FILTER. If the post is about any of the following, return ONLY:
{{"reject": true, "reason": "<topic>"}}
Topics to reject:
- trading, investing, stocks, crypto, NFTs, forex
- NSFW, adult content, gambling, betting
- video generation, deepfakes
- illegal activities
- vague emotional venting with no specific workflow described

STEP 2 — SCORE. If it passes the filter, return ONLY this JSON (no markdown, no prose):
{{
  "issue_summary": "<one or two sentences max — the specific workflow pain point>",
  "recommended_fix": "<one sentence — concrete automation or tool that would solve this>",
  "fix_difficulty": "Easy|Medium|Hard",
  "frequency_score": <1-5>,
  "severity_score": <1-5>,
  "monetisation_score": <1-5>,
  "automation_fit_score": <1-5>,
  "workflow_categories": ["<one or two from: Productivity, Communication, Finance, HR, Sales, Operations, Dev Tools, Other>"],
  "psychological_triggers": ["<one or more from: Time Frustration, Cognitive Load, Repetition Fatigue, Anxiety / Risk, Lack of Control, Inefficiency Anger, Avoidance Behaviour, Desire for Simplicity, Desire for Automation, Desire for Reliability>"],
  "emotional_intensity_score": <1-5>,
  "desire_signal_score": <1-5>,
  "notes": "<optional: anything notable about the post, or empty string>"
}}

Scoring rubric:
- frequency_score: 1=rare one-off, 5=universal recurring daily problem
- severity_score: 1=minor annoyance, 5=blocks significant time or revenue
- monetisation_score: 1=no clear willingness to pay, 5=clear B2B or prosumer market with budget
- automation_fit_score: 1=requires human judgment/creativity, 5=purely rule-based and scriptable
- emotional_intensity_score: 1=neutral mention, 2=mild annoyance, 3=clear frustration, 4=strong/repeated frustration, 5=highly emotional/urgent
- desire_signal_score: 1=no explicit desire, 2=implied dissatisfaction, 3=indirect desire, 4=clear desire ("I wish there was..."), 5=explicit demand ("someone needs to build this")

Only assign psychological_triggers when clearly expressed in user language. Do not infer.

Return ONLY valid JSON. No explanations outside the JSON."""

# ─── Notion dedup (source of truth for seen URLs) ─────────────────────────────

def fetch_seen_urls(nc: NotionClient) -> set:
    """Query Notion for all existing Post Link URLs to avoid duplicates."""
    seen = set()
    cursor = None
    while True:
        kwargs = {"database_id": NOTION_DB_ID, "page_size": 100}
        if cursor:
            kwargs["start_cursor"] = cursor
        try:
            response = nc.databases.query(**kwargs)
        except Exception as e:
            log.error(f"Failed to query Notion for seen URLs: {e}")
            break
        for page in response.get("results", []):
            url = page["properties"].get("Post Link", {}).get("url")
            if url:
                seen.add(url)
        if not response.get("has_more"):
            break
        cursor = response.get("next_cursor")
    log.info(f"Notion has {len(seen)} existing entries.")
    return seen

# ─── Scraping ─────────────────────────────────────────────────────────────────

def search_pain_points(fc: FirecrawlClient, seen_urls: set) -> list[dict]:
    results = []
    for query in QUERIES:
        log.info(f"Searching: {query[:70]}...")
        try:
            data = fc.search(query, limit=8, tbs="qdr:m6", sources=["web"])
            if not data or not data.web:
                continue
            for item in data.web:
                if not item.url or item.url in seen_urls:
                    continue
                if _is_excluded(f"{item.title or ''} {item.description or ''}"):
                    continue
                results.append({
                    "url": item.url,
                    "title": item.title or "",
                    "snippet": item.description or "",
                })
        except Exception as e:
            log.error(f"Search error for query '{query[:50]}': {e}")
    log.info(f"{len(results)} new items after dedup and exclusion filter.")
    return results


def _is_excluded(text: str) -> bool:
    t = text.lower()
    return any(kw in t for kw in EXCLUDED_KEYWORDS)


def _detect_platform(url: str) -> str:
    if "reddit.com" in url:
        return "Reddit"
    if "twitter.com" in url or "x.com" in url:
        return "X (Twitter)"
    return "Other"

# ─── Scoring ──────────────────────────────────────────────────────────────────

def score_with_claude(client: OpenAI, item: dict) -> dict | None:
    user_prompt = USER_PROMPT_TEMPLATE.format(
        title=item["title"][:300],
        snippet=item["snippet"][:800],
        url=item["url"],
    )
    try:
        response = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            max_tokens=500,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        )
        raw = response.choices[0].message.content
        parsed = json.loads(raw)
        if parsed.get("reject"):
            log.info(f"  Rejected ({parsed.get('reason', 'unknown')}): {item['url'][:60]}")
            return None
        return parsed
    except json.JSONDecodeError as e:
        log.warning(f"  Invalid JSON from Groq for {item['url']}: {e}")
        return None
    except Exception as e:
        log.error(f"  Scoring error for {item['url']}: {e}")
        return None

# ─── Priority calculation ─────────────────────────────────────────────────────

def compute_priority(scored: dict) -> str:
    ws = (
        scored["frequency_score"] * 0.20
        + scored["severity_score"] * 0.30
        + scored["monetisation_score"] * 0.30
        + scored["automation_fit_score"] * 0.20
    )
    if ws >= 4.2:
        return "High"
    elif ws >= 3.0:
        return "Medium"
    return "Low"

# ─── Notion writer ────────────────────────────────────────────────────────────

def push_to_notion(nc: NotionClient, scored: dict, url: str) -> bool:
    platform = _detect_platform(url)
    priority = compute_priority(scored)

    categories = [
        {"name": c}
        for c in scored.get("workflow_categories", ["Other"])
        if c in {"Productivity", "Communication", "Finance", "HR", "Sales", "Operations", "Dev Tools", "Other"}
    ] or [{"name": "Other"}]

    properties = {
        "Issue Summary": {"title": [{"text": {"content": scored["issue_summary"][:200]}}]},
        "Platform": {"select": {"name": platform}},
        "Post Link": {"url": url},
        "Recommended Fix": {"rich_text": [{"text": {"content": scored.get("recommended_fix", "")[:2000]}}]},
        "Fix Difficulty": {"select": {"name": scored.get("fix_difficulty", "Medium")}},
        "Frequency Score": {"number": scored["frequency_score"]},
        "Severity Score": {"number": scored["severity_score"]},
        "Monetisation Score": {"number": scored["monetisation_score"]},
        "Automation Fit Score": {"number": scored["automation_fit_score"]},
        "Priority Level": {"select": {"name": priority}},
        "Date Captured": {"date": {"start": date.today().isoformat()}},
        "Workflow Category": {"multi_select": categories},
        "Duplicate Check Status": {"select": {"name": "Unique"}},
        "Notes": {"rich_text": [{"text": {"content": scored.get("notes", "")[:2000]}}]},
        "Psychological Triggers": {"multi_select": [
            {"name": t} for t in scored.get("psychological_triggers", [])
            if t in {
                "Time Frustration", "Cognitive Load", "Repetition Fatigue",
                "Anxiety / Risk", "Lack of Control", "Inefficiency Anger",
                "Avoidance Behaviour", "Desire for Simplicity",
                "Desire for Automation", "Desire for Reliability",
            }
        ]},
        "Emotional Intensity Score": {"number": scored.get("emotional_intensity_score")},
        "Desire Signal Score": {"number": scored.get("desire_signal_score")},
    }

    try:
        nc.pages.create(parent={"database_id": NOTION_DB_ID}, properties=properties)
        return True
    except APIResponseError as e:
        log.error(f"  Notion API error ({e.status}): {e.code} — {url[:60]}")
        return False
    except Exception as e:
        log.error(f"  Notion push error for {url[:60]}: {e}")
        return False

# ─── Main ─────────────────────────────────────────────────────────────────────

def run():
    setup_logging()
    log.info("=== Market Research Pipeline starting ===")

    fc = FirecrawlClient(api_key=os.environ["FIRECRAWL_API_KEY"])
    claude = OpenAI(
        api_key=os.environ["GROQ_API_KEY"],
        base_url="https://api.groq.com/openai/v1",
    )
    notion = NotionClient(auth=os.environ["NOTION_API_TOKEN"])

    seen = fetch_seen_urls(notion)
    items = search_pain_points(fc, seen)

    pushed = 0
    rejected = 0
    errors = 0

    for item in items:
        log.info(f"Scoring: {item['url'][:80]}")
        scored = score_with_claude(claude, item)

        if scored is None:
            rejected += 1
            time.sleep(0.5)
            continue

        ok = push_to_notion(notion, scored, item["url"])
        if ok:
            pushed += 1
            log.info(f"  -> Pushed [{compute_priority(scored)}]: {scored['issue_summary'][:70]}")
        else:
            errors += 1

        time.sleep(1.5)  # Notion API rate limit: ~3 req/s

    log.info(f"=== Done. Pushed: {pushed} | Rejected: {rejected} | Errors: {errors} ===")


if __name__ == "__main__":
    run()
