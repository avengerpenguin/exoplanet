#!/usr/bin/env python3
import hashlib
import json
import os
import re
import sys
import tempfile
import tomllib
import requests
import time
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse
from datetime import datetime, timedelta
import feedparser
import httpx
import trafilatura
from mlx_lm import generate, load
from pelican.utils import slugify
from requests import Session
from tqdm import tqdm
from youtube_transcript_api import YouTubeTranscriptApi
import mlx_whisper
import yt_dlp
from youtube_transcript_api.proxies import WebshareProxyConfig

LOOKBACK_DAYS = 7
MODEL_REPO = "mlx-community/whisper-small.en-mlx-q4"
ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "exoplanet.toml"
TASTE_PATH = ROOT / "taste_profile.md"
SEEN_PATH = ROOT / "state" / "seen.json"
REJECTED_LOG = ROOT / "state" / "rejected.jsonl"
EXOPLANET_DIR = ROOT / "content"
REJECTED_PAGE = ROOT / "content" / "pages" / "rejected.md"

HEADERS = {"User-Agent": "Exoplanet/1.0 (+https://github.com/avengerpenguin/exoplanet)"}
NEBULA_EXCLUSIVE_RE = re.compile(r"\|\s*(nebula plus|bonus vid|nebula first)\s*$", re.I)


def entry_datetime(entry: dict) -> datetime | None:
    """Return entry publication/update time in UTC, or None if missing."""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    return datetime(*parsed[:6], tzinfo=timezone.utc)


def find_youtube_mirror_id(
    client: httpx.Client,
    yt_channel_id: str,
    nebula_title: str,
) -> str | None:
    yt_feed_url = f"https://youtube.com{yt_channel_id}"
    try:
        resp = client.get(yt_feed_url, timeout=12.0, follow_redirects=True)
        yt_feed = feedparser.parse(resp.text)
    except Exception:
        return None

    target = re.sub(r"[^a-z0-9]+", " ", nebula_title.lower()).strip()
    best_id, best_ratio = None, 0.0
    for yt_entry in yt_feed.entries:
        cand = re.sub(r"[^a-z0-9]+", " ", yt_entry.get("title", "").lower()).strip()
        ratio = SequenceMatcher(None, target, cand).ratio()
        if ratio > best_ratio:
            best_id, best_ratio = extract_youtube_id(yt_entry.get("link", "")), ratio
    return best_id if best_ratio >= 0.72 else None


def enrich_nebula_entry(
    entry: dict,
    feed_title: str,
    feed_description: str,
    feed_url: str,
    client: httpx.Client,
    nebula_map: dict[str, str],
    max_chars: int,
) -> tuple[str, str]:
    title = entry.get("title", "")
    cats = ", ".join(t.get("term", "") for t in entry.get("tags", []) if t.get("term"))
    slug_match = re.search(r"/channels/([^/.]+)\.rss", feed_url)
    channel_slug = slug_match.group(1) if slug_match else ""
    yt_channel_id = nebula_map.get(channel_slug)

    if yt_channel_id and not NEBULA_EXCLUSIVE_RE.search(title):
        yt_id = find_youtube_mirror_id(client, yt_channel_id, title)
        if yt_id:
            transcript = fetch_youtube_transcript(yt_id)
            if transcript:
                return (
                    "Nebula (YT Transcript)",
                    f"Channel: {feed_title}\nCategories: {cats}\nTitle: "
                    f"{title}\n\nTranscript:\n{transcript[:max_chars]}",
                )

    note = trafilatura.extract(entry.get("summary", "")) or ""
    return (
        "Nebula Exclusive",
        (
            f"Channel: {feed_title} — {feed_description}\n"
            f"Categories: {cats}\n"
            f"Title: {title}\n"
            f"Creator note: {note}\n"
            "(No public transcript available because this is hosted on Nebula; "
            "judge by creator bio, categories, and essay topic rather than caption "
            "length.)"
        ),
    )


def item_hash(entry_id: str) -> str:
    return hashlib.sha256(entry_id.encode("utf-8")).hexdigest()[:16]


def extract_youtube_id(url: str) -> str | None:
    parsed = urlparse(url)
    if "youtube.com" in parsed.netloc:
        if parsed.path == "/watch":
            return parse_qs(parsed.query).get("v", [None])[0]
        if parsed.path.startswith("/shorts/"):
            return parsed.path.split("/")[2]
    if "youtu.be" in parsed.netloc:
        return parsed.path.lstrip("/")
    return None


def fetch_youtube_transcript(video_id: str) -> str | None:
    api = YouTubeTranscriptApi(
        proxy_config=WebshareProxyConfig(
            proxy_username=os.environ["WEBSHARE_USERNAME"],
            proxy_password=os.environ["WEBSHARE_PASSWORD"],
            filter_ip_locations=["us"],
        ),
    )
    transcript = api.fetch(video_id)
    print(f"Successfully fetched transcript for {video_id}", file=sys.stderr)
    return " ".join(snippet.text for snippet in transcript)


def fetch_youtube_transcript(video_id: str) -> str | None:
    response = requests.get(
        "https://api.supadata.ai/v1/transcript",
        params={
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "text": "true",
            "mode": "native",
        },
        headers={"x-api-key": os.environ["SUPADATA_API_KEY"]},
        timeout=30,
    )
    time.sleep(1.1)

    if response.status_code == 206:
        print(f"No native transcript available for {video_id}", file=sys.stderr)
        return None

    print(response.text)
    response.raise_for_status()
    content = response.json().get("content")
    if not content:
        return None

    print(f"Successfully fetched transcript for {video_id}", file=sys.stderr)
    return content


def fetch_youtube_transcript(video_id: str) -> str | None:
    """Fetch YouTube transcript with retry logic for rate limits."""
    max_retries = 3
    base_delay = 2
    
    for attempt in range(max_retries):
        response = requests.get(
            "https://api.supadata.ai/v1/transcript",
            params={
                "url": f"https://youtube.com/watch?v={video_id}",
                "text": "true",
                "mode": "native",
            },
            headers={"x-api-key": os.environ["SUPADATA_API_KEY"]},
            timeout=30,
        )
        time.sleep(1.1)

        if response.status_code == 206:
            print(f"No native transcript available for {video_id}", file=sys.stderr)
            return None

        if not response.ok:
            print(response.text)
            try:
                err = response.json()
            except requests.exceptions.JSONDecodeError:
                err = {}

            if (
                err.get("error") == "invalid-request"
                and "live" in err.get("details", "").lower()
            ):
                print(f"Skipping live stream {video_id}", file=sys.stderr)
                return None

            # Handle rate limiting with exponential backoff
            if response.status_code == 429:
                if attempt < max_retries - 1:
                    delay = base_delay * (2 ** attempt)
                    print(f"Rate limited (429) for {video_id}, retrying in {delay}s (attempt {attempt + 1}/{max_retries})", file=sys.stderr)
                    time.sleep(delay)
                    continue
                else:
                    print(f"Rate limit exceeded after {max_retries} attempts for {video_id}, skipping", file=sys.stderr)
                    return None

            response.raise_for_status()

        response.raise_for_status()
        content = response.json().get("content")
        if not content:
            return None

        print(f"Successfully fetched transcript for {video_id}", file=sys.stderr)
        return content
    
    return None


def enrich_entry(
    entry: dict,
    client: httpx.Client,
    max_chars: int,
    feed_meta: dict,
    feed_url: str,
    nebula_map: dict[str, str],
) -> tuple[str, str]:
    """Returns (source_type, clean_text_payload)."""
    link = entry.get("link", "")
    title = entry.get("title", "")
    summary = entry.get("summary", "")

    categories = extract_categories(entry, feed_meta)
    cat_line = f"Feed Categories: {', '.join(categories)}\n" if categories else ""

    # 1. YouTube enrichment
    yt_id = extract_youtube_id(link)
    if yt_id:
        transcript = fetch_youtube_transcript(yt_id)
        if transcript:
            return (
                "YouTube",
                f"Title: {title}\n{cat_line}\nTranscript:\n{transcript[:max_chars]}",
            )
        # raise Exception(f"No transcript for {yt_id}")
        return (
            "YouTube (No Transcript)",
            f"Title: {title}\n{cat_line}\nDescription:\n{summary[:max_chars]}",
        )

    # 2. Nebula enrichment
    if "nebula.tv" in link:
        feed_title = feed_meta.get("title", urlparse(feed_url).netloc)
        feed_description = feed_meta.get("description", "")
        return enrich_nebula_entry(
            entry=entry,
            feed_title=feed_title,
            feed_description=feed_description,
            feed_url=feed_url,
            client=client,
            nebula_map=nebula_map,
            max_chars=max_chars,
        )

    # 3. Reddit enrichment
    if "reddit.com" in link:
        clean_summary = trafilatura.extract(summary) or summary
        return (
            "Reddit",
            f"Title: {title}\n{cat_line}\nPost:\n{clean_summary[:max_chars]}",
        )

    # 4. Standard Blog / Article enrichment
    clean_text = trafilatura.extract(summary) or ""
    if len(clean_text) < 600 and link:
        try:
            resp = client.get(link, timeout=12.0, follow_redirects=True)
            if resp.status_code == 200:
                fetched = trafilatura.extract(resp.text)
                if fetched and len(fetched) > len(clean_text):
                    clean_text = fetched
        except Exception as e:
            print(f"  [!] Fetch failed for {link}: {e}")

    payload = clean_text or summary
    return "Article/Blog", (
        f"Title: {title}\n{cat_line}\nContent:\n" f"{payload[:max_chars]}"
    )


def parse_json_response(raw: str) -> dict | None:
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


def evaluate_with_llm(
    model,
    tokenizer,
    taste_profile: str,
    source_type: str,
    payload: str,
) -> dict:
    system_prompt = (
        "You are a strict, discerning personal editorial curator. "
        "Evaluate the item against the user's Taste Profile. "
        "Ignore YouTube sponsor reads, fluff, and clickbait—judge only the concrete "
        "substance. "
        "If 'Feed Categories' are provided, reuse them in the JSON 'tags' array when "
        "relevant "
        "and add at most 1-2 short topic tags. "
        "Respond ONLY with a valid JSON object matching this exact schema:\n"
        '{"score": <int 1-10>, "tags": ["<tag1>", "<tag2>"], '
        '"format": "<full_watch_or_read | summary_only>", '
        '"tldr": "<2-3 sentence summary of concrete takeaways>", '
        '"reason": "<1 sentence explaining why it fits or fails the taste profile>"}'
    )
    user_prompt = (
        f"### TASTE PROFILE\n{taste_profile}\n\n" f"### ITEM ({source_type})\n{payload}"
    )
    print(
        user_prompt if len(user_prompt) <= 200 else user_prompt[:200],
        file=sys.stderr,
    )

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    prompt = tokenizer.apply_chat_template(
        messages,
        tokenize=False,
        add_generation_prompt=True,
    )
    raw_out = generate(model, tokenizer, prompt=prompt, max_tokens=300, verbose=False)

    parsed = parse_json_response(raw_out)
    if not parsed:
        return {
            "score": 0,
            "category": "Uncategorized",
            "format": "summary_only",
            "tldr": "",
            "reason": "Model returned unparseable JSON.",
        }
    return parsed


def build_tags_line(
    source_type: str,
    feed_categories: list[str],
    model_tags: list[str],
) -> str:
    seen: dict[str, str] = {}
    for raw in [source_type.lower(), *feed_categories, *model_tags]:
        for part in str(raw).split(","):
            tag = part.strip()
            key = tag.lower()
            if tag and key not in seen:
                seen[key] = key
    return ", ".join(seen.values())


def write_pelican_article(
    entry: dict,
    feed_title: str,
    source_type: str,
    feed_categories: list[str],
    verdict: dict,
    item_dt: datetime,
):
    EXOPLANET_DIR.mkdir(parents=True, exist_ok=True)
    date_prefix = item_dt.strftime("%Y-%m-%d")
    title = entry.get("title", "Untitled").replace('"', "'")
    slug = f"{date_prefix}-{slugify(title)}"
    out_path = EXOPLANET_DIR / f"{slug}.md"

    raw_model_tags = verdict.get("tags", [])
    if isinstance(raw_model_tags, str):
        raw_model_tags = [raw_model_tags]
    tags_line = build_tags_line(source_type, feed_categories, raw_model_tags)

    link = entry.get("link", "")
    badge = (
        "Watch / Read Full"
        if verdict.get(
            "format",
        )
        == "full_watch_or_read"
        else "TL;DR Only"
    )
    md = (
        f"Title: {title}\n"
        f"Date: {item_dt.strftime('%Y-%m-%d %H:%M %z')}\n"
        f"Category: {feed_title}\n"
        f"Tags: {tags_line}\n"
        f"Original_URL: {link}\n"
        f"Source_Feed: {feed_title}\n"
        f"Score: {verdict.get('score')}/10\n\n"
        f"**Source:** [{feed_title}]({link}) ({source_type} · **{badge}** · Score: "
        f"{verdict.get('score')}/10)\n\n"
        f"> **Why it made the cut:** {verdict.get('reason', '')}\n\n"
        f"### Key Takeaways\n\n"
        f"{verdict.get('tldr', '')}\n"
    )
    out_path.write_text(md, encoding="utf-8")


def render_rejected_page(limit: int):
    REJECTED_PAGE.parent.mkdir(parents=True, exist_ok=True)
    if not REJECTED_LOG.exists():
        return

    lines = REJECTED_LOG.read_text(encoding="utf-8").strip().splitlines()
    recent = [json.loads(line) for line in lines[-limit:]]
    recent.reverse()

    rows = []
    for item in recent:
        safe_title = item["title"].replace("|", "-").replace("[", "(").replace("]", ")")
        safe_reason = item["reason"].replace("|", "-")

        rows.append(
            f"| {item['date']} | {item['source']} | [{safe_title}]({item['link']}) "
            f"| **{item['score']}/10** | {safe_reason} |",
        )

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    page_md = (
        f"Title: Curation Audit Log (Rejected Items)\n"
        f"Slug: rejected\n"
        f"Date: {now_str}\n\n"
        f"*Last updated: {now_str} — Showing last {len(recent)} skipped items.*\n\n"
        f"| Date | Source | Title | Score | Qwen's Reason | Feedback |\n"
        f"| :--- | :--- | :--- | :---: | :--- | :---: |\n" + "\n".join(rows) + "\n"
    )
    REJECTED_PAGE.write_text(page_md, encoding="utf-8")


def extract_categories(entry: dict, feed_meta: dict | None = None) -> list[str]:
    raw = list(entry.get("tags") or [])
    if not raw and feed_meta:
        raw = list(feed_meta.get("tags") or [])

    seen: set[str] = set()
    categories: list[str] = []
    for tag in raw:
        term = (tag.get("term") or tag.get("label") or "").strip()
        key = term.lower()
        if term and key not in seen:
            seen.add(key)
            categories.append(term)
    return categories


def main():
    config = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    taste_profile = TASTE_PATH.read_text(encoding="utf-8")

    SEEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    seen: dict = (
        json.loads(SEEN_PATH.read_text(encoding="utf-8")) if SEEN_PATH.exists() else {}
    )

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=LOOKBACK_DAYS)
    nebula_map = config.get("nebula_to_youtube", {})

    new_items = []
    with httpx.Client(headers=HEADERS) as client:
        for feed_url in config["feeds"]:
            print(f"Fetching: {feed_url}")
            try:
                resp = client.get(feed_url, timeout=15.0, follow_redirects=True)
                parsed_feed = feedparser.parse(resp.text)
            except Exception as e:
                print(f"  [!] Feed error: {e}")
                continue

            feed_title = parsed_feed.feed.get("title", urlparse(feed_url).netloc)
            for entry in parsed_feed.entries:
                published_at = entry_datetime(entry)
                if published_at is not None and published_at < cutoff:
                    continue

                uid = entry.get("id") or entry.get("link")
                if not uid:
                    continue
                h = item_hash(uid)
                if h in seen:
                    continue

                item_dt = published_at or now
                source_type, payload = enrich_entry(
                    entry,
                    client,
                    config["max_chars_per_item"],
                    feed_meta=parsed_feed.feed,
                    feed_url=feed_url,
                    nebula_map=nebula_map,
                )
                new_items.append((h, feed_title, source_type, entry, payload, item_dt))

    if not new_items:
        print("No new items found. Skipping model load.")
        return

    print(f"Loading MLX model ({config['model_id']}) for {len(new_items)} items...")
    model, tokenizer = load(config["model_id"])
    now = datetime.now(timezone.utc)

    for h, feed_title, source_type, entry, payload, item_dt in new_items:
        title = entry.get("title", "Untitled")
        print(f"Scoring [{source_type}] {title[:60]}...")
        verdict = evaluate_with_llm(
            model,
            tokenizer,
            taste_profile,
            source_type,
            payload,
        )
        score = int(verdict.get("score", 0))

        seen[h] = {"title": title, "score": score, "published": item_dt.isoformat()}

        if score >= config["min_score"]:
            print(f"  -> ACCEPTED ({score}/10)")
            write_pelican_article(
                entry,
                feed_title,
                source_type,
                extract_categories(entry, parsed_feed),
                verdict,
                item_dt,
            )
        else:
            print(f"  -> REJECTED ({score}/10): {verdict.get('reason')}")
            with REJECTED_LOG.open("a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "date": item_dt.strftime("%Y-%m-%d"),
                            "source": f"{source_type} ({feed_title})",
                            "title": title,
                            "link": entry.get("link", ""),
                            "score": score,
                            "reason": verdict.get("reason", ""),
                        }
                    )
                    + "\n",
                )

            SEEN_PATH.write_text(json.dumps(seen, indent=2), encoding="utf-8")
            render_rejected_page(config["rejected_page_limit"])
            print("Done.")


if __name__ == "__main__":
    main()
