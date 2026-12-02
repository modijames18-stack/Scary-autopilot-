"""
Future-risk documentary autopilot.
Every run: research current future-risk topics -> write an evidence-aware scenario -> AI voice -> build video
-> publish to YouTube, Facebook, Instagram and TikTok inbox -> Telegram alerts (+ daily performance report).

Runs on GitHub Actions every 3 hours. Each scheduled run creates one vertical short for all enabled platforms.
"""
import asyncio
import datetime as dt
import json
import hashlib
import html
import os
import random
import re
import subprocess
import time
import traceback
from pathlib import Path
from urllib.parse import urlparse

import requests
import anthropic

from evidence_library import TOPICS, evidence_catalogue_text, sources_for_topic

ROOT = Path(__file__).parent
HISTORY_FILE = ROOT / "history.json"
WORK = ROOT / "work"
WORK.mkdir(exist_ok=True)


def env(name, default=""):
    v = os.environ.get(name, "").strip()
    return v or default


def github_run_context():
    """Attach non-secret GitHub Actions identifiers to the persisted run record."""
    return {
        "github_run_id": env("GITHUB_RUN_ID") or None,
        "github_run_attempt": env("GITHUB_RUN_ATTEMPT") or None,
        "github_event": env("GITHUB_EVENT_NAME") or "local",
    }


def delivery_completion_status(platforms):
    """Only mark the run fully delivered when all four configured handoffs are verified."""
    expected = {
        "youtube": "verified_upload",
        "facebook": "verified_publish",
        "instagram": "verified_publish",
        # TikTok's permitted video.upload integration is an inbox handoff, not a public post.
        "tiktok": "inbox_uploaded",
    }
    if all(platforms.get(name, {}).get("status") == status
           for name, status in expected.items()):
        return "completed"
    return "completed_with_delivery_issues"


def has_confirmed_delivery(platforms):
    """Return true only for a platform handoff independently confirmed by its read-back."""
    expected = {
        "youtube": "verified_upload",
        "facebook": "verified_publish",
        "instagram": "verified_publish",
        # This is a TikTok inbox draft, not a public post.
        "tiktok": "inbox_uploaded",
    }
    return any(
        platforms.get(name, {}).get("status") == status
        for name, status in expected.items()
    )


def publishing_enabled(variable):
    """Publishing is opt-in; missing or non-true switches always disable uploads."""
    return env(variable).lower() == "true"


MODEL = env("CLAUDE_MODEL", "claude-sonnet-5-5")
LONG_HOURS = [int(h) for h in env("LONG_HOURS", "6,18").split(",") if h.strip()]
YT_PRIVACY = env("YOUTUBE_PRIVACY", "private")  # switch to "public" once Google approves your app
YT_DAILY_CAP = int(env("YOUTUBE_DAILY_UPLOADS", "8"))  # one upload per 3-hour run
REPORT_HOUR = int(env("REPORT_HOUR_UTC", "21"))
SCHEDULE_MINUTE = int(env("SCHEDULE_MINUTE", "17"))
VOICE = env("TTS_VOICE", "en-US-ChristopherNeural")
NOW = dt.datetime.utcnow()
TODAY = NOW.strftime("%Y-%m-%d")


# ---------------------------------------------------------------- helpers
def notify(text):
    print(text)
    token, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text[:4000]},
            timeout=30,
        )
    except Exception as e:
        print("Telegram failed:", e)


def load_history():
    if HISTORY_FILE.exists():
        history = json.loads(HISTORY_FILE.read_text())
    else:
        history = {}
    history.setdefault("posts", [])
    history.setdefault("patterns", {})
    history.setdefault("runs", [])
    return history


def save_history(h):
    h.setdefault("posts", [])
    h.setdefault("patterns", {})
    h.setdefault("runs", [])
    h["posts"] = h["posts"][-500:]
    h["runs"] = h["runs"][-500:]
    HISTORY_FILE.write_text(json.dumps(h, indent=2))


def run(cmd):
    r = subprocess.run(cmd, cwd=WORK, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd[:4])}...\n{r.stderr[-1500:]}")
    return r.stdout


def media_duration(path):
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=nw=1:nk=1", str(path)])
    return float(out.strip())


def ai_provider():
    forced = env("AI_PROVIDER").lower()
    if forced in ("gemini", "anthropic"):
        return forced
    return "anthropic" if env("ANTHROPIC_API_KEY") else "gemini"


def safe_ai_error_summary(exc):
    """Return actionable provider diagnostics without copying raw API responses or secrets."""
    message = str(exc).lower()
    provider = ai_provider()
    if provider == "gemini":
        if "quota" in message and ("exceed" in message or "limit" in message or "429" in message):
            return (
                "Gemini API quota or billing limit reached. Check Google AI Studio usage and "
                "billing, or configure ANTHROPIC_API_KEY and set AI_PROVIDER=anthropic."
            )
        if "429" in message or "resource_exhausted" in message or "rate limit" in message:
            return (
                "Gemini API rate limit reached after bounded retries. Check model limits or "
                "configure ANTHROPIC_API_KEY with AI_PROVIDER=anthropic."
            )
        if "timeout" in message or "timed out" in message:
            return (
                "Gemini API timed out after bounded retries. Check provider availability or "
                "configure ANTHROPIC_API_KEY with AI_PROVIDER=anthropic."
            )
        if any(token in message for token in ("401", "403", "unauthorized", "permission denied")):
            return "Gemini API authentication or permission failed. Verify GEMINI_API_KEY and Google AI Studio project access."
        return "Gemini API request failed after bounded retries; inspect redacted workflow diagnostics."

    if "quota" in message or "billing" in message or "credit" in message:
        return "Anthropic API quota or billing limit reached. Check the Anthropic account's usage and billing."
    if "timeout" in message or "timed out" in message:
        return "Anthropic API timed out. Check provider availability and retry the next scheduled slot."
    if any(token in message for token in ("401", "403", "unauthorized", "permission denied")):
        return "Anthropic API authentication or permission failed. Verify ANTHROPIC_API_KEY and model access."
    return "Anthropic API request failed; inspect redacted workflow diagnostics."


def gemini_model_sequence():
    """Return the configured primary Gemini model followed by safe, low-cost fallbacks."""
    primary = env("GEMINI_MODEL", "gemini-3.8-flash")
    fallback = env("GEMINI_FALLBACK_MODELS", "gemini-3.6-flash,gemini-3.5-flash-lite")
    models = []
    for candidate in [primary, *fallback.split(",")]:
        name = candidate.strip()
        if name.startswith("models/"):
            name = name[len("models/"):]
        if name and name not in models:
            models.append(name)
    return models


def ask_ai(system, prompt, max_tokens=4000, json_mode=False, response_schema=None):
    """Use the configured writer; bound Gemini retries and fail over without weakening checks."""
    if ai_provider() == "anthropic":
        client = anthropic.Anthropic(api_key=env("ANTHROPIC_API_KEY"))
        msg = client.messages.create(
            model=MODEL, max_tokens=max_tokens, system=system,
            messages=[{"role": "user", "content": prompt}],
        )
        return "".join(b.text for b in msg.content if b.type == "text")

    models = gemini_model_sequence()
    # One request per model by default limits free-tier consumption; model failover still runs.
    attempts_per_model = max(1, min(3, int(env("GEMINI_ATTEMPTS_PER_MODEL", "1"))))
    timeout_seconds = max(15, min(180, int(env("GEMINI_TIMEOUT_SECONDS", "75"))))
    # Short scripts and scene plans do not need the old 6,000-token minimum.
    # Smaller output ceilings reduce latency and free-tier quota use.
    gen = {"maxOutputTokens": max(int(max_tokens), 512), "temperature": 1.0}
    if json_mode:
        gen["responseMimeType"] = "application/json"
        if response_schema is not None:
            gen["responseSchema"] = response_schema
    headers = {"x-goog-api-key": env("GEMINI_API_KEY"), "Content-Type": "application/json"}
    failures = []

    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": dict(gen, thinkingConfig={"thinkingLevel": "low"}),
        }
        thinking_enabled = True
        for attempt in range(attempts_per_model):
            try:
                response = requests.post(
                    url, headers=headers, json=body, timeout=timeout_seconds
                )
            except requests.exceptions.RequestException as exc:
                reason = f"network error: {type(exc).__name__}: {str(exc)[:160]}"
                failures.append(f"{model}: {reason}")
                print(f"Gemini {model} attempt {attempt + 1}/{attempts_per_model} failed: {reason}")
                if attempt + 1 < attempts_per_model:
                    time.sleep(min(5 * (attempt + 1), 10))
                continue

            if response.status_code == 400 and thinking_enabled and "thinking" in response.text.lower():
                body["generationConfig"] = dict(gen)
                if response_schema is not None and json_mode:
                    body["generationConfig"]["responseSchema"] = response_schema
                thinking_enabled = False
                print(f"Gemini {model} does not accept thinkingConfig; retrying without it.")
                continue

            if response.status_code == 400 and "responseSchema" in body["generationConfig"]:
                error_text = str(response.text).lower()
                if "schema" in error_text or "json mode" in error_text:
                    body["generationConfig"].pop("responseSchema", None)
                    print(
                        f"Gemini {model} rejected responseSchema; retrying JSON mode "
                        "without the optional schema constraint."
                    )
                    try:
                        response = requests.post(
                            url, headers=headers, json=body, timeout=timeout_seconds
                        )
                    except requests.exceptions.RequestException as exc:
                        reason = f"schema fallback network error: {type(exc).__name__}"
                        failures.append(f"{model}: {reason}")
                        print(f"Gemini {model} {reason}")
                        break
                    if response.status_code == 400:
                        failures.append(f"{model}: JSON mode rejected after schema fallback")
                        print(f"Gemini {model} rejected JSON mode after schema fallback.")
                        break

            if response.status_code in (408, 429, 500, 502, 503, 504):
                response_text = str(getattr(response, "text", "")).lower()
                hard_quota = response.status_code == 429 and any(
                    marker in response_text
                    for marker in (
                        "you exceeded your current quota",
                        "quota exceeded for metric",
                        "quotaexceeded",
                    )
                )
                if hard_quota:
                    failures.append(f"{model}: quota exhausted (HTTP 429)")
                    print(
                        f"Gemini {model} quota is exhausted; skipping redundant retries "
                        "and trying the next configured model."
                    )
                    break

                reason = f"HTTP {response.status_code}: {response.text[:160]}"
                failures.append(f"{model}: {reason}")
                print(f"Gemini {model} attempt {attempt + 1}/{attempts_per_model} failed: {reason}")
                if attempt + 1 < attempts_per_model:
                    time.sleep(min(5 * (attempt + 1), 10))
                continue

            if response.status_code == 404:
                reason = f"model unavailable (HTTP 404): {response.text[:120]}"
                failures.append(f"{model}: {reason}")
                print(f"Gemini {model} is unavailable; trying the next configured model.")
                break

            if not response.ok:
                raise RuntimeError(
                    f"Gemini error {response.status_code}: {response.text[:300]}"
                )

            try:
                candidates = response.json().get("candidates", [])
                parts = candidates[0].get("content", {}).get("parts", [])
            except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
                failures.append(f"{model}: malformed response ({type(exc).__name__})")
                break

            generated = "".join(
                part.get("text", "") for part in parts if not part.get("thought")
            )
            if generated.strip():
                if json_mode:
                    start, end = generated.find("{"), generated.rfind("}")
                    try:
                        parsed = json.loads(generated[start:end + 1]) if start >= 0 and end > start else None
                    except (json.JSONDecodeError, TypeError):
                        parsed = None
                    if not isinstance(parsed, dict):
                        failures.append(f"{model}: non-JSON response")
                        print(
                            f"Gemini {model} returned a non-JSON response; "
                            "trying the next configured model."
                        )
                        break
                return generated
            failures.append(f"{model}: empty response")
            break

        print(f"Gemini model {model} exhausted; moving to the next fallback if available.")

    summary = "; ".join(failures[-4:]) or "no Gemini model is configured"
    raise RuntimeError(f"Gemini models unavailable after bounded retries: {summary}")


def yt_credentials():
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    creds = Credentials(
        None,
        refresh_token=env("YT_REFRESH_TOKEN"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=env("YT_CLIENT_ID"),
        client_secret=env("YT_CLIENT_SECRET"),
    )
    creds.refresh(Request())
    return creds


# ---------------------------------------------------------------- 1. research
def research(fmt, hist):
    """Research current public-interest future risks, cached once per day and format."""
    if not env("YT_REFRESH_TOKEN") or not publishing_enabled("ENABLE_YOUTUBE_UPLOAD"):
        return ("Audience-interest research skipped because YouTube publishing is disabled or OAuth "
                "is not configured; use the curated evidence catalogue and do not treat popularity as proof.")
    cached = hist["patterns"].get(fmt)
    if cached and cached.get("date") == TODAY:
        return cached["notes"]

    from googleapiclient.discovery import build
    yt = build("youtube", "v3", credentials=yt_credentials(), cache_discovery=False)
    since = (NOW - dt.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    res = yt.search().list(
        q="AI jobs climate change water scarcity internet outage future technology risks",
        part="id", type="video", order="viewCount",
        videoDuration="short" if fmt == "short" else "medium",
        publishedAfter=since, maxResults=15, relevanceLanguage="en",
    ).execute()
    ids = [i["id"]["videoId"] for i in res.get("items", [])]
    if not ids:
        return "Research unavailable; rely on well-established evidence and clearly label uncertainty."
    vids = yt.videos().list(part="snippet,statistics,contentDetails", id=",".join(ids)).execute()["items"]
    rows = [
        f"- \"{v['snippet']['title']}\" | {v['statistics'].get('viewCount', '?')} views"
        for v in vids
    ]
    notes = ask_ai(
        "You are a research assistant for a science and future-risk documentary channel.",
        "Review these popular videos only for audience-interest patterns, not as evidence. "
        "Suggest useful questions to investigate about AI and jobs, energy, water, climate, "
        "internet infrastructure, governance and other future risks. Do not repeat claims "
        "unless they can be verified with reliable evidence.\n" + "\n".join(rows),
        max_tokens=700,
    )
    hist["patterns"][fmt] = {"date": TODAY, "notes": notes}
    return notes


TOPIC_ROTATION = [
    "Water scarcity and drying rivers",
    "AI and jobs",
    "Climate change, extreme weather and food security",
    "Power-grid resilience and worldwide blackout scenarios",
    "Ocean warming, sea-level rise and glacier loss",
    "Global AI governance and concentration of power",
    "Air pollution and health",
    "Internet infrastructure and global connectivity",
    "Red or discolored rivers and harmful algal blooms",

]

# Topic-specific editorial profiles are deterministic guardrails, not a substitute
# for human review of nuanced factual claims.
TOPIC_FACT_ATTRIBUTIONS = {
    "Water scarcity and drying rivers": (
        r"\bUN[- ]Water\b", r"\bUNU[- ]INWEH\b", r"\bUnited Nations University\b",
    ),
    "AI and jobs": (r"\bILO\b", r"\bInternational Labour Organization\b"),
    "Global AI governance and concentration of power": (
        r"\bUnited Nations\b", r"\bUN Global Risk Report\b", r"\bUN (?:scientific )?panel\b",
        r"\bUN(?:'s|’s)\s+Independent International Scientific Panel on AI\b",
        r"\bIndependent International Scientific Panel on AI\b",
    ),
    "Power-grid resilience and worldwide blackout scenarios": (
        r"\bIEA\b", r"\bInternational Energy Agency\b",
    ),
    "Internet infrastructure and global connectivity": (
        r"\bITU\b", r"\bInternational Telecommunication Union\b",
    ),
    "Climate change, extreme weather and food security": (
        r"\bIPCC\b", r"\bIntergovernmental Panel on Climate Change\b",
    ),
    "Ocean warming, sea-level rise and glacier loss": (
        r"\bWMO\b", r"\bWorld Meteorological Organization\b",
    ),
    "Air pollution and health": (r"\bWHO\b", r"\bWorld Health Organization\b"),
    "Red or discolored rivers and harmful algal blooms": (
        r"\bNOAA\b", r"\bEPA\b", r"\bEnvironmental Protection Agency\b",
    ),
}

TOPIC_FACT_TERMS = {
    "Water scarcity and drying rivers": r"\b(?:water|river|scarcity|drought|aquifer|groundwater|basin)\b",
    "AI and jobs": r"\b(?:AI|artificial intelligence|generative AI|jobs?|employment|workplace)\b",
    "Global AI governance and concentration of power": r"\b(?:AI|artificial intelligence|governance|concentration of power|global risk)\b",
    "Power-grid resilience and worldwide blackout scenarios": r"\b(?:power|electricity|grid|energy|outage|resilience)\b",
    "Internet infrastructure and global connectivity": r"\b(?:internet|submarine cable|cable|connectivity|network)\b",
    "Climate change, extreme weather and food security": r"\b(?:climate|heat|drought|flood|extreme weather|food security)\b",
    "Ocean warming, sea-level rise and glacier loss": r"\b(?:ocean|sea level|glacier|marine|ocean heat|warming)\b",
    "Air pollution and health": r"\b(?:air pollution|pollution|particulate|smog|air quality)\b",
    "Red or discolored rivers and harmful algal blooms": r"\b(?:river|algal|bloom|cyanobacteria|water|discoloration)\b",
}

TOPIC_VISUAL_TERMS = {
    "Water scarcity and drying rivers": {
        "water", "river", "drought", "dry", "drying", "reservoir", "groundwater",
        "aquifer", "basin", "irrigation", "scarcity", "well", "wetland", "farmer",
        "farmers", "crop", "crops", "pipe", "rain",
    },
    "AI and jobs": {
        "ai", "artificial", "intelligence", "automation", "worker", "workers", "job",
        "jobs", "employment", "workplace", "robot", "robots", "office", "factory",
        "factories", "training", "skills",
    },
    "Global AI governance and concentration of power": {
        "ai", "artificial", "intelligence", "governance", "regulation", "policy",
        "power", "technology", "algorithm", "algorithms", "data", "computing",
    },
    "Power-grid resilience and worldwide blackout scenarios": {
        "power", "electricity", "grid", "blackout", "energy", "transmission",
        "substation", "transformer", "solar", "wind", "outage", "utility", "utilities",
    },
    "Internet infrastructure and global connectivity": {
        "internet", "submarine", "cable", "cables", "fibre", "fiber", "network",
        "data", "satellite", "connectivity", "telecom", "server", "repair", "ship",
    },
    "Climate change, extreme weather and food security": {
        "climate", "heat", "weather", "drought", "flood", "storm", "food", "crop",
        "farm", "farming", "precipitation", "extreme", "emissions", "wildfire",
    },
    "Ocean warming, sea-level rise and glacier loss": {
        "ocean", "sea", "glacier", "ice", "coast", "coastal", "warming", "coral",
        "marine", "water", "heat", "sea-level",
    },
    "Air pollution and health": {
        "air", "pollution", "particulate", "smog", "emissions", "health", "lungs",
        "vehicle", "factory", "monitor", "air-quality",
    },
    "Red or discolored rivers and harmful algal blooms": {
        "river", "algae", "algal", "bloom", "water", "discolored", "red",
        "cyanobacteria", "nutrient", "runoff", "lake", "sample", "testing",
    },
}


TOPIC_VISUAL_ANCHORS = {
    "Water scarcity and drying rivers": {
        "water", "river", "drought", "dry", "reservoir", "groundwater", "aquifer",
        "irrigation", "wetland", "well", "canal", "watershed", "dam", "crop",
        "farmer", "sampling", "monitor", "flood",
    },
    "AI and jobs": {
        "ai", "worker", "employee", "factory", "robot", "automation", "office",
        "workplace", "training", "skill", "warehouse", "computer", "assembly",
        "production", "classroom", "reskilling", "algorithm", "software", "code",
    },
    "Global AI governance and concentration of power": {
        "ai", "algorithm", "server", "rack", "data", "center", "datacenter", "computer",
        "chip", "processor", "semiconductor", "software", "code", "government",
        "conference", "policy", "regulator", "laboratory", "cloud", "compute",
    },
    "Power-grid resilience and worldwide blackout scenarios": {
        "power", "electricity", "grid", "transmission", "voltage", "pylon", "tower",
        "transmissionline", "substation", "transformer", "powerline", "turbine",
        "solar", "wind", "generator", "powerplant", "utility", "battery",
    },
    "Internet infrastructure and global connectivity": {
        "internet", "submarine", "undersea", "underwater", "cable", "fiber", "fibre",
        "optic", "telecom", "server", "router", "data", "center", "datacenter",
        "satellite", "ship", "landing", "station", "exchange",
    },
    "Climate change, extreme weather and food security": {
        "climate", "heatwave", "drought", "flood", "storm", "wildfire", "glacier",
        "crop", "farm", "farmer", "weather", "emission", "rainfall", "floodplain",
    },
    "Ocean warming, sea-level rise and glacier loss": {
        "ocean", "sea", "glacier", "iceberg", "coral", "reef", "coast", "coastal",
        "marine", "tide", "warming", "underwater",
    },
    "Air pollution and health": {
        "air", "pollution", "smog", "particulate", "emission", "monitor", "factory",
        "vehicle", "exhaust", "traffic", "industrial", "haze", "airquality",
        # Concrete public-health and street-level visuals used in real pollution reporting.
        "pedestrian", "mask", "street", "city", "urban", "commuter", "bus",
        "lung", "respiratory", "medical", "health", "laboratory", "scientist", "researcher",
    },
    "Red or discolored rivers and harmful algal blooms": {
        "river", "algae", "algal", "bloom", "cyanobacteria", "lake", "runoff",
        "sampling", "testing", "microscope", "nutrient", "water", "redtide",
    },
}

BANNED_VISUAL_PATTERN = re.compile(
    r"\b(?:haunted|ghost|phantom|monster|demon|horror|creepy|blood|"
    r"dark hallway|dark corridor|black forest|abandoned house|abandoned hallway|"
    r"mysterious door|no reflection|ghost train|phone ringing)\b",
    re.IGNORECASE,
)

def normalize_visual_search_keyword(keyword, topic):
    """Replace a blood metaphor with neutral scientific wording only for river-discoloration searches."""
    value = str(keyword).strip()
    if (
        topic == "Red or discolored rivers and harmful algal blooms"
        and re.search(r"\b(?:river|water|lake|algal|bloom)\b", value, re.IGNORECASE)
    ):
        value = re.sub(r"\bblood[-\s]+red\b", "red-discolored", value, flags=re.IGNORECASE)
    return value
GENERIC_VISUAL_TERMS = {
    "nature", "people", "city", "landscape", "footage", "video", "cinematic",
    "background", "scenery", "beautiful", "dark", "forest", "building",
    "technology", "documentary", "scene", "shot", "stock",
}
VISUAL_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "before", "but", "by",
    "can", "could", "did", "do", "does", "for", "from", "had", "has", "have",
    "how", "if", "in", "into", "is", "it", "its", "may", "might", "more",
    "most", "not", "of", "on", "or", "our", "out", "over", "should", "some",
    "than", "that", "the", "their", "them", "then", "there", "these", "they",
    "this", "those", "to", "under", "was", "were", "what", "when", "where",
    "which", "who", "will", "with", "would", "you", "your",
}
VISUAL_ABSTRACT_TERMS = {
    "change", "changes", "loss", "losses", "rise", "rising", "fall", "falling",
    "decline", "declining", "increase", "increases", "increasing", "decrease",
    "decreases", "decreasing", "warming", "heat", "temperature", "record",
    "records", "survey", "monitor", "monitoring", "study", "studies", "report",
    "reports", "evidence", "future", "global", "regional", "critical", "severe",
    "faster", "fast", "slow", "risk", "risks", "impact", "impacts", "challenge",
    "challenges", "solution", "solutions", "prepare", "preparing", "protect",
    "protection", "consequence", "consequences", "likely", "unlikely", "need",
    "needs", "needed", "must", "should", "invest", "investing", "scale",
    "scaling", "reduce", "reducing", "cut", "cuts", "act", "action", "actions",
    "help", "helps", "support", "supports", "ensure", "ensures", "ongoing",
    "official", "confirms", "confirmed", "update", "updates", "year", "years",
    "history", "observational", "hottest", "high", "higher", "low", "lower",
    "ecosystem", "ecosystems", "displacement",
}


def choose_topic(hist):
    """Advance the curated rotation after every attempted episode, not only successful posts."""
    runs = hist.get("runs", [])
    posts = hist.get("posts", [])
    previous = next(
        (item.get("topic") for item in reversed(runs) if item.get("topic") in TOPICS),
        None,
    )
    if previous is None:
        previous = next(
            (item.get("topic") for item in reversed(posts) if item.get("topic") in TOPICS),
            None,
        )
    try:
        start = TOPIC_ROTATION.index(previous)
    except ValueError:
        start = -1
    for offset in range(1, len(TOPIC_ROTATION) + 1):
        candidate = TOPIC_ROTATION[(start + offset) % len(TOPIC_ROTATION)]
        if candidate in TOPICS:
            return candidate
    raise RuntimeError("No curated documentary topics are available")


# ---------------------------------------------------------------- 2. script
def documentary_script_response_schema():
    """Compact structured-output schema for documentary metadata."""
    return {
        "type": "OBJECT",
        "properties": {
            "topic": {"type": "STRING"},
            "title": {"type": "STRING"},
            "description": {"type": "STRING"},
            "tags": {"type": "ARRAY", "items": {"type": "STRING"}},
            "narration": {"type": "STRING"},
            "visual_keywords": {"type": "ARRAY", "items": {"type": "STRING"}},
            "sources": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "title": {"type": "STRING"},
                        "url": {"type": "STRING"},
                        "supports": {"type": "STRING"},
                    },
                    "required": ["title", "url", "supports"],
                },
            },
        },
        "required": [
            "topic", "title", "description", "tags",
            "narration", "visual_keywords", "sources",
        ],
    }

def write_script(fmt, patterns, hist, topic=None, include_visual_plan=True):
    topic = topic or choose_topic(hist)
    if topic not in TOPICS:
        raise ValueError(f"Topic is not in the curated evidence catalogue: {topic}")
    recent_items = hist.get("posts", [])[-40:] + hist.get("runs", [])[-40:]
    recent = list(dict.fromkeys(
        item.get("title") for item in recent_items if item.get("title")
    ))[-40:]
    recent_topics = [
        item.get("topic", "unknown")
        for item in hist.get("runs", [])[-8:]
        if item.get("topic")
    ]
    evidence_catalogue = evidence_catalogue_text()
    if fmt == "short":
        spec = ("A SHORT vertical explainer, 125-145 spoken words, about 50-60 seconds. Count the narration words before returning and never submit fewer than 120 or more than 150. "
                "Open with a gripping question or plausible scenario. Explain one real risk "
                "and end with a clearly labeled SOLUTIONS section containing 2-3 concrete actions plus a thoughtful question for viewers.")
    else:
        spec = ("A LONG documentary, 900-1200 spoken words, about 6-8 minutes. "
                "Use a strong hook, clear sections, real-world evidence, competing viewpoints, "
                "uncertainties, impacts on ordinary people, practical solutions, and a thoughtful ending.")
    prompt = f"""Create an ORIGINAL, realistic, thought-provoking future-risk documentary for a faceless channel.
{spec}

This episode's required topic is exactly: {topic}
Do not switch to a different topic. The topic was selected by a deliberate rotation from the
curated evidence catalogue, not randomly. Environmental investigations are intentionally frequent,
including water scarcity, climate extremes, ocean warming, glacier loss, air pollution, and river
ecosystem health. Other episodes cover AI, jobs, energy, and infrastructure risks.

Research notes and audience-interest patterns (not proof):
{patterns}

Curated authoritative evidence catalogue (use this as the factual starting point; do not invent claims or URLs):
{evidence_catalogue}

Use the exact required topic above and its matching evidence section from the catalogue. The hypothetical idea of a single world government must remain explicitly hypothetical; existing UN cooperation is not a world government.

Titles already used (avoid repeating them):
{recent}

Recent topics already covered (avoid unnecessary immediate repetition):
{recent_topics}

Investigative documentary rules (mandatory):
- Make this feel like a high-quality investigative documentary, NEVER a fictional horror story.
- Open with a striking question or documented real-world development, not an invented character,
  fake emergency broadcast, fictional town, or fabricated eyewitness.
- Build a clear investigation: what is happening now; what reliable evidence shows; what experts
  disagree about; what could plausibly happen next; who would be affected; and what solutions exist.
- The narration MUST use four clearly separated spoken labels in this order: "FACT:", "FORECAST:", "WHAT-IF:", and "SOLUTIONS:".
  FACT contains only documented evidence from the matching catalogue topic and explicitly names an\n  institution from that topic's catalogue. For AI governance, name the UN's Independent International\n  Scientific Panel on AI or the United Nations explicitly; vague phrases such as 'experts say' are not attribution. FORECAST describes a
  credible, qualified future risk and its uncertainty; include an explicit qualifier such as "likely", "unlikely", "could", "may", "might", "depends on", "not inevitable", "not guaranteed", or "under some scenarios". WHAT-IF is explicitly hypothetical and must
  never be presented as an event that has happened or a prediction that is certain.
- Use specific, checkable evidence. Never invent statistics, studies, report titles, quotations,
  experts, dates, or source URLs. If a precise claim cannot be supported, omit it or qualify it.
- Ground factual statements in the supplied evidence catalogue. Do not invent statistics, study findings, source titles, or URLs. Keep forecasts and what-if scenarios clearly separate from documented facts.
- The application will attach the exact reachable sources from the selected catalogue topic. Do not substitute other sources.
- Explain uncertainty, limitations, and competing viewpoints fairly. Avoid claiming that a forecast
  is certain or that a worst-case scenario is inevitable.
- Use serious, confident, human narration; cinematic pacing, meaningful pauses, and suspense created
  by evidence and unanswered questions—not fake scares, gore, or exaggerated claims.
- Include a dedicated spoken "SOLUTIONS:" section after WHAT-IF. It must name at least two concrete, feasible actions and keep them grounded in the evidence. Make the final spoken sentence a thoughtful viewer question ending in a question mark. Do not place a sign-off or any text after it.
- Visual search phrases must describe authentic documentary footage relevant to each section:
  real workplaces, workers, data centres, power grids, reservoirs, rivers, farms, laboratories,
  scientific fieldwork, public infrastructure, and affected communities. Never request haunted-house
  imagery or visuals that falsely imply a hypothetical event is real.
- Research notes above indicate audience interest only; they are NOT factual evidence.

Reply with ONLY a JSON object with these keys:
"topic": exact topic name selected from the evidence catalogue,
"title": under 85 characters, specific and curiosity-driven, no hashtags,
"description": 2-3 accurate sentences; disclose clearly if discussing a hypothetical scenario,
"tags": list of up to 10 short tags,
"narration": the full spoken text as one string,
"visual_keywords": list of 8-12 relevant documentary-footage search phrases,
"sources": list of 2-5 objects, each with "title", "url", and "supports" (the claim it supports)."""
    raw = ask_ai(
        "You are an investigative science communicator and future-risk documentary writer. "
        "Be compelling, evidence-aware, balanced, and solution-focused.",
        prompt, max_tokens=1200 if fmt == "short" else 5000, json_mode=True,
        response_schema=documentary_script_response_schema(),
    )
    meta = parse_meta(raw)
    if fmt == "short":
        meta = repair_short_script_length(meta, topic)
    meta = ensure_viewer_question(meta, fmt)
    meta = validate_documentary_script(
        verify_source_links(meta), expected_topic=topic, fmt=fmt
    )

    # A second editorial polish call is opt-in; deterministic quality gates still run by default.
    if fmt == "short" and env("ENABLE_SCRIPT_POLISH").lower() == "true":
        try:
            better = ask_ai(
                "You are a careful editor of short science and future-risk explainers.",
                "Improve this short investigative documentary script. Keep it evidence-led, never "
                "turn it into fictional horror. Preserve real source entries and all supported facts; "
                "do not add unsupported claims or invent sources. Strengthen the hook, keep it balanced, "
                "120-150 words. Preserve the exact FACT, FORECAST, WHAT-IF, and SOLUTIONS labels in that order; make SOLUTIONS name at least two concrete actions. Clearly label hypotheticals. "
                "Reply with ONLY the same JSON object (same keys).\n\n" + json.dumps(meta),
                max_tokens=1200, json_mode=True,
            )
            polished = repair_short_script_length(parse_meta(better), topic)
            polished = ensure_viewer_question(polished, fmt)
            meta = validate_documentary_script(
                verify_source_links(polished), expected_topic=topic, fmt=fmt
            )
        except Exception as e:
            print("Polish pass skipped:", e)
    if include_visual_plan:
        meta["visual_scenes"] = make_visual_plan(meta["narration"], topic=topic, fmt=fmt)
    return meta


def make_visual_plan(narration, topic=None, fmt="short"):
    """Create narration-matched scenes; retry once with exact segment guidance, then fail closed."""
    sentences = re.split(r"(?<=[.!?])\s+", narration.strip())
    sentences = [sentence.strip() for sentence in sentences if sentence.strip()]
    group_size = 1 if fmt == "short" else 2
    chunks = [
        " ".join(sentences[i:i + group_size]).strip()
        for i in range(0, len(sentences), group_size)
    ]
    if not chunks:
        raise ValueError("Narration is empty; cannot plan documentary scenes.")
    if fmt == "short" and len(chunks) < 5:
        raise ValueError(
            "A short documentary needs at least five distinct narration scenes; "
            f"only {len(chunks)} were available."
        )

    numbered = "\n".join(f"{i + 1}. EXACT NARRATION SEGMENT: {chunk}" for i, chunk in enumerate(chunks))
    topic_anchors = TOPIC_VISUAL_ANCHORS.get(topic, set())
    if topic and len(topic_anchors) < 2:
        raise ValueError(f"No strict visual anchors are configured for topic {topic!r}.")
    anchor_list = ", ".join(sorted(topic_anchors))

    def validate_plan(raw):
        try:
            start, end = raw.find("{"), raw.rfind("}")
            if start < 0 or end <= start:
                raise ValueError("AI footage plan did not contain a JSON object.")
            data = json.loads(raw[start:end + 1])
        except (TypeError, json.JSONDecodeError, ValueError):
            raise ValueError(
                "AI footage plan returned invalid JSON; refusing to use unverified filler footage."
            ) from None

        scenes = data.get("scenes", []) if isinstance(data, dict) else []
        if not isinstance(scenes, list) or len(scenes) != len(chunks):
            raise ValueError("AI footage plan did not return one scene for every narration segment.")

        # Models sometimes return valid scenes with indexes as strings, zero-based indexes,
        # omitted indexes, or a shuffled array. Normalize only unambiguous structures:
        # complete numeric permutations are sorted by index; omitted indexes use array order
        # only when every supplied index (if any) agrees with its current position. The
        # narration/anchor checks below still validate every scene against its exact sentence.
        parsed_indexes = []
        for item in scenes:
            if not isinstance(item, dict) or not isinstance(item.get("keywords"), list):
                raise ValueError("AI footage plan contains an invalid scene object.")
            raw_index = item.get("index")
            if raw_index is None or raw_index == "":
                parsed_indexes.append(None)
            elif isinstance(raw_index, int) and not isinstance(raw_index, bool):
                parsed_indexes.append(raw_index)
            elif isinstance(raw_index, str) and raw_index.strip().isdigit():
                parsed_indexes.append(int(raw_index.strip()))
            else:
                raise ValueError("AI footage plan has a non-numeric scene index.")

        present_indexes = [index for index in parsed_indexes if index is not None]
        expected_indexes = set(range(1, len(chunks) + 1))
        zero_based_indexes = set(range(len(chunks)))
        if len(present_indexes) == len(chunks) and len(set(present_indexes)) == len(chunks):
            if set(present_indexes) in (expected_indexes, zero_based_indexes):
                scenes = [
                    item for _, item in sorted(zip(present_indexes, scenes), key=lambda pair: pair[0])
                ]
            else:
                raise ValueError("AI footage plan has missing, duplicate, or inconsistent scene indexes.")
        elif len(present_indexes) < len(chunks):
            if not all(
                index is None or index in {position, position + 1}
                for position, index in enumerate(parsed_indexes)
            ):
                raise ValueError("AI footage plan has missing, duplicate, or inconsistent scene indexes.")
            # Array order is accepted only for fully omitted or position-consistent indexes.
        else:
            raise ValueError("AI footage plan has missing, duplicate, or inconsistent scene indexes.")

        topic_terms = visual_tokens(" ".join(TOPIC_VISUAL_TERMS.get(topic, set())))
        anchor_terms = visual_tokens(" ".join(topic_anchors))
        plan = []
        stopwords = {
            "the", "and", "for", "with", "that", "this", "from", "into", "are", "was",
            "were", "will", "could", "would", "should", "have", "has", "had", "its",
            "their", "they", "them", "then", "than", "when", "where", "what", "which",
            "who", "how", "why", "about", "after", "before", "while", "because", "there",
            "these", "those", "some", "more", "most", "many", "much", "very", "already",
            "also", "only", "not", "but", "yet", "can", "may", "might", "if", "as",
            "at", "by", "on", "in", "of", "to", "a", "an", "is", "it",
        }
        for expected, item in enumerate(scenes, 1):
            if not isinstance(item, dict) or not isinstance(item.get("keywords"), list):
                raise ValueError("AI footage plan contains an invalid scene object.")
            keywords = [
                normalize_visual_search_keyword(k, topic)
                for k in item["keywords"] if str(k).strip()
            ][:4]
            if len(keywords) < 2:
                raise ValueError(f"Scene {expected} has too few specific footage searches.")

            scene_terms = visual_tokens(chunks[expected - 1]) - stopwords
            keyword_terms = []
            for keyword in keywords:
                if BANNED_VISUAL_PATTERN.search(keyword):
                    raise ValueError(
                        f"Scene {expected} requested fictional or horror footage: {keyword!r}."
                    )
                tokens = visual_tokens(keyword)
                meaningful = tokens - GENERIC_VISUAL_TERMS
                if len(meaningful) < 1:
                    raise ValueError(f"Scene {expected} contains a generic footage search: {keyword!r}.")
                if topic and not (tokens & scene_terms or tokens & topic_terms or len(tokens & anchor_terms) >= 2):
                    raise ValueError(
                        f"Scene {expected} footage search does not match its narration or topic: {keyword!r}."
                    )
                anchor_overlap = tokens & anchor_terms
                if topic and len(anchor_overlap) < 2:
                    raise ValueError(
                        f"Scene {expected} footage search is ambiguous; it needs at least two "
                        f"concrete topic-specific anchors: {keyword!r}."
                    )
                keyword_terms.append(tokens)

            if topic and not any(tokens & scene_terms for tokens in keyword_terms):
                raise ValueError(
                    f"Scene {expected} has no footage search tied to its specific narration segment."
                )
            if topic and not any(len(tokens & anchor_terms) >= 2 for tokens in keyword_terms):
                raise ValueError(
                    f"Scene {expected} has no sufficiently specific search for topic {topic!r}."
                )
            plan.append({"text": chunks[expected - 1], "keywords": keywords})
        return plan

    first_prompt = (
        "For each numbered narration segment, return 2-4 concise, concrete search phrases "
        "for authentic documentary footage that directly depicts that exact segment. At least "
        "one phrase in each scene MUST repeat a visible subject or concrete content noun from "
        "that exact sentence; do not reuse generic topic searches across unrelated sentences. "
        "Every phrase must contain at least TWO concrete anchors from this topic vocabulary: "
        + anchor_list + ". Use physical subjects such as ecosystems, equipment, infrastructure, "
        "workers, or scientific instruments. Do not rely on ambiguous words such as 'global', "
        "'service', or 'technology'. For red/discolored-river topics, use neutral scientific "
        "wording such as 'red-discolored river water', 'algal bloom' or 'water sampling'; never "
        "use blood metaphors or imply literal blood. Return exactly one scene per segment, in "
        "the same array order, with integer indexes 1 through N and no gaps. Never omit a sentence. "
        "If a claim is hypothetical, use clearly illustrative real-world subject footage, never "
        "fake news imagery. Return ONLY JSON: "
        '{"scenes":[{"index":1,"keywords":["...","..."]}]}\n\n' + numbered
    )
    try:
        raw = ask_ai(
            "You are a documentary footage researcher. Match visuals precisely to narration. "
            "Never imply that illustrative footage documents an event it does not show.",
            first_prompt, max_tokens=1800, json_mode=True,
        )
        try:
            return validate_plan(raw)
        except ValueError as first_error:
            repair_prompt = (
                "Your previous scene plan failed strict validation: " + str(first_error) + "\n"
                "Repair the searches only. Do not rewrite narration, change scene order, or invent "
                "footage. Return exactly one scene for every numbered segment, in the same "
                "array order, with integer indexes 1 through N and no gaps. For every numbered "
                "segment, include at least one phrase that repeats a visible subject or concrete noun "
                "from that exact narration segment, plus at least "
                "two topic anchors from this vocabulary: " + anchor_list + ". Do not use the same "
                "generic phrase for several scenes. Return ONLY the required JSON object.\n\n"
                + numbered
            )
            repaired_raw = ask_ai(
                "You are correcting a documentary footage plan after a specific validation failure. "
                "Be exact, conservative, and scene-specific.",
                repair_prompt, max_tokens=1800, json_mode=True,
            )
            try:
                return validate_plan(repaired_raw)
            except ValueError as second_error:
                raise ValueError(
                    "Scene plan failed strict validation after one targeted repair: "
                    + str(second_error)
                ) from None
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(
            "Scene planning could not complete safely: " + safe_ai_error_summary(exc)
        ) from None


def parse_meta(raw):
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("AI script response was empty; refusing to generate an unsourced documentary.")
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("AI script response did not contain a JSON object; refusing to continue.")
    try:
        meta = json.loads(raw[start:end + 1], strict=False)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"AI script response was malformed JSON (line {exc.lineno}, column {exc.colno})."
        ) from None
    if not isinstance(meta, dict):
        raise ValueError("AI script response must be a JSON object.")
    for k in ("topic", "title", "description", "narration", "visual_keywords"):
        if k not in meta:
            raise ValueError(f"Script missing '{k}'")
    meta.setdefault("tags", [])
    meta.setdefault("sources", [])
    if not isinstance(meta["sources"], list):
        raise ValueError("Script sources must be a list")
    if not isinstance(meta["visual_keywords"], list) or len(meta["visual_keywords"]) < 4:
        raise ValueError("Script must include at least four documentary footage search phrases")
    return meta


def ensure_viewer_question(meta, fmt):
    """Guarantee a spoken closing question without changing evidence or sources."""
    narration = str(meta.get("narration", "")).strip()
    # Treat a question followed by closing quotation marks as a valid ending.
    if re.search(r"\?\s*[\"'”’)]*\s*$", narration):
        return meta
    closing_question = "What should we do first?"
    repaired = (narration.rstrip() + " " + closing_question).strip()
    words = re.findall(r"\b[\w’'-]+\b", repaired)
    if fmt == "short" and len(words) > 160:
        raise ValueError(
            "Short documentary narration is too long to add its required closing question "
            f"without editing evidence; got {len(words)} words."
        )
    meta["narration"] = repaired
    return meta


def repair_short_script_length(meta, topic):
    """Repair only short-script length; preserve the original curated sources and metadata."""
    narration = str(meta.get("narration", "")).strip()
    count = len(re.findall(r"\b[\w’'-]+\b", narration))
    # Match the deterministic validator's accepted short-script range. A second
    # model call is unnecessary when the first script is already publishable; avoid
    # turning a valid script into a failed run during temporary provider outages.
    if 110 <= count <= 160:
        return meta

    raw = ask_ai(
        "You are a careful documentary script editor. Do not invent evidence.",
        "This short documentary narration has " + str(count) + " words. Revise ONLY the narration "
        "to 125-145 words. Preserve the exact FACT, FORECAST, WHAT-IF, and SOLUTIONS labels in "
        "their existing order, preserve the named institution and all existing supported claims, "
        "and keep the final sentence as a thoughtful viewer question. Do not add statistics, "
        "dates, quotations, studies, people, institutions, events, sources, or URLs. Expand only "
        "with clear transitions and explanation of points already present; if it cannot be done "
        "without adding claims, return the original narration unchanged. Return the same JSON "
        "object and keys. The required topic is exactly " + repr(topic) + ".\n\n" + json.dumps(meta),
        max_tokens=1200, json_mode=True,
    )
    revised = parse_meta(raw)
    if revised.get("topic") != topic:
        raise ValueError("Short-script length repair changed the required topic.")
    repaired = dict(meta)
    repaired["narration"] = str(revised.get("narration", "")).strip()
    repaired_count = len(re.findall(r"\b[\w’'-]+\b", repaired["narration"]))
    if not 125 <= repaired_count <= 145:
        raise ValueError(
            "Short-script length repair did not produce 125-145 words; "
            f"got {repaired_count}. Refusing to publish an incomplete script."
        )
    # Deliberately retain the original topic, source list, title, and visual metadata.
    return repaired


def validate_documentary_script(meta, expected_topic, fmt):
    """Deterministic editorial gate for topic, evidence attribution and documentary framing."""
    if meta.get("topic") != expected_topic:
        raise ValueError(
            f"Script topic drift: expected {expected_topic!r}, got {meta.get('topic')!r}"
        )
    narration = str(meta.get("narration", "")).strip()
    words = re.findall(r"\b[\w’'-]+\b", narration)
    if fmt == "short" and not 110 <= len(words) <= 160:
        raise ValueError(
            f"Short documentary narration must contain 110-160 words; got {len(words)}."
        )

    # Reject recognisable fictional-horror framing before voice or video is rendered.
    fiction_patterns = (
        (r"\b(?:[Oo]ne|[Tt]hat)\s+(?:[Mm]orning|[Nn]ight|[Ee]vening)\s+when\s+[A-Z][a-z]{2,}\b", 0),
        (r"\b(?:a|the)\s+(?:man|woman|boy|girl|family|town|village)\s+(?:named|called)\b", re.IGNORECASE),
        (r"\b(?:ghost|haunted|phantom|monster|demon|no reflection|the phone rang|a phone rang|"
         r"the last train to|the house that|the road that)\b", re.IGNORECASE),
        (r"\b(?:he|she)\s+(?:heard|opened|switched on)\s+(?:a|the)\s+(?:door|phone|radio)\b",
         re.IGNORECASE),
    )
    if any(re.search(pattern, narration, flags) for pattern, flags in fiction_patterns):
        raise ValueError(
            "Fictional story framing detected; documentary narration must investigate real evidence, "
            "not invented characters, events or horror tropes."
        )

    label_patterns = {
        "FACT": r"\bFACT\s*:",
        "FORECAST": r"\bFORECAST\s*:",
        "WHAT-IF": r"\bWHAT[- ]IF\s*:",
        "SOLUTIONS": r"\bSOLUTIONS\s*:",
    }
    matches = {label: re.search(pattern, narration, flags=re.IGNORECASE)
               for label, pattern in label_patterns.items()}
    missing = [label for label, match in matches.items() if not match]
    if missing:
        raise ValueError(
            "Documentary narration must clearly separate FACT, FORECAST, and WHAT-IF; "
            f"missing labels: {', '.join(missing)}."
        )
    positions = [matches[label].start() for label in ("FACT", "FORECAST", "WHAT-IF", "SOLUTIONS")]
    if positions != sorted(positions):
        raise ValueError("FACT, FORECAST and WHAT-IF sections must appear in that order.")
    if len(re.findall(r"\b[\w’'-]+\b", narration[:positions[0]])) > 24:
        raise ValueError("The opening must not contain a long unlabelled story before FACT.")

    fact = narration[matches["FACT"].end():matches["FORECAST"].start()].strip()
    forecast = narration[matches["FORECAST"].end():matches["WHAT-IF"].start()].strip()
    what_if = narration[matches["WHAT-IF"].end():matches["SOLUTIONS"].start()].strip()
    solutions = narration[matches["SOLUTIONS"].end():].strip()

    institutions = TOPIC_FACT_ATTRIBUTIONS.get(expected_topic, ())
    if not institutions or not any(re.search(pattern, fact, re.IGNORECASE) for pattern in institutions):
        raise ValueError(
            "FACT section must explicitly attribute a documented claim to an institution "
            "from the matching evidence catalogue."
        )
    fact_terms = TOPIC_FACT_TERMS.get(expected_topic)
    if not fact_terms or not re.search(fact_terms, fact, re.IGNORECASE):
        raise ValueError("FACT section does not contain a clear factual claim about the selected topic.")
    if not re.search(
        r"\b(?:could|may|might|possible|possibly|potential|risk|projected|projection|"
        r"forecast|uncertain|uncertainty|depend(?:s|ing)?|likely|unlikely|"
        r"not inevitable|not guaranteed|not certain|not assured|not predetermined|"
        r"conditional|contingent|under certain conditions|under some scenarios|"
        r"is expected to|are expected to|expected to|is forecast to|are forecast to|"
        r"varies with|range of outcomes)\b",
        forecast, re.IGNORECASE,
    ):
        raise ValueError("FORECAST section must qualify uncertainty rather than state certainty.")
    if not re.search(r"\b(?:if|imagine|hypothetical|scenario)\b", what_if, re.IGNORECASE):
        raise ValueError("WHAT-IF section must explicitly identify its scenario as hypothetical.")

    # Validate the dedicated response section, not an arbitrary keyword near the end.
    # Exclude the final viewer question so it cannot satisfy the action requirement.
    solution_body = re.sub(r"\s*[^.!?]*\?\s*$", "", solutions).strip()
    action_verbs = re.findall(
        r"\b(?:conserv\w*|repair\w*|protect\w*|restor\w*|monitor\w*|prepar\w*|"
        r"adapt\w*|invest\w*|reduc\w*|improv\w*|strengthen\w*|regulat\w*|train\w*|"
        r"reskill\w*|plan\w*|shar\w*|upgrad\w*|maintain\w*|diversif\w*|transition\w*|"
        r"build\w*|switch\w*|fund\w*|recycl\w*|support\w*|inspect\w*|replac\w*|"
        r"install\w*|enforc\w*|expand\w*|measur\w*|test\w*|treat\w*|reuse\w*|"
        r"educat\w*|coordinat\w*|audit\w*|implement\w*|prioriti\w*|disclos\w*|"
        r"verify\w*|safeguard\w*|limit\w*|establish\w*|publish\w*|provid\w*|"
        r"creat\w*|enabl\w*|requir\w*|consult\w*|assess\w*|evaluat\w*|"
        r"document\w*|track\w*|decentraliz\w*|adopt\w*|deploy\w*|compensat\w*|"
        r"negotiat\w*|electrif\w*|retrofit\w*|moderniz\w*|phase\w*|cut\w*|"
        r"report\w*|engag\w*|participat\w*)\b",
        solution_body, re.IGNORECASE,
    )
    if len({verb.lower() for verb in action_verbs}) < 2:
        raise ValueError(
            "SOLUTIONS section must name at least two concrete actions, such as "
            "conserving, repairing, monitoring, funding, regulating, training, or restoring."
        )
    if not narration.endswith("?"):
        raise ValueError("Documentary narration must end with a thoughtful viewer question.")
    if len(meta.get("sources", [])) < 2:
        raise ValueError("Documentary must cite at least two curated institutional sources.")
    if not str(meta.get("title", "")).strip() or len(str(meta["title"])) >= 85:
        raise ValueError("Documentary title must be 1-84 characters.")
    if not str(meta.get("description", "")).strip():
        raise ValueError("Documentary description is required.")
    return meta


def verify_source_links(meta):
    """Use curated, allowlisted institutional sources without failing on transient site blocks.

    A source is accepted only when it comes from the repository's evidence catalogue,
    uses HTTPS, and belongs to an approved institution. Network reachability is logged
    as diagnostic information only: public institutions sometimes rate-limit automated
    requests, and a temporary block must not erase otherwise valid evidence.
    """
    topic = str(meta.get("topic", "")).strip()
    candidates = sources_for_topic(topic)
    if len(candidates) < 2:
        raise ValueError(f"Unknown or unsupported documentary topic: {topic!r}")

    trusted_domains = (
        "ilo.org", "un.org", "unwater.org", "iea.org", "itu.int",
        "ipcc.ch", "noaa.gov", "epa.gov", "wmo.int", "who.int",
    )
    approved = []
    for source in candidates:
        url = str(source.get("url", "")).strip()
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        trusted = any(host == domain or host.endswith("." + domain) for domain in trusted_domains)
        if parsed.scheme != "https" or not trusted:
            print("Rejected non-approved evidence URL:", url)
            continue
        if not parsed.path and not parsed.query:
            print("Rejected incomplete evidence URL:", url)
            continue
        approved.append(source)

        # Reachability is useful telemetry, not a publication gate. Keep curated
        # citations when a government/university site rate-limits or blocks CI.
        try:
            response = requests.get(
                url, timeout=12,
                headers={"User-Agent": "ScaryAutopilotResearch/1.0"},
                allow_redirects=True,
            )
            final = urlparse(str(getattr(response, "url", url)))
            final_host = (final.hostname or "").lower()
            final_trusted = any(
                final_host == domain or final_host.endswith("." + domain)
                for domain in trusted_domains
            )
            if not response.ok or final.scheme != "https" or not final_trusted:
                print("Evidence link could not be confirmed live; retaining curated citation:", url)
        except requests.RequestException as exc:
            print("Evidence link check temporarily unavailable; retaining curated citation:",
                  url, str(exc)[:120])

    if len(approved) < 2:
        raise ValueError(
            f"Only {len(approved)} approved institutional sources exist for {topic!r}; "
            "refusing to produce an insufficiently sourced documentary."
        )
    meta["sources"] = approved
    print(f"Evidence check passed for {topic}: {len(approved)} curated institutional sources")
    return meta

# ---------------------------------------------------------------- 3. voice + captions
async def _tts(text, mp3_path):
    import edge_tts
    try:
        com = edge_tts.Communicate(text, VOICE, rate="-5%", boundary="WordBoundary")
    except TypeError:
        com = edge_tts.Communicate(text, VOICE, rate="-5%")
    words = []
    with open(mp3_path, "wb") as f:
        async for ch in com.stream():
            if ch["type"] == "audio":
                f.write(ch["data"])
            elif ch["type"] == "WordBoundary":
                words.append((ch["offset"] / 1e7, ch["text"]))
    return words


def srt_time(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def make_voice_and_captions(fmt, narration):
    mp3 = WORK / "voice.mp3"
    words = asyncio.run(_tts(narration, mp3))
    duration = media_duration(mp3)
    if not words:  # fallback: spread words evenly
        toks = narration.split()
        step = duration / max(len(toks), 1)
        words = [(i * step, w) for i, w in enumerate(toks)]
    n = 4 if fmt == "short" else 7
    lines = []
    for i in range(0, len(words), n):
        grp = words[i:i + n]
        start = grp[0][0]
        end = words[i + n][0] if i + n < len(words) else duration
        if end <= start:
            end = start + 0.5
        lines.append(f"{len(lines) + 1}\n{srt_time(start)} --> {srt_time(end)}\n{' '.join(w for _, w in grp)}\n")
    (WORK / "captions.srt").write_text("\n".join(lines), encoding="utf-8")
    return duration


# ---------------------------------------------------------------- 4. video
def visual_tokens(value):
    """Normalize stock-search metadata so singulars and common cable synonyms compare."""
    aliases = {
        "submarine": "underwater", "undersea": "underwater",
        "fibre": "fiber", "fibres": "fiber", "fibers": "fiber",
        "telecommunications": "telecom", "telecommunication": "telecom",
        "datacentre": "datacenter", "datacentres": "datacenter",
        "servers": "server", "routers": "router", "cables": "cable",
        "rivers": "river", "workers": "worker", "employees": "employee",
        "farmers": "farmer", "crops": "crop", "glaciers": "glacier",
        "substations": "substation", "transformers": "transformer",
        "turbines": "turbine", "blooms": "bloom", "algal": "algae",
        "vehicles": "vehicle", "emissions": "emission", "storms": "storm",
        "floods": "flood", "droughts": "drought", "robots": "robot", "robotics": "robot",
        "factories": "factory", "offices": "office", "chips": "chip",
        "algorithms": "algorithm", "algorithmic": "algorithm", "regulators": "regulator",
        "riverbed": "river", "riverbeds": "river", "pylons": "pylon", "racks": "rack",
        "aquifers": "aquifer", "reservoirs": "reservoir", "wetlands": "wetland", "monitoring": "monitor",
        "wells": "well", "dams": "dam", "satellites": "satellite",
        "ships": "ship", "routers": "router", "skills": "skill",
        "pedestrians": "pedestrian", "masks": "mask", "streets": "street",
        "commuters": "commuter", "buses": "bus", "lungs": "lung",
        "scientists": "scientist", "researchers": "researcher", "laboratories": "laboratory",
    }
    return {
        aliases.get(token, token)
        for token in re.findall(r"[a-z0-9]+", str(value).lower())
    }


def stock_tags_match(tags, keyword, topic, scene_text=None):
    """Require topic anchors and, where possible, a visible subject from this narration scene."""
    if not tags or not keyword or not topic:
        return False
    tag_terms = visual_tokens(tags)
    keyword_terms = visual_tokens(keyword)
    anchors = visual_tokens(" ".join(TOPIC_VISUAL_ANCHORS.get(topic, set())))
    matched = tag_terms & keyword_terms & anchors
    if len(matched) < 2:
        return False

    if scene_text:
        scene_terms = (
            visual_tokens(scene_text)
            - VISUAL_STOPWORDS
            - GENERIC_VISUAL_TERMS
            - VISUAL_ABSTRACT_TERMS
        )
        if scene_terms:
            scene_overlap = scene_terms & keyword_terms
            if not scene_overlap:
                return False
            # If the narration/query share a concrete non-topic noun (for example
            # "infrastructure" or "seawall"), the clip metadata must confirm it.
            # Otherwise fall back to their shared topic anchors.
            specific_terms = scene_overlap - anchors
            required_terms = specific_terms or scene_overlap
            if not (tag_terms & required_terms):
                return False
    return True



def stock_search_queries(keywords, topic=None, scene_text=None, max_fallbacks=3):
    """Add narrow narration-derived searches while preserving concrete scene anchors."""
    queries = []
    for keyword in keywords[:8]:
        value = str(keyword).strip()
        if value and value not in queries:
            queries.append(value)

    if not topic or not scene_text or max_fallbacks <= 0:
        return queries

    topic_anchors = visual_tokens(" ".join(TOPIC_VISUAL_ANCHORS.get(topic, set())))
    scene_terms = (
        visual_tokens(scene_text)
        - VISUAL_STOPWORDS
        - GENERIC_VISUAL_TERMS
        - VISUAL_ABSTRACT_TERMS
    )
    scene_anchors = sorted(scene_terms & topic_anchors)
    keyword_terms = set().union(*(visual_tokens(value) for value in queries)) if queries else set()
    broad_scene_terms = {
        "infrastructure", "system", "systems", "management", "condition",
        "conditions", "severity", "basin", "basins", "community", "communities",
        "environment", "environmental", "protection",
    }
    specific_terms = scene_terms - topic_anchors - broad_scene_terms
    specific_terms &= keyword_terms
    ordered_specific = []
    for token in re.findall(r"[a-z0-9]+", str(scene_text).lower()):
        for normalized in visual_tokens(token):
            if normalized in specific_terms and normalized not in ordered_specific:
                ordered_specific.append(normalized)

    preferred = {
        "Red or discolored rivers and harmful algal blooms": (
            "bloom", "lake", "river", "water", "runoff", "sampling",
            "testing", "cyanobacteria", "microscope", "nutrient", "redtide",
        ),
    }.get(topic, ())
    added = 0
    for scene_anchor in scene_anchors:
        complements = []
        # Prefer companion anchors from the AI's own query that contains this scene anchor.
        for keyword in queries:
            keyword_terms = visual_tokens(keyword)
            if scene_anchor not in keyword_terms:
                continue
            for token in re.findall(r"[a-z0-9]+", keyword.lower()):
                for normalized in visual_tokens(token):
                    if (
                        normalized in topic_anchors
                        and normalized != scene_anchor
                        and normalized not in complements
                    ):
                        complements.append(normalized)
        for term in preferred:
            if term in topic_anchors and term != scene_anchor and term not in complements:
                complements.append(term)
        for term in sorted(topic_anchors - {scene_anchor}):
            if term not in complements:
                complements.append(term)

        for complement in complements:
            for specific in (ordered_specific or [None]):
                parts = [specific, scene_anchor, complement] if specific else [scene_anchor, complement]
                query = " ".join(parts)
                if query in queries:
                    continue
                queries.append(query)
                added += 1
                if added >= max_fallbacks:
                    return queries
    return queries


def find_candidates(keywords, fmt, W, topic=None, scene_text=None, required_duration=None):
    """Search stock footage, rejecting results whose returned metadata is not topic-specific."""
    per_kw = []
    pix, pex = env("PIXABAY_API_KEY"), env("PEXELS_API_KEY")
    search_terms = stock_search_queries(keywords, topic=topic, scene_text=scene_text)
    original_terms = list(dict.fromkeys(
        str(value).strip() for value in keywords[:8] if str(value).strip()
    ))
    fallback_terms = [value for value in search_terms if value not in original_terms]
    for search_index, kw in enumerate(search_terms):
        if search_index == len(original_terms) and fallback_terms:
            unique = {}
            for items in per_kw:
                for item_id, _url, item_duration in items:
                    unique.setdefault(item_id, item_duration)
            covered = sum(unique.values())
            enough = (
                bool(unique) and (
                    required_duration is None or covered >= float(required_duration)
                )
            )
            if enough:
                break
            print(
                "Original scene-matched stock search coverage is insufficient "
                f"({covered:.1f}s); trying narration-derived variants:",
                fallback_terms,
            )
        found = []
        rejected = 0
        if pix:
            try:
                r = requests.get(
                    "https://pixabay.com/api/videos/",
                    params={"key": pix, "q": kw[:90], "per_page": 12, "safesearch": "true"},
                    timeout=30,
                )
                r.raise_for_status()
                for hit in r.json().get("hits", []):
                    if not stock_tags_match(hit.get("tags", ""), kw, topic, scene_text=scene_text):
                        rejected += 1
                        continue
                    videos = hit.get("videos", {})
                    pick = videos.get("large") if videos.get("large", {}).get("url") else videos.get("medium")
                    if pick and pick.get("url"):
                        found.append((f"px{hit['id']}", pick["url"], float(hit.get("duration", 7))))
            except Exception as exc:
                print("Pixabay footage search failed:", kw, type(exc).__name__)
        # Search both providers even when Pixabay has some matches: one short clip
        # may not cover the full narration scene, while Pexels can add unique relevant
        # footage. The metadata relevance check below remains mandatory for both.
        if pex:
            try:
                # The renderer crops sources to the target aspect ratio, so restricting
                # Shorts to portrait search results needlessly excludes useful footage.
                r = requests.get(
                    "https://api.pexels.com/videos/search",
                    headers={"Authorization": pex},
                    params={"query": kw, "per_page": 8},
                    timeout=30,
                )
                r.raise_for_status()
                for video in r.json().get("videos", []):
                    metadata = " ".join(
                        str(video.get(field, ""))
                        for field in ("tags", "title", "description", "name")
                    )
                    if not stock_tags_match(metadata, kw, topic, scene_text=scene_text):
                        page_url = str(video.get("url", ""))
                        if page_url.startswith("https://www.pexels.com/video/"):
                            try:
                                page = requests.get(
                                    page_url,
                                    headers={"User-Agent": "Mozilla/5.0 ScaryAutopilot/1.0"},
                                    timeout=12,
                                )
                                if page.ok:
                                    source = page.text[:500000]
                                    meta_values = re.findall(
                                        r"""<meta[^>]+(?:name|property)=["'](?:og:title|og:description|description|keywords)["'][^>]+content=["']([^"']*)""",
                                        source,
                                        flags=re.IGNORECASE,
                                    )
                                    title_values = re.findall(
                                        r"<title[^>]*>(.*?)</title>",
                                        source,
                                        flags=re.IGNORECASE | re.DOTALL,
                                    )
                                    metadata += " " + html.unescape(" ".join(meta_values + title_values))
                            except Exception as exc:
                                print("Pexels clip metadata check unavailable:", type(exc).__name__)
                    if not stock_tags_match(metadata, kw, topic, scene_text=scene_text):
                        rejected += 1
                        continue
                    files = [
                        item for item in video.get("video_files", [])
                        if item.get("file_type") == "video/mp4" and item.get("width")
                    ]
                    if not files:
                        continue
                    suitable = [item for item in files if item["width"] >= W]
                    selected = min(suitable, key=lambda item: item["width"]) if suitable else max(
                        files, key=lambda item: item["width"]
                    )
                    found.append((
                        f"pe{video['id']}", selected["link"],
                        float(video.get("duration", 7)),
                    ))
            except Exception as exc:
                print("Pexels footage search failed:", kw, type(exc).__name__)

        if rejected and not found:
            print(
                f"Stock footage relevance check rejected {rejected} results "
                f"for scene search: {kw!r}"
            )
        per_kw.append(found[:8])

    candidates = [items[i] for i in range(4) for items in per_kw if i < len(items)]
    if not candidates:
        print("No stock footage passed the topic-tag relevance check.")
    return candidates


def fetch_clips(
    keywords, fmt, need, W, H, topic=None, used_ids=None,
    segment_prefix="seg", scene_text=None, return_audit=False,
):
    """Fetch unique scene-matched clips and optionally return source-level audit metadata."""
    max_clips = 12 if fmt == "short" else 36
    search_queries = stock_search_queries(keywords, topic=topic, scene_text=scene_text)
    order = find_candidates(
        keywords, fmt, W, topic=topic, scene_text=scene_text, required_duration=need
    )
    clips, clip_audit, seen, total = [], [], set(), 0.0
    used_ids = used_ids if used_ids is not None else set()
    for vid_id, link, vdur in order:
        if vid_id in seen or vid_id in used_ids or len(clips) >= max_clips or total >= need + 2:
            continue
        seen.add(vid_id)
        raw = WORK / f"raw_{vid_id}.mp4"
        # The prefix is supplied by build_video per narration scene. Without it,
        # every fetch_clips call would overwrite seg_00.mp4, seg_01.mp4, etc.
        seg = WORK / f"{segment_prefix}_{len(clips):02}.mp4"
        try:
            with requests.get(link, stream=True, timeout=90) as resp:
                resp.raise_for_status()
                with open(raw, "wb") as fh:
                    for chunk in resp.iter_content(1 << 20):
                        fh.write(chunk)
            duration = min(vdur, 7.0)
            run([
                "ffmpeg", "-y", "-i", raw.name, "-t", str(duration), "-an",
                "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                       f"fps=30,eq=brightness=-0.06:saturation=0.75,setsar=1",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
                "-pix_fmt", "yuv420p", seg.name,
            ])
            clips.append((seg.name, duration))
            clip_audit.append({
                "source_id": vid_id,
                "provider": (
                    "pixabay" if vid_id.startswith("px")
                    else "pexels" if vid_id.startswith("pe")
                    else "unknown"
                ),
                "file": seg.name,
                "duration_seconds": round(duration, 2),
                "search_keywords": list(keywords),
                "search_query_plan": list(search_queries),
            })
            total += duration
            # Exclude this provider clip from every later narration scene.
            used_ids.add(vid_id)
        except Exception as exc:
            print("Clip download or conversion failed:", type(exc).__name__)
        finally:
            raw.unlink(missing_ok=True)
    return (clips, clip_audit) if return_audit else clips


def build_video(fmt, meta, duration):
    W, H = (720, 1280) if fmt == "short" else (1280, 720)
    scenes = meta.get("visual_scenes") or []
    if not scenes:
        raise RuntimeError("No narration-matched visual scene plan; refusing generic filler footage.")
    word_counts = [max(1, len(scene["text"].split())) for scene in scenes]
    total_words = sum(word_counts)
    visual_entries = []
    audit = []
    # Keep the audit attached as it is built so a later scene failure preserves
    # the successfully matched earlier scenes in the failure review manifest.
    meta["visual_clip_audit"] = audit
    used_clip_ids = set()
    for scene_no, (scene, count) in enumerate(zip(scenes, word_counts), 1):
        scene_duration = duration * count / total_words
        previously_used = set(used_clip_ids)
        clips, clip_records = fetch_clips(
            scene["keywords"], fmt, scene_duration, W, H,
            topic=meta.get("topic"),
            used_ids=used_clip_ids,
            segment_prefix=f"scene_{scene_no:02}_clip",
            scene_text=scene["text"],
            return_audit=True,
        )
        if not clips:
            failure = (
                f"No unused stock footage passed the relevance check for narration scene {scene_no}: "
                f"{scene['keywords']}. Refusing repeated or unrelated filler footage."
            )
            audit.append({
                "scene": scene_no,
                "narration": str(scene.get("text", "")),
                "matched_clip_count": 0,
                "source_ids": [],
                "searches": list(scene["keywords"]),
                "expanded_search_query_plan": stock_search_queries(
                    scene["keywords"], topic=meta.get("topic"), scene_text=scene["text"]
                ),
                "clips": [],
                "required_coverage_seconds": round(scene_duration + 0.2, 2),
                "available_duration_seconds": 0.0,
                "status": "failed",
                "failure": failure,
            })
            raise RuntimeError(failure)
        required_coverage = scene_duration + 0.2
        available_duration = sum(clip_duration for _, clip_duration in clips)
        if available_duration + 1e-6 < required_coverage:
            failure = (
                f"Only {available_duration:.1f}s of unique, scene-matched footage is available "
                f"for narration scene {scene_no} ({scene_duration:.1f}s required). "
                "Refusing to loop or pad the scene with repeated clips."
            )
            audit.append({
                "scene": scene_no,
                "narration": str(scene.get("text", "")),
                "matched_clip_count": len(clips),
                "source_ids": sorted({
                    str(item.get("source_id")) for item in clip_records
                    if isinstance(item, dict) and item.get("source_id")
                }),
                "searches": list(scene["keywords"]),
                "clips": clip_records,
                "required_coverage_seconds": round(required_coverage, 2),
                "available_duration_seconds": round(available_duration, 2),
                "status": "failed",
                "failure": failure,
            })
            raise RuntimeError(failure)
        audit.append({
            "scene": scene_no,
            "narration": str(scene.get("text", "")),
            "matched_clip_count": len(clips),
            "source_ids": sorted({
                str(item.get("source_id")) for item in clip_records
                if isinstance(item, dict) and item.get("source_id")
            }) or sorted(used_clip_ids - previously_used),
            "searches": list(scene["keywords"]),
            "clips": clip_records,
            "required_coverage_seconds": round(required_coverage, 2),
            "available_duration_seconds": round(available_duration, 2),
            "status": "matched",
        })
        scene_entries, covered = [], 0.0
        for name, clip_duration in clips:
            if covered >= required_coverage:
                break
            scene_entries.append(f"file '{name}'")
            covered += clip_duration
        scene_list = WORK / f"scene_{scene_no:02}.txt"
        scene_list.write_text("\n".join(scene_entries), encoding="utf-8")
        scene_video = f"scene_{scene_no:02}.mp4"
        run([
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", scene_list.name,
            "-t", f"{scene_duration:.2f}", "-c", "copy", scene_video,
        ])
        visual_entries.append(f"file '{scene_video}'")

    meta["visual_clip_audit"] = audit
    (WORK / "list.txt").write_text("\n".join(visual_entries), encoding="utf-8")
    run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt",
        "-t", f"{duration + 0.5:.2f}", "-c", "copy", "visual.mp4",
    ])
    style = (
        "FontName=DejaVu Sans,Bold=1,FontSize=11,PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=90"
    ) if fmt == "short" else (
        "FontName=DejaVu Sans,Bold=1,FontSize=15,PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=18"
    )
    output = f"final_{fmt}.mp4"
    run([
        "ffmpeg", "-y", "-i", "visual.mp4", "-i", "voice.mp3",
        "-vf", f"subtitles=captions.srt:force_style='{style}'",
        "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "24", "-c:a", "aac", "-b:a", "160k",
        "-t", f"{duration + 0.5:.2f}", output,
    ])
    return WORK / output


def write_episode_review_manifest(
    meta, fmt, duration=None, video=None, failure=None, failed_stage=None
):
    """Persist a reviewable record for successful episodes and safe generation failures."""
    meta = meta if isinstance(meta, dict) else {}
    scenes = []
    for index, scene in enumerate(meta.get("visual_scenes", []), 1):
        scenes.append({
            "scene": index,
            "narration": str(scene.get("text", "")),
            "search_keywords": list(scene.get("keywords", [])),
        })
    video_path = Path(video) if video else None
    captions_path = WORK / "captions.srt"
    manifest = {
        "schema_version": 1,
        "outcome": (
            "generated" if video_path and not failure
            else "generation_failed" if failure
            else "review_pending"
        ),
        "format": fmt,
        "title": str(meta.get("title", "")),
        "topic": str(meta.get("topic", "")),
        "description": str(meta.get("description", "")),
        "tags": list(meta.get("tags", [])),
        "narration": str(meta.get("narration", "")),
        "sources": [
            {
                "title": str(source.get("title", "")),
                "url": str(source.get("url", "")),
                "supports": str(source.get("supports", "")),
            }
            for source in meta.get("sources", [])
            if isinstance(source, dict)
        ],
        "visual_keywords": list(meta.get("visual_keywords", [])),
        "visual_scenes": scenes,
        "visual_clip_audit": list(meta.get("visual_clip_audit", [])),
        "video_file": video_path.name if video_path else None,
        "captions_file": "captions.srt",
        "captions_available": captions_path.is_file(),
        "duration_seconds": round(float(duration), 2) if duration is not None else None,
        "failed_stage": str(failed_stage) if failed_stage else None,
        "failure": str(failure)[:900] if failure else None,
    }
    path = WORK / "episode_review.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- 5. publish
def hashtags(meta, fmt):
    tags = ["#future", "#technology", "#science", "#solutions"] + (["#shorts"] if fmt == "short" else [])
    return " ".join(tags)


def post_youtube(video, meta, fmt):
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload
    yt = build("youtube", "v3", credentials=yt_credentials(), cache_discovery=False)
    title = meta["title"][:88] + (" #Shorts" if fmt == "short" else "")
    body = {
        "snippet": {
            "title": title,
            "description": f"{meta['description']}\n\n{hashtags(meta, fmt)}\n\nSources:\n" + "\n".join(f"- {s.get('title', 'Source')}: {s.get('url', '')}" for s in meta.get('sources', []) if s.get('url')) + "\n\nAI-narrated investigative documentary.",
            "tags": [str(t)[:30] for t in meta["tags"]][:10],
            "categoryId": "24",
        },
        "status": {
            "privacyStatus": YT_PRIVACY,
            "selfDeclaredMadeForKids": False,
            "containsSyntheticMedia": True,  # honest AI disclosure
        },
    }
    req = yt.videos().insert(part="snippet,status", body=body,
                             media_body=MediaFileUpload(str(video), chunksize=-1, resumable=True))
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    return resp["id"]


def _fb_check(r):
    if not r.ok:
        raise RuntimeError(f"Facebook error {r.status_code}: {r.text[:500]}")
    return r.json()


def post_facebook(video, meta, fmt):
    page, token = env("FB_PAGE_ID"), env("FB_PAGE_TOKEN")
    g = f"https://graph.facebook.com/{env('META_GRAPH_VERSION', 'v24.0')}"
    source_lines = "\n".join(f"- {s.get('title', 'Source')}: {s.get('url', '')}" for s in meta.get('sources', []) if s.get('url'))
    desc = f"{meta['title']}\n\n{meta['description']}\n\n{hashtags(meta, fmt)}" + (f"\n\nSources:\n{source_lines}" if source_lines else "")
    if fmt == "short":  # Reel
        j = _fb_check(requests.post(f"{g}/{page}/video_reels",
                                    data={"upload_phase": "start", "access_token": token}, timeout=60))
        vid, up = j["video_id"], j["upload_url"]
        size = os.path.getsize(video)
        with open(video, "rb") as f:
            _fb_check(requests.post(up, headers={"Authorization": f"OAuth {token}",
                                                 "offset": "0", "file_size": str(size)},
                                    data=f, timeout=900))
        _fb_check(requests.post(f"{g}/{page}/video_reels",
                                data={"access_token": token, "video_id": vid, "upload_phase": "finish",
                                      "video_state": "PUBLISHED", "description": desc}, timeout=120))
        return vid
    with open(video, "rb") as f:  # normal video
        j = _fb_check(requests.post(f"{g}/{page}/videos",
                                    data={"access_token": token, "title": meta["title"], "description": desc},
                                    files={"source": f}, timeout=3000))
    return j.get("id")



def cloudinary_video_url(video):
    """Upload a rendered video to Cloudinary so Instagram can fetch it by public HTTPS URL."""
    cloud = env("CLOUDINARY_CLOUD_NAME")
    api_key = env("CLOUDINARY_API_KEY")
    api_secret = env("CLOUDINARY_API_SECRET")
    if not all((cloud, api_key, api_secret)):
        raise RuntimeError("Instagram requires CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, and CLOUDINARY_API_SECRET")
    timestamp = int(time.time())
    params = {"folder": "scary-autopilot", "timestamp": timestamp}
    signed = "&".join(f"{key}={params[key]}" for key in sorted(params)) + api_secret
    signature = hashlib.sha1(signed.encode("utf-8")).hexdigest()
    with open(video, "rb") as stream:
        response = requests.post(
            f"https://api.cloudinary.com/v1_1/{cloud}/video/upload",
            data={**params, "api_key": api_key, "signature": signature},
            files={"file": stream},
            timeout=1800,
        )
    if not response.ok:
        raise RuntimeError(f"Cloudinary video hosting failed {response.status_code}: {response.text[:500]}")
    secure_url = response.json().get("secure_url", "")
    if not secure_url.startswith("https://"):
        raise RuntimeError("Cloudinary did not return a public HTTPS video URL")
    return secure_url


def post_instagram_reel(video, meta, fmt):
    """Publish a Reel to a linked Instagram professional account via Meta Graph API."""
    ig_user_id, token = env("IG_USER_ID"), env("FB_PAGE_TOKEN")
    if not ig_user_id or not token:
        raise RuntimeError("Instagram requires IG_USER_ID and FB_PAGE_TOKEN")
    if fmt != "short":
        raise RuntimeError("Instagram Reels publishing expects the vertical short video format")
    video_url = cloudinary_video_url(video)
    graph = f"https://graph.facebook.com/{env('META_GRAPH_VERSION', 'v24.0')}"
    source_lines = "\n".join(
        f"- {item.get('title', 'Source')}: {item.get('url', '')}"
        for item in meta.get("sources", []) if item.get("url")
    )
    caption = f"{meta['title']}\n\n{meta['description']}\n\n{hashtags(meta, fmt)}"
    if source_lines:
        caption += f"\n\nSources:\n{source_lines}"
    caption = caption[:2200]

    created = _fb_check(requests.post(
        f"{graph}/{ig_user_id}/media",
        data={
            "media_type": "REELS",
            "video_url": video_url,
            "caption": caption,
            "share_to_feed": "true",
            "access_token": token,
        },
        timeout=180,
    ))
    container_id = created.get("id")
    if not container_id:
        raise RuntimeError("Instagram did not return a Reel container ID")

    # Meta processes the hosted video asynchronously. Publish only after FINISHED.
    for attempt in range(36):
        status = _fb_check(requests.get(
            f"{graph}/{container_id}",
            params={"fields": "status_code,status", "access_token": token},
            timeout=60,
        ))
        code = status.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram Reel processing {code}: {status.get('status', '')}")
        time.sleep(10)
    else:
        raise RuntimeError("Instagram Reel processing did not finish within six minutes")

    published = _fb_check(requests.post(
        f"{graph}/{ig_user_id}/media_publish",
        data={"creation_id": container_id, "access_token": token},
        timeout=180,
    ))
    media_id = published.get("id")
    if not media_id:
        raise RuntimeError("Instagram did not return a published media ID")
    return media_id


def post_tiktok_inbox(video, meta):
    """Upload a video to the creator's TikTok inbox; the creator completes publishing in TikTok.

    TikTok's video.upload scope is used intentionally: unattended direct publishing
    requires video.publish approval and an explicit creator-consent/export flow.
    """
    token = env("TIKTOK_ACCESS_TOKEN")
    if not token:
        raise RuntimeError("TIKTOK_ACCESS_TOKEN is not configured")
    size = os.path.getsize(video)
    if size <= 0:
        raise RuntimeError("TikTok upload file is empty")
    # TikTok requires a single whole-file upload below 5 MB. For larger
    # files, distribute bytes evenly across chunks (5–64 MB each).
    if size <= 64 * 1024 * 1024:
        chunks = 1
        chunk_size = size
    else:
        chunks = (size + (10 * 1024 * 1024) - 1) // (10 * 1024 * 1024)
        chunk_size = (size + chunks - 1) // chunks
    endpoint = "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}
    init = requests.post(endpoint, headers=headers, json={"source_info": {
        "source": "FILE_UPLOAD", "video_size": size,
        "chunk_size": chunk_size, "total_chunk_count": chunks,
    }}, timeout=60)
    if not init.ok:
        raise RuntimeError(f"TikTok init failed {init.status_code}: {init.text[:500]}")
    payload = init.json()
    err = payload.get("error", {})
    if err.get("code") not in (None, "", "ok"):
        raise RuntimeError(f"TikTok init rejected: {err.get('code')} {err.get('message', '')}")
    data = payload.get("data", {})
    upload_url, publish_id = data.get("upload_url"), data.get("publish_id")
    if not upload_url or not publish_id:
        raise RuntimeError("TikTok did not return upload_url and publish_id")
    with open(video, "rb") as stream:
        for index in range(chunks):
            start = index * chunk_size
            block = stream.read(chunk_size)
            end = start + len(block) - 1
            upload_headers = {
                "Content-Type": "video/mp4",
                "Content-Length": str(len(block)),
                "Content-Range": f"bytes {start}-{end}/{size}",
            }
            response = requests.put(upload_url, headers=upload_headers, data=block, timeout=900)
            if response.status_code not in (200, 201, 206):
                raise RuntimeError(f"TikTok chunk {index + 1}/{chunks} failed "
                                   f"{response.status_code}: {response.text[:400]}")
    return publish_id


def verify_youtube_upload(video_id):
    """Read the uploaded video back from YouTube and confirm its actual privacy status."""
    from googleapiclient.discovery import build
    yt = build("youtube", "v3", credentials=yt_credentials(), cache_discovery=False)
    items = yt.videos().list(part="status,snippet", id=video_id).execute().get("items", [])
    if not items or items[0].get("id") != video_id:
        raise RuntimeError("YouTube upload ID could not be independently read back.")
    privacy = items[0].get("status", {}).get("privacyStatus")
    if privacy != YT_PRIVACY:
        raise RuntimeError(
            f"YouTube privacy verification mismatch: expected {YT_PRIVACY!r}, got {privacy!r}."
        )
    return {"privacy_status": privacy, "title": items[0].get("snippet", {}).get("title", "")}


def verify_facebook_reel(video_id):
    """Read the Page video object back after the Reel publish operation."""
    token = env("FB_PAGE_TOKEN")
    graph = f"https://graph.facebook.com/{env('META_GRAPH_VERSION', 'v24.0')}"
    data = _fb_check(requests.get(
        f"{graph}/{video_id}",
        params={"fields": "id,permalink_url", "access_token": token},
        timeout=60,
    ))
    if str(data.get("id", "")) != str(video_id):
        raise RuntimeError("Facebook Reel ID could not be independently verified.")
    return {"permalink": data.get("permalink_url", "")}


def verify_instagram_reel(media_id):
    """Read the published Instagram media object back and confirm its video/Reel identity."""
    token = env("FB_PAGE_TOKEN")
    graph = f"https://graph.facebook.com/{env('META_GRAPH_VERSION', 'v24.0')}"
    data = _fb_check(requests.get(
        f"{graph}/{media_id}",
        params={
            "fields": "id,media_type,media_product_type,permalink,timestamp",
            "access_token": token,
        },
        timeout=60,
    ))
    if str(data.get("id", "")) != str(media_id):
        raise RuntimeError("Instagram media ID could not be independently verified.")
    if data.get("media_type") not in ("VIDEO", "REELS"):
        raise RuntimeError(
            f"Instagram media is not a video/Reel: {data.get('media_type')!r}."
        )
    product_type = data.get("media_product_type")
    if product_type and product_type != "REELS":
        raise RuntimeError(
            f"Instagram media product type is not REELS: {product_type!r}."
        )
    return {
        "media_type": data.get("media_type"),
        "media_product_type": product_type or "not returned by API",
        "permalink": data.get("permalink", ""),
    }


# TikTok inbox upload uses video.upload; the creator must finish publishing in TikTok.


# ---------------------------------------------------------------- 6. report
def expected_schedule_slots_today(now=None):
    """Return scheduled UTC slot times up to now for the 17-minute, 3-hour cadence."""
    current = now or NOW
    slots = []
    for hour in range(0, 24, 3):
        slot = current.replace(hour=hour, minute=SCHEDULE_MINUTE, second=0, microsecond=0)
        if slot <= current:
            slots.append(slot)
    return slots


def is_report_slot(now=None):
    """Match the configured report slot even when GitHub starts the run late."""
    current = now or NOW
    report_slot = current.replace(
        hour=REPORT_HOUR, minute=SCHEDULE_MINUTE, second=0, microsecond=0
    )
    if current < report_slot:
        report_slot -= dt.timedelta(days=1)
    elapsed = current - report_slot
    return dt.timedelta(0) <= elapsed < dt.timedelta(hours=3)


def daily_report(hist):
    runs_today = [
        run for run in hist.get("runs", [])
        if str(run.get("time", "")).startswith(TODAY)
        and run.get("github_event", "schedule") == "schedule"
    ]
    attempt_keys = {
        str(run.get("github_run_id") or run.get("run_id") or f"legacy:{index}:{run.get('time', '')}")
        for index, run in enumerate(runs_today)
    }
    attempts_recorded = len(attempt_keys)
    missed_slots = max(0, len(expected_schedule_slots_today()) - attempts_recorded)
    generated_today = [run for run in runs_today if run.get("generated")]
    short_count = sum(1 for run in generated_today if run.get("format") == "short")
    youtube_count = sum(
        1 for run in runs_today
        if run.get("platforms", {}).get("youtube", {}).get("status") == "verified_upload"
    )
    facebook_count = sum(
        1 for run in runs_today
        if run.get("platforms", {}).get("facebook", {}).get("status") == "verified_publish"
    )
    instagram_count = sum(
        1 for run in runs_today
        if run.get("platforms", {}).get("instagram", {}).get("status") == "verified_publish"
    )
    tiktok_count = sum(
        1 for run in runs_today
        if run.get("platforms", {}).get("tiktok", {}).get("status") == "inbox_uploaded"
    )
    failed_statuses = {
        "generation_failed", "preflight_failed", "workflow_failed_before_generation",
        "workflow_failed_during_generation", "workflow_failed_during_delivery",
        "workflow_completed_without_generation_record", "workflow_completed_without_terminal_status",
        "workflow_ended_without_generation_record",
    }
    cancelled_statuses = {
        "workflow_cancelled_before_generation", "workflow_cancelled_during_generation",
        "workflow_cancelled_during_delivery",
    }
    failed_runs = sum(1 for run in runs_today if run.get("status") in failed_statuses)
    cancelled_runs = sum(1 for run in runs_today if run.get("status") in cancelled_statuses)
    lines = [
        f"📊 Daily report {TODAY}",
        f"Scheduled attempts recorded: {attempts_recorded}; failures: {failed_runs}; "
        f"cancelled: {cancelled_runs}; missed slots (estimated): {missed_slots}",
        f"Videos generated: {len(generated_today)} ({short_count} short, "
        f"{len(generated_today) - short_count} long)",
        f"Verified platform deliveries: YouTube {youtube_count}; Facebook {facebook_count}; "
        f"Instagram {instagram_count}; TikTok inbox {tiktok_count}",
        "TikTok inbox deliveries are drafts awaiting creator publishing.",
    ]

    if env("YT_REFRESH_TOKEN"):
        try:
            from googleapiclient.discovery import build
            creds = yt_credentials()
            yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
            st = yt.channels().list(part="statistics", mine=True).execute()["items"][0]["statistics"]
            lines.append(f"\n▶️ YouTube: {st.get('subscriberCount', 'hidden')} subs, "
                         f"{st.get('viewCount', 0)} total views, {st.get('videoCount', 0)} videos")
            ids = [post["youtube_id"] for post in hist["posts"] if post.get("youtube_verified") and post.get("youtube_id")][-50:]
            if ids:
                items = yt.videos().list(part="snippet,statistics", id=",".join(ids)).execute()["items"]
                items.sort(key=lambda video: int(video["statistics"].get("viewCount", 0)), reverse=True)
                top = items[0]
                lines.append(f"Top video: {top['snippet']['title'][:55]} ({top['statistics'].get('viewCount', 0)} views)")
            ya = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)
            start = (NOW - dt.timedelta(days=7)).strftime("%Y-%m-%d")
            try:
                result = ya.reports().query(
                    ids="channel==MINE", startDate=start, endDate=TODAY,
                    metrics="views,subscribersGained,estimatedRevenue",
                ).execute()
                row = (result.get("rows") or [[0, 0, 0]])[0]
                lines.append(f"Last 7 days: {row[0]} views, +{row[1]} subs, $" + f"{row[2]:.2f} est. revenue")
            except Exception:
                lines.append("Revenue: not available yet (channel not monetized, or permission missing)")
        except Exception as exc:
            lines.append(f"YouTube report failed: {str(exc)[:150]}")

    if env("FB_PAGE_TOKEN"):
        try:
            graph = f"https://graph.facebook.com/{env('META_GRAPH_VERSION', 'v24.0')}"
            page, token = env("FB_PAGE_ID"), env("FB_PAGE_TOKEN")
            info = _fb_check(requests.get(
                f"{graph}/{page}",
                params={"fields": "fan_count,followers_count", "access_token": token},
                timeout=30,
            ))
            lines.append(f"\n📘 Facebook: {info.get('followers_count', info.get('fan_count', '?'))} followers")
            try:
                videos = _fb_check(requests.get(
                    f"{graph}/{page}/videos",
                    params={"fields": "views", "limit": 25, "access_token": token},
                    timeout=30,
                )).get("data", [])
                lines.append(f"Views on last {len(videos)} videos: {sum(video.get('views', 0) for video in videos)}")
            except Exception:
                lines.append("Video views: not available from Facebook right now")
            lines.append("Facebook earnings are not exposed to apps; check Meta Business Suite.")
        except Exception as exc:
            lines.append(f"Facebook report failed: {str(exc)[:150]}")

    if env("IG_USER_ID") and env("FB_PAGE_TOKEN") and publishing_enabled("ENABLE_INSTAGRAM_PUBLISH"):
        lines.append("\n📸 Instagram: Reels publishing configured")
    else:
        lines.append("\n📸 Instagram: not connected or publishing switch is off")

    if env("TIKTOK_ACCESS_TOKEN") and publishing_enabled("ENABLE_TIKTOK_UPLOAD"):
        lines.append("\n🎵 TikTok: inbox upload configured (creator completes publishing in the app)")
    else:
        lines.append("\n🎵 TikTok: not connected or upload switch is off")
    notify("\n".join(lines))


# ---------------------------------------------------------------- main
def pick_format():
    forced = env("FORCE_FORMAT").lower()
    if forced in ("short", "long"):
        return forced
    # Every 3-hour run produces a vertical short so all four destinations can receive it.
    return "short"


def main():
    hist = load_history()
    if env("REPORT_ONLY") == "true":
        daily_report(hist)
        return

    fmt = pick_format()
    topic = choose_topic(hist)
    run_record = {
        "time": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        **github_run_context(),
        "format": fmt,
        "topic": topic,
        "status": "started",
        "generated": False,
        "platforms": {},
    }
    hist.setdefault("runs", []).append(run_record)
    save_history(hist)

    meta = None
    duration = None
    video = None
    stage = "audience research"
    try:
        try:
            patterns = research(fmt, hist)
        except Exception as e:
            print("Research failed:", e)
            patterns = "(audience research unavailable; use established evidence, primary sources, balanced uncertainty, and an investigative documentary structure; do not invent events or claims)"

        stage = "script and evidence validation"
        meta = write_script(fmt, patterns, hist, topic=topic, include_visual_plan=False)

        stage = "scene planning"
        meta["visual_scenes"] = make_visual_plan(meta["narration"], topic=topic)
        run_record.update({
            "title": meta["title"],
            "source_count": len(meta.get("sources", [])),
            "visual_scene_count": len(meta.get("visual_scenes", [])),
        })
        save_history(hist)

        stage = "narration and captions"
        duration = make_voice_and_captions(fmt, meta["narration"])

        stage = "scene footage and rendering"
        video = build_video(fmt, meta, duration)
        review_manifest = write_episode_review_manifest(meta, fmt, duration, video)
        clip_audit = meta.get("visual_clip_audit", [])
        run_record.update({
            "generated": True,
            "status": "generated",
            "video_file": video.name,
            "review_manifest_file": review_manifest.name,
            "captions_file": "captions.srt",
            "duration_seconds": round(duration, 2),
            "visual_clip_count": sum(item.get("matched_clip_count", 0) for item in clip_audit),
            "visual_clip_audit": clip_audit,
        })
        save_history(hist)
    except Exception as exc:
        run_record.update({
            "status": "generation_failed",
            "failed_stage": stage,
            "error": str(exc)[:900],
        })
        # Preserve the script, sources, captions and partial scene audit even when
        # footage coverage or a later rendering step fails. This artifact is diagnostic,
        # not a generated video and is never eligible for publishing.
        try:
            review_manifest = write_episode_review_manifest(
                meta or {"topic": topic},
                fmt,
                duration,
                video,
                failure=str(exc)[:900],
                failed_stage=stage,
            )
            run_record["review_manifest_file"] = review_manifest.name
            captions_path = WORK / "captions.srt"
            if captions_path.is_file():
                run_record["captions_file"] = captions_path.name
            if isinstance(meta, dict):
                run_record["source_count"] = len(meta.get("sources", []))
                run_record["visual_scene_count"] = len(meta.get("visual_scenes", []))
                run_record["visual_clip_audit"] = list(meta.get("visual_clip_audit", []))
        except Exception as manifest_error:
            print("Failure review manifest could not be written:", type(manifest_error).__name__)
        save_history(hist)
        notify(f"❌ Video creation failed ({fmt}) at {stage}:\n{traceback.format_exc()[-1500:]}")
        if is_report_slot():
            try:
                daily_report(hist)
            except Exception as report_error:
                print("Daily report after generation failure could not be sent:", type(report_error).__name__)
        raise SystemExit(1)

    record = {
        "time": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "format": fmt,
        "title": meta["title"],
        "topic": meta["topic"],
    }
    msgs = []

    def platform_result(name, status, **details):
        run_record["platforms"][name] = {"status": status, **details}
        save_history(hist)

    yt_today = sum(1 for p in hist["posts"] if p.get("youtube_id") and p["time"][:10] == TODAY)
    if not publishing_enabled("ENABLE_YOUTUBE_UPLOAD"):
        platform_result("youtube", "skipped", reason="upload switch is off")
        msgs.append("▶️ YouTube skipped: upload switch is off")
    elif not all(env(k) for k in ("YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN")):
        platform_result("youtube", "blocked", reason="YouTube OAuth credentials are incomplete")
        msgs.append("▶️ YouTube blocked: OAuth credentials are incomplete")
    elif yt_today >= YT_DAILY_CAP:
        platform_result("youtube", "skipped", reason="daily upload cap reached")
        msgs.append("▶️ YouTube skipped: daily upload cap reached")
    else:
        try:
            video_id = post_youtube(video, meta, fmt)
            record["youtube_id"] = video_id
            try:
                verified = verify_youtube_upload(video_id)
                record["youtube_verified"] = True
                record["youtube_privacy"] = verified["privacy_status"]
                platform_result(
                    "youtube", "verified_upload", id=video_id,
                    privacy_status=verified["privacy_status"],
                )
                msgs.append(f"▶️ YouTube verified ({verified['privacy_status']}): https://youtu.be/{video_id}")
            except Exception as verify_error:
                platform_result("youtube", "uploaded_unverified", id=video_id,
                                error=str(verify_error)[:400])
                msgs.append(f"▶️ YouTube upload returned ID {video_id}, but read-back verification failed")
        except Exception as e:
            platform_result("youtube", "failed", error=str(e)[:500])
            notify(f"❌ YouTube upload failed: {str(e)[:700]}")

    if not publishing_enabled("ENABLE_FACEBOOK_PUBLISH"):
        platform_result("facebook", "skipped", reason="publishing switch is off")
        msgs.append("📘 Facebook skipped: publishing switch is off")
    elif not all(env(k) for k in ("FB_PAGE_ID", "FB_PAGE_TOKEN")):
        platform_result("facebook", "blocked", reason="Page ID or Page token is missing")
        msgs.append("📘 Facebook blocked: Page credentials are incomplete")
    else:
        try:
            video_id = post_facebook(video, meta, fmt)
            record["facebook_id"] = video_id
            try:
                verified = verify_facebook_reel(video_id)
                record["facebook_verified"] = True
                record["facebook_permalink"] = verified.get("permalink", "")
                platform_result("facebook", "verified_publish", id=video_id,
                                permalink=verified.get("permalink", ""))
                msgs.append(f"📘 Facebook Reel verified ({video_id})")
            except Exception as verify_error:
                platform_result("facebook", "published_unverified", id=video_id,
                                error=str(verify_error)[:400])
                msgs.append(f"📘 Facebook returned ID {video_id}, but read-back verification failed")
        except Exception as e:
            platform_result("facebook", "failed", error=str(e)[:500])
            notify(f"❌ Facebook post failed: {str(e)[:700]}")

    if not publishing_enabled("ENABLE_INSTAGRAM_PUBLISH"):
        platform_result("instagram", "skipped", reason="publishing switch is off")
        msgs.append("📸 Instagram skipped: publishing switch is off")
    elif fmt != "short":
        platform_result("instagram", "skipped", reason="Reels require the vertical short format")
        msgs.append("📸 Instagram skipped: Reels require the vertical short format")
    elif not all(env(k) for k in (
        "IG_USER_ID", "FB_PAGE_TOKEN", "CLOUDINARY_CLOUD_NAME",
        "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET",
    )):
        platform_result("instagram", "blocked", reason="Meta or Cloudinary configuration is incomplete")
        msgs.append("📸 Instagram blocked: Meta or Cloudinary configuration is incomplete")
    else:
        try:
            media_id = post_instagram_reel(video, meta, fmt)
            record["instagram_id"] = media_id
            try:
                verified = verify_instagram_reel(media_id)
                record["instagram_verified"] = True
                record["instagram_permalink"] = verified.get("permalink", "")
                platform_result(
                    "instagram", "verified_publish", id=media_id,
                    media_type=verified.get("media_type"),
                    media_product_type=verified.get("media_product_type"),
                    permalink=verified.get("permalink", ""),
                )
                msgs.append(f"📸 Instagram Reel verified ({media_id})")
            except Exception as verify_error:
                platform_result("instagram", "published_unverified", id=media_id,
                                error=str(verify_error)[:400])
                msgs.append(f"📸 Instagram returned ID {media_id}, but read-back verification failed")
        except Exception as e:
            platform_result("instagram", "failed", error=str(e)[:500])
            notify(f"❌ Instagram Reel publish failed: {str(e)[:700]}")

    if not publishing_enabled("ENABLE_TIKTOK_UPLOAD"):
        platform_result("tiktok", "skipped", reason="inbox upload switch is off")
        msgs.append("🎵 TikTok skipped: inbox upload switch is off")
    elif fmt != "short":
        platform_result("tiktok", "skipped", reason="only vertical short videos are sent to the inbox")
        msgs.append("🎵 TikTok skipped: only short-format videos are sent to the inbox")
    elif not env("TIKTOK_ACCESS_TOKEN"):
        platform_result("tiktok", "blocked", reason="TikTok access token is missing")
        msgs.append("🎵 TikTok blocked: access token is missing")
    else:
        try:
            publish_id = post_tiktok_inbox(video, meta)
            record["tiktok_inbox_id"] = publish_id
            platform_result(
                "tiktok", "inbox_uploaded", id=publish_id,
                note="Draft delivered to the TikTok inbox; creator must review and publish.",
            )
            msgs.append("🎵 TikTok inbox upload confirmed; creator must finish publishing in the app")
        except Exception as e:
            platform_result("tiktok", "failed", error=str(e)[:500])
            notify(f"❌ TikTok inbox upload failed: {str(e)[:700]}")

    if has_confirmed_delivery(run_record["platforms"]):
        hist["posts"].append(record)
    run_record["status"] = delivery_completion_status(run_record["platforms"])
    run_record["completed_at"] = dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    save_history(hist)
    notify(f"✅ New {fmt} documentary: {meta['title']}\n" + "\n".join(msgs))

    if is_report_slot():
        daily_report(hist)


if __name__ == "__main__":
    main()