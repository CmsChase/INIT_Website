from dataclasses import dataclass
from pathlib import Path
import math
import tomllib
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    url: str
    allowed_hosts: tuple[str, ...]
    weight: float = 1.0
    category: str = ""
    excerpt_adapter: str = ""
    tier: str = "ecosystem"
    company: str = ""
    ai_focused: bool = True
    format: str = "rss"
    verify_reporting_body: bool = False


@dataclass(frozen=True)
class Settings:
    sources: tuple[Source, ...]
    timezone: str = "Asia/Shanghai"
    lookback_hours: int = 48
    min_stories: int = 3
    max_stories: int = 5
    max_per_source: int = 2
    max_research_stories: int = 2
    candidate_limit: int = 20
    min_score: float = 3.0
    history_path: Path = Path(".state/history.json")
    output_dir: Path = Path("output")
    model: str = "deepseek-flash"
    max_tokens: int = 2200
    ai_timeout: int = 60
    http_timeout: int = 20
    retries: int = 2
    max_feed_bytes: int = 5_000_000
    max_enrichments_per_source: int = 4
    verify_selected: bool = False
    verification_max_requests: int = 12
    verification_timeout: int = 8
    editorial_review_slots: int = 0
    publish_quiet_day_status: bool = False


def load_settings(path: Path) -> Settings:
    from .models import trusted_url

    with path.open("rb") as stream:
        data = tomllib.load(stream)
    briefing, ai, http, verification = (data.get(k, {}) for k in ("briefing", "deepseek", "http", "verification"))
    sources = tuple(Source(**{**{k: v for k, v in s.items() if k != "enabled"},
                              "allowed_hosts": tuple(s["allowed_hosts"])})
                    for s in data.get("sources", []) if s.get("enabled", True))
    # enabled is a config-only switch, not part of Source.
    root = path.resolve().parent
    settings = Settings(
        sources=sources,
        **{k: v for k, v in briefing.items() if k not in {"history_path", "output_dir"}},
        history_path=root / briefing.get("history_path", ".state/history.json"),
        output_dir=root / briefing.get("output_dir", "output"),
        model=ai.get("model", "deepseek-flash"), max_tokens=ai.get("max_tokens", 2200),
        ai_timeout=ai.get("timeout_seconds", 60),
        http_timeout=http.get("timeout_seconds", 20), retries=http.get("retries", 2),
        max_feed_bytes=http.get("max_feed_bytes", 5_000_000),
        max_enrichments_per_source=http.get("max_enrichments_per_source", 4),
        verify_selected=verification.get("enabled", False),
        verification_max_requests=verification.get("max_requests", 12),
        verification_timeout=verification.get("timeout_seconds", 8),
    )
    ZoneInfo(settings.timezone)
    if (not isinstance(settings.verify_selected, bool) or not 1 <= settings.verification_max_requests <= 15
            or not 1 <= settings.verification_timeout <= 15):
        raise ValueError("Invalid selected-story verification settings")
    if not 1 <= settings.min_stories <= settings.max_stories <= 5:
        raise ValueError("Story count must satisfy 1 <= minimum <= maximum <= 5")
    if (type(settings.editorial_review_slots) is not int or not 0 <= settings.editorial_review_slots <= 4
            or not isinstance(settings.publish_quiet_day_status, bool)):
        raise ValueError("Invalid editorial review or quiet-day settings")
    if not (settings.max_stories <= settings.candidate_limit <= 40):
        raise ValueError("candidate_limit must be between max_stories and 40")
    if not (1 <= settings.lookback_hours <= 168 and 1 <= settings.max_per_source <= 5
            and 0 <= settings.max_research_stories <= 5):
        raise ValueError("Invalid news window or source cap")
    if not (0 <= settings.retries <= 3 and 1 <= settings.http_timeout <= 60
            and 1 <= settings.ai_timeout <= 120 and 500 <= settings.max_tokens <= 4000
            and 1000 <= settings.max_feed_bytes <= 10_000_000
            and 0 <= settings.max_enrichments_per_source <= 8
            and math.isfinite(settings.min_score) and settings.min_score >= 0):
        raise ValueError("Invalid request or ranking limits")
    if not sources or len({s.id for s in sources}) != len(sources):
        raise ValueError("Configure unique enabled sources")
    for source in sources:
        if not trusted_url(source.url, (source.url.split('/')[2],)):
            raise ValueError("Sources must use public HTTPS URLs")
        if not source.allowed_hosts or not math.isfinite(source.weight) or not 0 <= source.weight <= 5:
            raise ValueError("Invalid source trust or weight")
        if source.category not in {"", "models", "agents", "tools", "open_source", "robotics", "research", "industry", "strategy"}:
            raise ValueError("Unknown source category")
        if source.excerpt_adapter not in {"", "huggingface_markdown", "google_description"}:
            raise ValueError("Unknown excerpt adapter")
        if source.tier not in {"official", "reporting", "ecosystem", "research", "releases"}:
            raise ValueError("Unknown editorial source tier")
        if source.format not in {"rss", "anthropic_news"}:
            raise ValueError("Unknown source format")
        if not isinstance(source.company, str) or not isinstance(source.ai_focused, bool):
            raise ValueError("Invalid company or AI-focus metadata")
        if not isinstance(source.verify_reporting_body, bool) or (source.verify_reporting_body and source.tier != "reporting"):
            raise ValueError("Reporting-body verification is only available for explicitly trusted reporting sources")
    return settings
