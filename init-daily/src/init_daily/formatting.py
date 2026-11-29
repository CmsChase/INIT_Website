from datetime import datetime
import re

from .models import Story, is_research


def safe_text(value: str, limit: int) -> str:
    # Source text must not inject links, mentions, or Discord markdown.
    value = re.sub(r"https?://\S+|www\.\S+", "[link omitted]", value)
    value = value.replace("@", "＠").replace("<", "‹").replace(">", "›")
    value = re.sub(r"([\\`*_~|\[\]])", r"\\\1", value)
    value = " ".join(value.split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def discord_payload(stories: list[Story], date: str, now: datetime, mode: str) -> dict:
    embeds = []
    for index, story in enumerate(stories, 1):
        article = story.article
        research = " · preliminary research" if is_research(article) else ""
        headline = f"Report: {article.title}" if story.evidence_kind == "reporting" else article.title
        embeds.append({
            "title": f"{index:02d} / {safe_text(headline, 230)}",
            "url": story.verified_url or article.url,
            "description": safe_text(story.summary, 400),
            "color": 0xB8F36B,
            "fields": [{"name": "Why it matters · editorial",
                        "value": safe_text(story.why, 260), "inline": False}],
            "footer": {"text": f"{safe_text(story.verified_source or article.source_name, 80)}{research} · {article.published_at:%Y-%m-%d}"},
        })
    label = "Source excerpts · rule-based selection" if mode == "fallback" else "Source excerpts · AI selection"
    payload = {
        "username": "INIT Daily",
        "content": f"**INIT:// DAILY**  /  {date}\n{len(stories)} {'signal' if len(stories) == 1 else 'signals'} for people who build.\n-# {label}",
        "embeds": embeds, "allowed_mentions": {"parse": []}, "flags": 4096,
    }
    # Count all embed text, including field/footer strings, against Discord's 6000 total.
    total = sum(len(e["title"]) + len(e["description"]) + len(e["footer"]["text"])
                + sum(len(f["name"]) + len(f["value"]) for f in e["fields"]) for e in embeds)
    if not 1 <= len(embeds) <= 5 or total > 6000 or len(payload["content"]) > 2000:
        raise ValueError("Briefing violates Discord message limits")
    return payload


def quiet_day_payload(date: str, lookback_hours: int, source_health: dict) -> dict:
    """A scoped daily check-in, never a claim that the world has no AI news."""
    ok, total = source_health["successful"], source_health["total"]
    coverage = f"{ok}/{total} configured sources checked · {lookback_hours}-hour selection window."
    if source_health["failed"]:
        coverage += " Some sources were unavailable; coverage is incomplete."
    return {
        "username": "INIT Daily",
        "content": f"**INIT:// DAILY**  /  {date}\n-# Daily check-in",
        "embeds": [{"title": "No new qualifying updates", "color": 0xB8F36B,
                    "description": "No new stories met the briefing's selection checks in the sources checked. Previously covered stories are not repeated.",
                    "fields": [{"name": "Coverage", "value": coverage, "inline": False}],
                    "footer": {"text": "INIT:// · Quiet-day check-in"}}],
        "allowed_mentions": {"parse": []}, "flags": 4096,
    }


def markdown_preview(payload: dict) -> str:
    lines = [payload["content"], ""]
    for embed in payload["embeds"]:
        footer = f"[{embed['footer']['text']}]({embed['url']})" if embed.get("url") else embed["footer"]["text"]
        lines.extend([f"### {embed['title']}", embed["description"], "",
                      f"**{embed['fields'][0]['name']}**  {embed['fields'][0]['value']}", footer, ""])
    return "\n".join(lines)
