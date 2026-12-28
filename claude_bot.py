#!/usr/bin/env python3
"""
Zero-dependency Metaculus FutureEval CLI helper for Claude Cloud Routines.

Uses Python 3.10+ standard library only so it runs instantly (~0.2s) in any
GitHub Actions runner or Claude Cloud VM without `uv sync` or third-party deps.

Subcommands:
  discover  List active FutureEval / MiniBench tournaments.
  check     Fast 0-token watcher check for open unforecasted questions.
  fetch     Fetch full open unforecasted question details (+ optional AskNews).
  validate  Strictly validate a predictions JSON file & build Metaculus CDFs.
  wait      Wait until a question folder needs the next step, and say which.
  combine   Merge the independent forecasts of one question folder.
  finish    Apply the review to a question folder and submit its forecast.
  submit    Validate and submit forecasts + private reasoning comments.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

METACULUS_BASE_URL = os.getenv(
    "METACULUS_API_BASE_URL", "https://www.metaculus.com/api"
).rstrip("/")
ASKNEWS_SEARCH_URL = "https://api.asknews.app/v1/news/search"
USER_AGENT = "metac-claude-bot/1.0"

_PLACEHOLDER_VALUES = {
    "1234567890",
    "REPLACE_ME",
    "your-token-here",
    "your-api-key-here",
}

DEFAULT_CDF_SIZE = 201
DEFAULT_INBOUND_OUTCOME_COUNT = DEFAULT_CDF_SIZE - 1
MAX_NUMERIC_PMF_VALUE = 0.2
MAX_LISTED_OUTCOMES = 60  # Discrete questions up to this size list every outcome

# Independent forecasters per question. A season shares $50,000, a MiniBench round $1,000.
SEASON_FORECASTERS = 3
MINIBENCH_FORECASTERS = 1

# How long the hourly run waits for agents before it goes on without them
FORECAST_PATIENCE_MINUTES = 8  # after the question's latest forecast came in
REVIEW_PATIENCE_MINUTES = 10  # after the forecasts were combined
SKIP_REVIEW_MINUTES_LEFT = 20  # no review when the question closes sooner than this
SETTLE_SECONDS = 30  # agents check, and may fix, their file right after writing it


# ---------------------------------------------------------------------------
# Environment & HTTP helpers
# ---------------------------------------------------------------------------


def load_local_dotenv(path: Path | None = None) -> None:
    """Minimal stdlib .env loader (only sets keys not already in os.environ)."""
    env_path = path or (Path(__file__).resolve().parent / ".env")
    if not env_path.is_file():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


def _real_env(name: str) -> str | None:
    val = os.getenv(name)
    if not val:
        return None
    val = val.strip()
    if not val or val in _PLACEHOLDER_VALUES:
        return None
    return val


def get_metaculus_headers(require_auth: bool = True) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Accept-Language": "en",
        "User-Agent": USER_AGENT,
    }
    token = _real_env("METACULUS_TOKEN")
    truthy = ("1", "true", "yes")
    # In a Claude cloud session the token comes from a network secret that the
    # egress proxy adds to www.metaculus.com requests, so no header is sent here.
    # verify_metaculus_auth() (run by fetch) confirms the secret really is attached.
    proxy_auth = (
        os.getenv("METACULUS_PROXY_AUTH", "").strip().lower() in truthy
        or os.getenv("CLAUDE_CODE_REMOTE", "").strip().lower() in truthy
    )
    if token:
        headers["Authorization"] = f"Token {token}"
    elif proxy_auth:
        # Anthropic Cloud Network Secrets proxy injects auth header outbound.
        pass
    elif require_auth:
        raise RuntimeError(
            "METACULUS_TOKEN is not set. Set METACULUS_TOKEN in your environment "
            "(or set METACULUS_PROXY_AUTH=1 when using a cloud network secret proxy)."
        )
    return headers


def http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: Any | None = None,
    timeout: int = 30,
    max_retries: int = 4,
) -> Any:
    data: bytes | None = None
    req_headers = dict(headers)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    last_err: Exception | None = None
    for attempt in range(max_retries):
        req = urllib.request.Request(
            url, data=data, headers=req_headers, method=method.upper()
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as err:
            body = ""
            try:
                body = err.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            if err.code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                retry_after = err.headers.get("Retry-After") if err.headers else None
                wait = (
                    float(retry_after)
                    if retry_after and retry_after.replace(".", "", 1).isdigit()
                    else min(30.0, 2.0 * (2**attempt))
                )
                time.sleep(wait)
                last_err = RuntimeError(f"HTTP {err.code} on {method} {url}: {body}")
                continue
            raise RuntimeError(f"HTTP {err.code} on {method} {url}: {body}") from err
        except (urllib.error.URLError, TimeoutError) as err:
            last_err = err
            if attempt < max_retries - 1:
                time.sleep(min(20.0, 2.0 * (2**attempt)))
                continue
            raise RuntimeError(f"Network error on {method} {url}: {err}") from err
    raise RuntimeError(f"Request failed after {max_retries} attempts: {last_err}")


def parse_iso_utc(ts: str | int | float | None) -> datetime | None:
    if ts is None or ts == "":
        return None
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(float(ts), tz=timezone.utc)
    s = str(ts).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        s = s + "T00:00:00+00:00"
    elif s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # Normalize arbitrary fractional-second lengths (e.g. .1, .12345) for Python 3.10 compatibility
    s = re.sub(
        r"\.(\d+)(?=[+-]\d{2}:?\d{2}$|$)",
        lambda m: "." + (m.group(1) + "000000")[:6],
        s,
    )
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Tournament Discovery & Question Fetching
# ---------------------------------------------------------------------------


def expected_season_slugs(now_utc: datetime) -> list[str]:
    """Slugs of the FutureEval seasons whose questions could be open around `now_utc`.

    A season can be missing from /projects/tournaments/ until it opens (Spring 2027
    was), although its slug already works. Ranges overlap on purpose: a season that
    does not exist yet is simply skipped.
    """
    y, m = now_utc.year, now_utc.month
    slugs: list[str] = []
    if m == 1:
        slugs.append(f"fall-futureeval-{y - 1}")
    if m <= 6:
        slugs.append(f"spring-futureeval-{y}")
    if 5 <= m <= 10:
        slugs.append(f"summer-futureeval-{y}")
    if m >= 9:
        slugs.append(f"fall-futureeval-{y}")
    if m == 12:
        slugs.append(f"spring-futureeval-{y + 1}")
    return slugs


def _find_unlisted_seasons(
    now_utc: datetime, listed: set[str], headers: dict[str, str]
) -> list[str]:
    """Look up expected seasons that the tournament list does not show."""
    found: list[str] = []
    for slug in expected_season_slugs(now_utc):
        if slug in listed:
            continue
        try:
            info = http_json(
                "GET",
                f"{METACULUS_BASE_URL}/projects/tournaments/{slug}/",
                headers=headers,
                timeout=20,
                max_retries=2,
            )
        except Exception as exc:
            if "HTTP 404" in str(exc):
                continue  # Not created yet
            # Unsure: keep it. fetch skips a tournament that Metaculus rejects.
            print(f"[warn] Could not look up season {slug} ({exc}).", file=sys.stderr)
            found.append(slug)
            continue
        close_dt = parse_iso_utc((info or {}).get("close_date"))
        if close_dt is None or close_dt >= now_utc - timedelta(days=7):
            found.append(slug)
    return found


def discover_tournaments(
    mode: str = "tournament",
    explicit: list[str] | None = None,
    now_utc: datetime | None = None,
) -> list[str]:
    if explicit:
        return [str(t).strip() for t in explicit if str(t).strip()]

    env_override = _real_env("METACULUS_TOURNAMENTS")
    if env_override and mode == "tournament":
        return [t.strip() for t in env_override.split(",") if t.strip()]

    if mode == "test_questions":
        return ["bot-testing-area"]

    now = now_utc or datetime.now(timezone.utc)
    found: list[str] = []
    listed: set[str] = set()
    headers = get_metaculus_headers(require_auth=False)

    try:
        data = http_json(
            "GET",
            f"{METACULUS_BASE_URL}/projects/tournaments/?limit=100",
            headers=headers,
            timeout=20,
            max_retries=2,
        )
        items = data if isinstance(data, list) else data.get("results", [])
        candidates: list[tuple[str, str]] = []
        for p in items:
            name = str(p.get("name") or "")
            slug = str(p.get("slug") or "")
            pid = p.get("id")
            if slug:
                listed.add(slug)
            if "futureeval bot tournament" not in name.lower():
                continue
            close_dt = parse_iso_utc(p.get("close_date"))
            # Include active or recently-closing seasonal FutureEval bot tournaments
            if close_dt is None or close_dt >= (now - timedelta(days=7)):
                ident = slug or (str(pid) if pid is not None else "")
                if ident:
                    start_key = str(p.get("start_date") or "")
                    candidates.append((start_key, ident))
        # Newest season first
        candidates.sort(key=lambda x: x[0], reverse=True)
        for _, ident in candidates:
            if ident not in found:
                found.append(ident)
    except Exception as exc:
        print(
            f"[warn] Auto-discovery of tournaments failed ({exc}); using season names.",
            file=sys.stderr,
        )

    for slug in _find_unlisted_seasons(now, listed, headers):
        if slug not in found:
            found.append(slug)

    if "minibench" not in found:
        found.append("minibench")
    return found


def is_already_forecasted(
    q_json: dict[str, Any], now_utc: datetime | None = None
) -> bool:
    my_fc = q_json.get("my_forecasts")
    if not isinstance(my_fc, dict):
        return False
    latest = my_fc.get("latest")
    if not isinstance(latest, dict):
        return False
    end_time = latest.get("end_time")
    if end_time is None:
        return True
    now = now_utc or datetime.now(timezone.utc)
    try:
        end_dt = parse_iso_utc(end_time)
    except Exception:
        # Fail closed (assume still active) if Metaculus returns an unexpected timestamp format
        return True
    if end_dt is None:
        return True
    return end_dt > now


def _normalize_question_record(
    post_json: dict[str, Any],
    q_json: dict[str, Any],
    tournament: str,
    *,
    group_label: str | None = None,
    conditional_meta: dict[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any] | None:
    q_type = q_json.get("type")
    if q_type not in ("binary", "multiple_choice", "numeric", "discrete", "date"):
        return None
    status = q_json.get("status") or post_json.get("status")
    if status and status != "open":
        return None

    scaling = q_json.get("scaling") or {}
    open_lower = q_json.get("open_lower_bound")
    if open_lower is None:
        open_lower = scaling.get("open_lower_bound")
    open_upper = q_json.get("open_upper_bound")
    if open_upper is None:
        open_upper = scaling.get("open_upper_bound")

    inbound_count = scaling.get("inbound_outcome_count")
    cdf_size = (
        int(inbound_count) + 1
        if inbound_count is not None
        else (DEFAULT_CDF_SIZE if q_type in ("numeric", "discrete", "date") else None)
    )

    post_id = post_json.get("id")
    question_id = q_json.get("id")
    if post_id is None or question_id is None:
        return None

    title = q_json.get("title") or post_json.get("title") or ""
    if group_label:
        full_title = f"{post_json.get('title', title)} — [{group_label}]"
    else:
        full_title = title

    close_raw = q_json.get("scheduled_close_time") or post_json.get(
        "scheduled_close_time"
    )
    resolve_raw = q_json.get("scheduled_resolve_time") or post_json.get(
        "scheduled_resolve_time"
    )
    open_raw = q_json.get("open_time") or post_json.get("open_time")

    record: dict[str, Any] = {
        "question_id": int(question_id),
        "post_id": int(post_id),
        "url": f"https://www.metaculus.com/questions/{post_id}/",
        "tournament": str(tournament),
        "type": q_type,
        "title": full_title,
        "group_label": group_label,
        "already_forecasted": is_already_forecasted(q_json, now_utc=now_utc),
        "open_time": open_raw,
        "close_time": close_raw,
        "scheduled_resolve_time": resolve_raw,
        "background": q_json.get("description") or "",
        "resolution_criteria": q_json.get("resolution_criteria") or "",
        "fine_print": q_json.get("fine_print") or "",
    }

    if q_type == "multiple_choice":
        record["options"] = list(q_json.get("options") or [])
    elif q_type in ("numeric", "discrete", "date"):
        range_min = scaling.get("range_min")
        range_max = scaling.get("range_max")
        nominal_min = scaling.get("nominal_min")
        nominal_max = scaling.get("nominal_max")
        zero_point = scaling.get("zero_point")
        record["unit"] = q_json.get("unit") or ""
        record["lower_bound"] = float(range_min) if range_min is not None else None
        record["upper_bound"] = float(range_max) if range_max is not None else None
        record["nominal_lower_bound"] = (
            float(nominal_min) if nominal_min is not None else record["lower_bound"]
        )
        record["nominal_upper_bound"] = (
            float(nominal_max) if nominal_max is not None else record["upper_bound"]
        )
        record["open_lower_bound"] = bool(open_lower)
        record["open_upper_bound"] = bool(open_upper)
        record["zero_point"] = float(zero_point) if zero_point is not None else None
        record["cdf_size"] = cdf_size
        if q_type == "discrete" and None not in (range_min, range_max):
            values = discrete_outcomes(record)
            record["outcome_step"] = _tidy((float(range_max) - float(range_min)) / len(values))
            if len(values) <= MAX_LISTED_OUTCOMES:
                record["outcomes"] = values
        if q_type == "date" and record["lower_bound"] is not None and record["upper_bound"] is not None:
            record["lower_bound_iso"] = datetime.fromtimestamp(
                record["lower_bound"], tz=timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            record["upper_bound_iso"] = datetime.fromtimestamp(
                record["upper_bound"], tz=timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ")

    if conditional_meta:
        record["conditional"] = conditional_meta

    return record


def unpack_post_to_questions(
    post_json: dict[str, Any],
    tournament: str,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    if "notebook" in post_json and post_json.get("notebook"):
        return []

    out: list[dict[str, Any]] = []
    if post_json.get("group_of_questions"):
        group = post_json["group_of_questions"]
        for sq in group.get("questions") or []:
            merged = dict(sq)
            merged.setdefault("description", group.get("description") or "")
            merged.setdefault(
                "resolution_criteria", group.get("resolution_criteria") or ""
            )
            merged.setdefault("fine_print", group.get("fine_print") or "")
            rec = _normalize_question_record(
                post_json,
                merged,
                tournament,
                group_label=sq.get("label") or None,
                now_utc=now_utc,
            )
            if rec:
                out.append(rec)
    elif post_json.get("conditional"):
        cond = post_json["conditional"]
        parent = cond.get("condition") or {}
        child = cond.get("condition_child") or {}
        for role, key in (("yes", "question_yes"), ("no", "question_no")):
            subq = cond.get(key)
            if not isinstance(subq, dict):
                continue
            merged = dict(subq)
            if not merged.get("description"):
                merged["description"] = child.get("description") or ""
            if not merged.get("resolution_criteria"):
                merged["resolution_criteria"] = child.get("resolution_criteria") or ""
            if not merged.get("fine_print"):
                merged["fine_print"] = child.get("fine_print") or ""
            meta = {
                "branch": role,
                "parent_title": parent.get("title") or "",
                "parent_resolution_criteria": parent.get("resolution_criteria") or "",
                "child_title": child.get("title") or "",
                "instruction": (
                    f"Forecast ONLY the CHILD outcome assuming the PARENT resolves {role.upper()}."
                ),
            }
            rec = _normalize_question_record(
                post_json,
                merged,
                tournament,
                conditional_meta=meta,
                now_utc=now_utc,
            )
            if rec:
                out.append(rec)
    elif post_json.get("question"):
        rec = _normalize_question_record(
            post_json, post_json["question"], tournament, now_utc=now_utc
        )
        if rec:
            out.append(rec)
    return out


def fetch_open_questions(
    tournaments: list[str],
    *,
    include_forecasted: bool = False,
    min_minutes_left: float = 5.0,
    question_ids: set[int] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    headers = get_metaculus_headers(require_auth=True)
    now = datetime.now(timezone.utc)
    seen_qids: set[int] = set()
    questions: list[dict[str, Any]] = []
    failures: list[str] = []

    def read_tournament(tid: str) -> None:
        params = urllib.parse.urlencode(
            {"tournaments": tid, "statuses": "open", "limit": 100}
        )
        next_url: str | None = f"{METACULUS_BASE_URL}/posts/?{params}"
        pages = 0
        while next_url and pages < 10:
            if pages > 0:
                time.sleep(1.5)
            data = http_json("GET", next_url, headers=headers)
            results = data.get("results") or []
            if not results:
                break  # Metaculus sends a "next" link even after the last page
            for post in results:
                candidates: list[dict[str, Any]] = []
                for rec in unpack_post_to_questions(post, tid, now_utc=now):
                    qid = rec["question_id"]
                    if qid in seen_qids:
                        continue
                    if question_ids and qid not in question_ids:
                        continue
                    close_dt = parse_iso_utc(rec.get("close_time"))
                    if close_dt is not None:
                        mins_left = (close_dt - now).total_seconds() / 60.0
                        rec["minutes_until_close"] = round(mins_left, 1)
                        if mins_left < min_minutes_left:
                            continue
                    candidates.append(rec)
                if not candidates:
                    continue
                if not include_forecasted:
                    # The list endpoint omits my_forecasts, so every question would
                    # look unforecasted. Only the post detail endpoint carries it.
                    time.sleep(0.5)
                    try:
                        detail = http_json(
                            "GET",
                            f"{METACULUS_BASE_URL}/posts/{post['id']}/",
                            headers=headers,
                        )
                    except Exception as exc:
                        # Keep the question: submit checks again before posting.
                        print(
                            f"[warn] Could not read post {post['id']} ({exc}); keeping it.",
                            file=sys.stderr,
                        )
                        detail = {}
                    forecasted = {
                        r["question_id"]
                        for r in unpack_post_to_questions(detail, tid, now_utc=now)
                        if r["already_forecasted"]
                    }
                    for rec in candidates:
                        rec["already_forecasted"] = rec["question_id"] in forecasted
                    candidates = [
                        r for r in candidates if r["question_id"] not in forecasted
                    ]
                for rec in candidates:
                    seen_qids.add(rec["question_id"])
                    questions.append(rec)
            next_url = data.get("next")
            pages += 1

    for idx, tid in enumerate(tournaments):
        if idx > 0:
            time.sleep(1.5)
        try:
            read_tournament(tid)
        except Exception as exc:
            failures.append(f"{tid}: {exc}")
            print(f"[warn] Could not read tournament {tid} ({exc}).", file=sys.stderr)
    if failures and len(failures) == len(tournaments):
        raise RuntimeError("No tournament could be read: " + " | ".join(failures))

    # Forecast soonest-closing questions first!
    questions.sort(
        key=lambda q: (
            q.get("minutes_until_close")
            if q.get("minutes_until_close") is not None
            else 1e9,
            q["question_id"],
        )
    )
    if limit is not None and limit > 0:
        questions = questions[:limit]
    return questions


def fetch_asknews_summary(query: str, max_articles: int = 6) -> str | None:
    """Optional AskNews enrichment using stdlib HTTPS. Returns None on any error."""
    api_key = _real_env("ASKNEWS_API_KEY")
    if not api_key:
        return None
    params = urllib.parse.urlencode(
        {
            "query": query[:300],
            "n_articles": max_articles,
            "return_type": "dicts",
            "strategy": "latest news",
        }
    )
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    try:
        data = http_json(
            "GET",
            f"{ASKNEWS_SEARCH_URL}?{params}",
            headers=headers,
            timeout=20,
            max_retries=1,
        )
        articles = data.get("as_dicts") or []
        if not articles:
            return None
        lines: list[str] = []
        for art in articles[:max_articles]:
            title = art.get("eng_title") or art.get("title") or ""
            pub = str(art.get("pub_date") or "")[:10]
            summary = art.get("summary") or ""
            src = art.get("source_id") or ""
            lines.append(f"- [{pub}] ({src}) {title}: {summary[:400]}")
        return "\n".join(lines)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Pure-Stdlib Metaculus CDF Construction (exact parity with forecasting-tools)
# ---------------------------------------------------------------------------


def _get_max_pmf_value(cdf_size: int, include_wiggle_room: bool = True) -> float:
    inbound_outcome_count = cdf_size - 1
    normal_cap = MAX_NUMERIC_PMF_VALUE * (
        DEFAULT_INBOUND_OUTCOME_COUNT / inbound_outcome_count
    )
    return normal_cap * 0.95 if include_wiggle_room else normal_cap


def _nominal_to_cdf_location(
    nominal_value: float,
    lower_bound: float,
    upper_bound: float,
    zero_point: float | None,
) -> float:
    if zero_point is not None:
        deriv_ratio = (upper_bound - zero_point) / (lower_bound - zero_point)
        if nominal_value == zero_point:
            nominal_value += 1e-10
        inner = (nominal_value - lower_bound) * (deriv_ratio - 1.0) + (
            upper_bound - lower_bound
        )
        if inner <= 0:
            raise ValueError(
                f"Log-scaled value {nominal_value} is at or below zero_point {zero_point}"
            )
        return (math.log(inner) - math.log(upper_bound - lower_bound)) / math.log(
            deriv_ratio
        )
    return (nominal_value - lower_bound) / (upper_bound - lower_bound)


def _standardize_cdf(
    cdf: list[float], open_lower_bound: bool, open_upper_bound: bool
) -> list[float]:
    n = len(cdf)
    scale_lower_to = 0.0 if open_lower_bound else cdf[0]
    scale_upper_to = 1.0 if open_upper_bound else cdf[-1]
    rescaled_inbound_mass = scale_upper_to - scale_lower_to
    if rescaled_inbound_mass <= 0:
        raise ValueError(
            "Invalid CDF inbound mass (<= 0). Ensure percentiles span inside the question bounds."
        )

    out = []
    for i, val in enumerate(cdf):
        loc = i / (n - 1)
        rescaled_f = (val - scale_lower_to) / rescaled_inbound_mass
        if open_lower_bound and open_upper_bound:
            out.append(0.988 * rescaled_f + 0.01 * loc + 0.001)
        elif open_lower_bound:
            out.append(0.989 * rescaled_f + 0.01 * loc + 0.001)
        elif open_upper_bound:
            out.append(0.989 * rescaled_f + 0.01 * loc)
        else:
            out.append(0.99 * rescaled_f + 0.01 * loc)

    # Convert to PMF (prepend 0, append 1 -> length n+1)
    pmf = [out[0]]
    for i in range(1, n):
        pmf.append(out[i] - out[i - 1])
    pmf.append(1.0 - out[-1])

    cap = _get_max_pmf_value(n, include_wiggle_room=True)

    def cap_pmf(scale: float) -> list[float]:
        return (
            [pmf[0]]
            + [min(cap, scale * x) for x in pmf[1:-1]]
            + [pmf[-1]]
        )

    lo = hi = scale = 1.0
    expansions = 0
    while sum(cap_pmf(hi)) < 1.0:
        if expansions >= 100:
            raise ValueError(
                "Could not standardize CDF: no scale makes capped PMF sum to 1."
            )
        hi *= 1.2
        expansions += 1

    for _ in range(100):
        scale = 0.5 * (lo + hi)
        s = sum(cap_pmf(scale))
        if s < 1.0:
            lo = scale
        else:
            hi = scale
        if s == 1.0 or (hi - lo) < 2e-5:
            break

    pmf = cap_pmf(scale)
    mid_sum = sum(pmf[1:-1])
    if mid_sum <= 0:
        raise ValueError("Invalid CDF interior PMF sum (<= 0).")
    factor = (out[-1] - out[0]) / mid_sum
    for i in range(1, n):
        pmf[i] *= factor

    # Back to CDF space (cumsum excluding final appended tail)
    result: list[float] = []
    running = 0.0
    for i in range(n):
        running += pmf[i]
        result.append(round(running, 10))

    # Enforce exact closed boundaries & strict monotonicity sanity
    if not open_lower_bound:
        result[0] = 0.0
    if not open_upper_bound:
        result[-1] = 1.0
    return result


def build_standardized_cdf(
    percentiles: list[tuple[float, float]],
    *,
    lower_bound: float,
    upper_bound: float,
    open_lower_bound: bool,
    open_upper_bound: bool,
    zero_point: float | None = None,
    cdf_size: int = DEFAULT_CDF_SIZE,
) -> list[float]:
    """
    Build a standardized Metaculus continuous/discrete CDF from (p, value) pairs
    where p is in (0, 1) (e.g. 0.1, 0.2, ..., 0.9).
    Matches `forecasting_tools.NumericDistribution.get_cdf()`.
    """
    if len(percentiles) < 2:
        raise ValueError("At least 2 percentiles are required.")

    pts = sorted([(float(p), float(v)) for p, v in percentiles], key=lambda x: x[0])

    # Basic validation
    for i, (p, v) in enumerate(pts):
        if math.isnan(p) or math.isnan(v) or math.isinf(p) or math.isinf(v):
            raise ValueError(f"NaN/Inf percentile at index {i}: ({p}, {v})")
        if not (0.0 <= p <= 1.0):
            raise ValueError(f"Percentile {p} must be in [0, 1].")
        if zero_point is not None and v < zero_point:
            raise ValueError(
                f"Percentile value {v} is below log zero_point {zero_point}."
            )
    if zero_point is not None and lower_bound <= zero_point:
        raise ValueError(
            f"lower_bound {lower_bound} must be > zero_point {zero_point}."
        )

    for i in range(len(pts) - 1):
        if pts[i][0] >= pts[i + 1][0]:
            raise ValueError("Percentiles must be strictly increasing.")
        if pts[i][1] > pts[i + 1][1]:
            raise ValueError(
                f"Percentile values must be non-decreasing: {pts[i]} followed by {pts[i+1]}."
            )
        if abs(pts[i + 1][0] - pts[i][0]) < 5e-5:
            raise ValueError("Adjacent percentiles are too close (< 5e-5).")

    # Range sanity (matches forecasting_tools._check_too_far_from_bounds)
    span = upper_bound - lower_bound
    if span <= 0:
        raise ValueError(f"Invalid bounds: lower={lower_bound}, upper={upper_bound}")
    wiggle = span * 0.25
    if not any(lower_bound - wiggle <= v <= upper_bound + wiggle for _, v in pts):
        raise ValueError(
            f"No percentiles are within question bounds [{lower_bound}, {upper_bound}] +/- 25%. "
            "Check units carefully!"
        )
    buf = span * 2.0
    far = [(p, v) for p, v in pts if v < lower_bound - buf or v > upper_bound + buf]
    if far:
        raise ValueError(
            f"Percentiles {far} far exceed bounds [{lower_bound}, {upper_bound}]. Check units!"
        )

    # Disambiguate repeated values (matches _check_and_update_repeating_values)
    counts = Counter(v for _, v in pts)
    dedup_pts: list[tuple[float, float]] = []
    for p, v in pts:
        if counts[v] == 1:
            dedup_pts.append((p, v))
        elif lower_bound < v < upper_bound:
            dedup_pts.append((p, v - (1.0 - p) * 1e-6))
        elif v >= upper_bound:
            dedup_pts.append((p, upper_bound + 1e-10 * p))
        else:
            dedup_pts.append((p, lower_bound - 1e-10 * (1.0 - p)))

    # Add explicit bound anchors (matches _add_explicit_upper_lower_bound_percentiles)
    p_dict = {p * 100.0: v for p, v in dedup_pts}
    p_max = max(p_dict.keys())
    p_min = min(p_dict.keys())
    edge_buf = 1.0 if abs(span) > 100.0 else 0.01 * abs(span)

    for pk in list(p_dict.keys()):
        if not open_lower_bound and p_dict[pk] <= lower_bound + edge_buf:
            p_dict[pk] = lower_bound + edge_buf
        if not open_upper_bound and p_dict[pk] >= upper_bound - edge_buf:
            p_dict[pk] = upper_bound - edge_buf

    if open_upper_bound:
        if upper_bound > p_dict[p_max]:
            p_dict[100.0 - 0.5 * (100.0 - p_max)] = upper_bound
    else:
        p_dict[100.0] = upper_bound

    if open_lower_bound:
        if lower_bound < p_dict[p_min]:
            p_dict[0.5 * p_min] = lower_bound
    else:
        p_dict[0.0] = lower_bound

    bounded = [(pk / 100.0, p_dict[pk]) for pk in sorted(p_dict.keys())]
    loc_height = [
        (_nominal_to_cdf_location(v, lower_bound, upper_bound, zero_point), h)
        for h, v in bounded
    ]

    # Evaluate raw CDF at cdf_size equally spaced locations in [0, 1]
    raw_cdf: list[float] = []
    eps = 1e-10
    for i in range(cdf_size):
        loc = i / (cdf_size - 1)
        val_found: float | None = None
        for j in range(len(loc_height) - 1):
            x0, y0 = loc_height[j]
            x1, y1 = loc_height[j + 1]
            if x0 - eps <= loc <= x1 + eps:
                if abs(x1 - x0) < 1e-15:
                    val_found = y1
                else:
                    val_found = y0 + (y1 - y0) * (loc - x0) / (x1 - x0)
                break
        if val_found is None:
            raise ValueError(f"Failed to interpolate CDF at location {loc:.4f}")
        raw_cdf.append(val_found)

    return _finish_cdf(
        raw_cdf,
        cdf_size=cdf_size,
        open_lower_bound=open_lower_bound,
        open_upper_bound=open_upper_bound,
    )


def _check_cdf(
    cdf: list[float], *, cdf_size: int, open_lower_bound: bool, open_upper_bound: bool
) -> None:
    """Raise ValueError unless the CDF meets the Metaculus server constraints."""
    if len(cdf) != cdf_size:
        raise ValueError(f"Expected CDF length {cdf_size}, got {len(cdf)}")
    min_step = 0.01 / (cdf_size - 1)
    max_cap = _get_max_pmf_value(cdf_size, include_wiggle_room=False)
    for i in range(len(cdf)):
        if not (0.0 <= cdf[i] <= 1.0):
            raise ValueError(f"CDF[{i}]={cdf[i]} out of [0, 1]")
        if i > 0:
            step = cdf[i] - cdf[i - 1]
            if step < min_step - 1e-9:
                raise ValueError(f"CDF step too small at {i}: {step}")
            if step > max_cap + 1e-6:
                raise ValueError(f"CDF step too tall at {i}: {step} > {max_cap}")
    if open_lower_bound and cdf[0] < 0.001 - 1e-9:
        raise ValueError(f"CDF[0]={cdf[0]} must be >= 0.001 with an open lower bound")
    if open_upper_bound and cdf[-1] > 0.999 + 1e-9:
        raise ValueError(f"CDF[-1]={cdf[-1]} must be <= 0.999 with an open upper bound")
    if not open_lower_bound and cdf[0] != 0.0:
        raise ValueError(f"CDF[0]={cdf[0]} must be 0 with a closed lower bound")
    if not open_upper_bound and cdf[-1] != 1.0:
        raise ValueError(f"CDF[-1]={cdf[-1]} must be 1 with a closed upper bound")


def _finish_cdf(
    raw_cdf: list[float],
    *,
    cdf_size: int,
    open_lower_bound: bool,
    open_upper_bound: bool,
) -> list[float]:
    cdf = _standardize_cdf(
        raw_cdf,
        open_lower_bound=open_lower_bound,
        open_upper_bound=open_upper_bound,
    )
    _check_cdf(
        cdf,
        cdf_size=cdf_size,
        open_lower_bound=open_lower_bound,
        open_upper_bound=open_upper_bound,
    )
    return cdf


def _tidy(value: float) -> float:
    """Drop float noise such as 26.900000000000002."""
    return float(f"{value:.10g}")


def discrete_outcomes(question: dict[str, Any]) -> list[float]:
    """The values a discrete question can resolve to inside its bounds."""
    n = int(question["cdf_size"]) - 1
    lower = float(question["lower_bound"])
    step = (float(question["upper_bound"]) - lower) / n
    return [_tidy(lower + (i + 0.5) * step) for i in range(n)]


def build_discrete_cdf(raw_probs: Any, question: dict[str, Any]) -> list[float]:
    """Build a CDF from one probability per outcome of a discrete question.

    Keys are outcome values ("0", "1", "2.5"), plus "below" / "above" for an open
    bound. Outcomes left out get the small floor that Metaculus requires.
    """
    if not isinstance(raw_probs, dict) or not raw_probs:
        raise ValueError("'outcome_probabilities' must be a non-empty dict.")
    values = discrete_outcomes(question)
    step = _tidy(values[1] - values[0]) if len(values) > 1 else 1.0
    weights = [0.0] * len(values)
    outside = {"below": 0.0, "above": 0.0}
    for key, val in raw_probs.items():
        prob = float(val)
        if math.isnan(prob) or not (0.0 <= prob <= 1.0):
            raise ValueError(f"Outcome '{key}' probability {val} must be in [0, 1].")
        name = str(key).strip().lower().replace(",", "")
        if name in outside:
            side = "open_lower_bound" if name == "below" else "open_upper_bound"
            if prob > 0 and not question[side]:
                raise ValueError(f"'{name}' has probability {prob}, but that bound is closed.")
            outside[name] += prob
            continue
        x = float(name)
        idx = round((x - values[0]) / step)
        if not (0 <= idx < len(values)) or abs(values[idx] - x) > 0.01 * step:
            raise ValueError(
                f"'{key}' is not an outcome. Outcomes run from {values[0]} to {values[-1]} "
                f"in steps of {step}; use 'below' / 'above' for values outside."
            )
        weights[idx] += prob
    total = sum(weights) + sum(outside.values())
    if not (0.97 <= total <= 1.03):
        raise ValueError(f"Outcome probabilities sum to {total:.4f}, not 1.")
    running = outside["below"] / total
    raw_cdf = [running]
    for w in weights:
        running += w / total
        raw_cdf.append(running)
    return _finish_cdf(
        raw_cdf,
        cdf_size=int(question["cdf_size"]),
        open_lower_bound=bool(question["open_lower_bound"]),
        open_upper_bound=bool(question["open_upper_bound"]),
    )


def _cdf_quantile(cdf: list[float], p: float, question: dict[str, Any]) -> float | None:
    """Value at cumulative probability p, or None when it lies outside the bounds."""
    if p < cdf[0] or p > cdf[-1]:
        return None
    lower, upper = float(question["lower_bound"]), float(question["upper_bound"])
    zero = question.get("zero_point")
    for i in range(1, len(cdf)):
        if cdf[i] >= p:
            loc = (i - 1 + (p - cdf[i - 1]) / (cdf[i] - cdf[i - 1])) / (len(cdf) - 1)
            if zero is None:
                return lower + (upper - lower) * loc
            ratio = (upper - zero) / (lower - zero)
            return lower + (upper - lower) * (ratio**loc - 1.0) / (ratio - 1.0)
    return None


def describe_cdf(cdf: list[float], question: dict[str, Any]) -> str:
    """What a final CDF says, in the question's own units, to catch unit slips."""
    outside = f"below={cdf[0]:.1%} above={1 - cdf[-1]:.1%}"
    if question["type"] == "discrete" and len(cdf) - 1 <= MAX_LISTED_OUTCOMES:
        pmf = [(cdf[i + 1] - cdf[i], v) for i, v in enumerate(discrete_outcomes(question))]
        top = sorted(sorted(pmf, reverse=True)[:7], key=lambda x: x[1])
        return " ".join(f"{v:g}:{pr:.1%}" for pr, v in top) + f" | {outside}"

    def show(p: float) -> str:
        val = _cdf_quantile(cdf, p, question)
        if val is None:
            return "outside"
        if question["type"] == "date":
            return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%d")
        return f"{val:,.6g}" if abs(val) < 1e6 else f"{val:,.0f}"

    marks = " ".join(f"P{round(p * 100)}={show(p)}" for p in (0.05, 0.25, 0.5, 0.75, 0.95))
    return f"{marks} | {outside}"


# ---------------------------------------------------------------------------
# Prediction Validation & Payload Preparation
# ---------------------------------------------------------------------------


def parse_percentiles_input(
    raw_percentiles: Any, is_date: bool = False
) -> list[tuple[float, float]]:
    pairs: list[tuple[float, float]] = []
    if isinstance(raw_percentiles, dict):
        items = list(raw_percentiles.items())
    elif isinstance(raw_percentiles, list):
        items = []
        for entry in raw_percentiles:
            if isinstance(entry, dict):
                items.append((entry["percentile"], entry["value"]))
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                items.append((entry[0], entry[1]))
            else:
                raise ValueError(f"Unsupported percentile item: {entry}")
    else:
        raise ValueError("percentiles must be a dict (e.g. {'10': v, ...}) or list")

    keys = [float(str(k).strip().lower().lstrip("p").rstrip("%")) for k, _ in items]
    # "1" next to "5" and "99" means 1%, so the scale is read from the whole set.
    scale = 100.0 if any(k > 1.0 for k in keys) else 1.0
    for (k, v), key in zip(items, keys):
        p = key / scale
        if is_date:
            if isinstance(v, (int, float)):
                val = float(v)
            else:
                dt = parse_iso_utc(str(v))
                if dt is None:
                    raise ValueError(f"Invalid ISO date for percentile {k}: {v}")
                val = dt.timestamp()
        else:
            if isinstance(v, str):
                cleaned = v.replace(",", "").strip()
                val = float(cleaned)
            else:
                val = float(v)
        pairs.append((p, val))
    return pairs


def build_metaculus_payload(
    pred: dict[str, Any], question: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """
    Validate a single prediction against question metadata and return
    (forecast_payload, summary_str).
    """
    q_type = question["type"]
    pred_type = pred.get("type", q_type)
    if pred_type != q_type:
        raise ValueError(
            f"Question {question['question_id']} is type '{q_type}', but prediction has '{pred_type}'."
        )

    reasoning = str(pred.get("reasoning") or "").strip()
    if len(reasoning) < 40:
        raise ValueError(
            f"Question {question['question_id']} requires a substantive reasoning comment (>= 40 chars)."
        )

    if q_type == "binary":
        if "probability_yes" not in pred:
            raise ValueError("Binary prediction missing 'probability_yes'.")
        p = float(pred["probability_yes"])
        if p < 0.0 or p > 1.0:
            raise ValueError(
                f"probability_yes={p} must be a decimal in [0.001, 0.999], not a 0-100 percentage."
            )
        p = round(max(0.001, min(0.999, p)), 4)
        return {"probability_yes": p}, f"binary={p:.4f} ({p*100:.2f}%)"

    if q_type == "multiple_choice":
        expected_opts = list(question.get("options") or [])
        raw_probs = pred.get("option_probabilities")
        if not isinstance(raw_probs, dict):
            raise ValueError(
                "Multiple choice prediction missing 'option_probabilities' dict."
            )
        if set(raw_probs.keys()) != set(expected_opts):
            raise ValueError(
                f"Option keys mismatch. Expected {expected_opts}, got {list(raw_probs.keys())}."
            )
        floats: dict[str, float] = {}
        for opt in expected_opts:
            val = float(raw_probs[opt])
            if math.isnan(val) or math.isinf(val) or val < 0.0 or val > 1.0:
                raise ValueError(
                    f"Option '{opt}' probability {val} must be in [0, 1] (decimal)."
                )
            floats[opt] = val
        total = sum(floats.values())
        if total <= 0:
            raise ValueError("Multiple choice probabilities sum to 0.")

        # Exact simplex projection guaranteeing every option >= 0.001 and sum == 1.0
        min_p = 0.001
        if len(expected_opts) * min_p >= 1.0:
            raise ValueError(f"Too many options ({len(expected_opts)}) for floor {min_p}.")
        probs = {opt: floats[opt] / total for opt in expected_opts}
        pinned: set[str] = set()
        while True:
            below = [o for o in expected_opts if o not in pinned and probs[o] < min_p]
            if not below:
                break
            for o in below:
                probs[o] = min_p
                pinned.add(o)
            rem_opts = [o for o in expected_opts if o not in pinned]
            rem_mass = 1.0 - min_p * len(pinned)
            rem_sum = sum(probs[o] for o in rem_opts)
            if rem_sum <= 0:
                share = rem_mass / len(rem_opts)
                for o in rem_opts:
                    probs[o] = share
            else:
                for o in rem_opts:
                    probs[o] = probs[o] * (rem_mass / rem_sum)

        norm = {opt: max(min_p, round(probs[opt], 6)) for opt in expected_opts}
        diff = round(1.0 - sum(norm.values()), 6)
        max_opt = max(expected_opts, key=lambda o: norm[o])
        norm[max_opt] = round(norm[max_opt] + diff, 6)
        if any(v < min_p for v in norm.values()):
            raise ValueError(f"Normalized MC probabilities violated floor {min_p}: {norm}")
        summary = ", ".join(f"{o}:{norm[o]:.3f}" for o in expected_opts)
        return {"probability_yes_per_category": norm}, f"mc=({summary})"

    if q_type in ("numeric", "discrete", "date"):
        cdf_size = int(question.get("cdf_size") or DEFAULT_CDF_SIZE)
        if pred.get("continuous_cdf"):  # Written by combine
            cdf = [float(x) for x in pred["continuous_cdf"]]
            _check_cdf(
                cdf,
                cdf_size=cdf_size,
                open_lower_bound=bool(question["open_lower_bound"]),
                open_upper_bound=bool(question["open_upper_bound"]),
            )
        elif q_type == "discrete" and pred.get("outcome_probabilities"):
            cdf = build_discrete_cdf(pred["outcome_probabilities"], question)
        elif pred.get("percentiles"):
            cdf = build_standardized_cdf(
                parse_percentiles_input(pred["percentiles"], is_date=(q_type == "date")),
                lower_bound=float(question["lower_bound"]),
                upper_bound=float(question["upper_bound"]),
                open_lower_bound=bool(question["open_lower_bound"]),
                open_upper_bound=bool(question["open_upper_bound"]),
                zero_point=question.get("zero_point"),
                cdf_size=cdf_size,
            )
        else:
            raise ValueError(
                f"{q_type} prediction missing 'percentiles'"
                + (" or 'outcome_probabilities'." if q_type == "discrete" else ".")
            )
        return {"continuous_cdf": cdf}, f"{q_type}({describe_cdf(cdf, question)})"

    raise ValueError(f"Unsupported question type: {q_type}")


def load_questions_map(questions_file: Path) -> dict[int, dict[str, Any]]:
    raw = json.loads(questions_file.read_text(encoding="utf-8"))
    items = raw.get("questions", raw) if isinstance(raw, dict) else raw
    return {int(q["question_id"]): q for q in items}


def load_predictions_list(predictions_file: Path) -> list[dict[str, Any]]:
    raw = json.loads(predictions_file.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "predictions" in raw:
        return list(raw["predictions"])
    if isinstance(raw, dict) and "question_id" in raw:
        return [raw]
    if isinstance(raw, list):
        return raw
    raise ValueError(
        "Predictions JSON must be one prediction, a list or {'predictions': [...]}."
    )


# ---------------------------------------------------------------------------
# Question Folders: several independent forecasts, one review, one submission
#   <root>/<question_id>/question.json     written by fetch --split-dir
#                       /forecast_<n>.json written by each forecaster
#                       /combined.json     written by combine (+ summary.txt)
#                       /review.json       written by the critic
#                       /final.json        written by finish
# ---------------------------------------------------------------------------

FORECAST_FIELDS = (
    "probability_yes",
    "option_probabilities",
    "outcome_probabilities",
    "percentiles",
    "continuous_cdf",
)


def forecasters_for(question: dict[str, Any]) -> int:
    if "minibench" in str(question.get("tournament") or "").lower():
        return MINIBENCH_FORECASTERS
    return SEASON_FORECASTERS


def write_question_folders(questions: list[dict[str, Any]], root: Path) -> list[str]:
    """Give every question its own folder and return one plan line per question."""
    lines: list[str] = []
    for q in questions:
        folder = root / str(q["question_id"])
        folder.mkdir(parents=True, exist_ok=True)
        for name in (
            "combined.json", "summary.txt", "review.json", "final.json", "submitted.txt"
        ):
            (folder / name).unlink(missing_ok=True)
        for old in folder.glob("forecast_*.json"):
            old.unlink()
        (folder / "question.json").write_text(
            json.dumps({"questions": [q]}, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        n = forecasters_for(q)
        plan = f"{n} forecasters + critic" if n > 1 else "1 forecaster, no critic"
        lines.append(
            f"q={q['question_id']} | {plan} | closes in {q.get('minutes_until_close')} min "
            f"| {q['tournament']} | {q['type']} | {q['title']} | {folder.as_posix()}"
        )
    return lines


def load_folder_question(folder: Path) -> dict[str, Any]:
    qmap = load_questions_map(folder / "question.json")
    if len(qmap) != 1:
        raise ValueError(f"{folder}/question.json must hold exactly one question.")
    return next(iter(qmap.values()))


def _age_minutes(path: Path) -> float:
    return (time.time() - path.stat().st_mtime) / 60.0


def _is_settled(path: Path) -> bool:
    return path.is_file() and _age_minutes(path) * 60.0 >= SETTLE_SECONDS


def _is_usable_forecast(path: Path, question: dict[str, Any]) -> bool:
    try:
        pred = load_predictions_list(path)[0]
        build_metaculus_payload(pred, question)
        return int(pred["question_id"]) == question["question_id"]
    except Exception:
        return False


def read_review(
    folder: Path, question: dict[str, Any], combined: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """Return the forecast after review.json and what the review did. Raises if unusable."""
    review = json.loads((folder / "review.json").read_text(encoding="utf-8"))
    changed = str(review.get("decision") or "").strip().lower() == "change"
    source = review if changed else combined
    candidate = {
        "question_id": question["question_id"],
        "post_id": question["post_id"],
        "type": question["type"],
        **{k: source[k] for k in FORECAST_FIELDS if source.get(k) is not None},
        "reasoning": review.get("reasoning") or combined["reasoning"],
    }
    build_metaculus_payload(candidate, question)
    return candidate, "review changed the forecast" if changed else "review kept the forecast"


def _is_usable_review(folder: Path, question: dict[str, Any]) -> bool:
    try:
        read_review(folder, question, load_predictions_list(folder / "combined.json")[0])
        return True
    except Exception:
        return False


def next_step(folder: Path) -> tuple[str, str]:
    """What a question folder needs now: ("combine" | "finish" | "wait" | "done", why).

    Late forecasters and reviews are given up on after a while, so one stuck agent
    cannot cost the question.
    """
    if (folder / "submitted.txt").is_file():
        return "done", "finish has run"
    question = load_folder_question(folder)
    closes = parse_iso_utc(question.get("close_time"))
    left = (closes - datetime.now(timezone.utc)).total_seconds() / 60.0 if closes else 1e9
    wanted = forecasters_for(question)
    review_planned = wanted > 1 and left >= SKIP_REVIEW_MINUTES_LEFT
    combined = folder / "combined.json"
    if combined.is_file():
        if not review_planned:
            return "finish", "no review planned"
        if _is_settled(folder / "review.json") and _is_usable_review(folder, question):
            return "finish", "the review is in"
        if _age_minutes(combined) > REVIEW_PATIENCE_MINUTES:
            return "finish", f"no usable review after {REVIEW_PATIENCE_MINUTES} min"
        return "wait", "for the critic's review.json"
    ready = [
        p
        for p in folder.glob("forecast_*.json")
        if _is_settled(p) and _is_usable_forecast(p, question)
    ]
    count = f"{len(ready)} of {wanted} forecasts in"
    late = ready and (
        left < SKIP_REVIEW_MINUTES_LEFT
        or min(_age_minutes(p) for p in ready) > FORECAST_PATIENCE_MINUTES
    )
    if len(ready) < wanted and not late:
        return "wait", count
    return "combine" if review_planned else "finish", count


def _logit(p: float) -> float:
    return math.log(p / (1.0 - p))


def combine_predictions(
    preds: list[dict[str, Any]], question: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """Merge valid forecasts of one question. Returns (forecast fields, disagreement).

    Binary and multiple choice take the median, so one odd forecaster cannot drag the
    result. Distributions take the average of the CDFs, which keeps some probability
    on every forecaster's range when they disagree.
    """
    payloads = [build_metaculus_payload(p, question)[0] for p in preds]
    if question["type"] == "binary":
        logits = [_logit(x["probability_yes"]) for x in payloads]
        merged = 1.0 / (1.0 + math.exp(-statistics.median(logits)))
        gap = max(logits) - min(logits)
        return {"probability_yes": round(merged, 4)}, "large" if gap > 1.0 else "small"
    if question["type"] == "multiple_choice":
        per = [x["probability_yes_per_category"] for x in payloads]
        med = {o: statistics.median(x[o] for x in per) for o in question["options"]}
        total = sum(med.values())
        gap = max(max(x[o] for x in per) - min(x[o] for x in per) for o in med)
        return (
            {"option_probabilities": {o: v / total for o, v in med.items()}},
            "large" if gap > 0.2 else "small",
        )
    cdfs = [x["continuous_cdf"] for x in payloads]
    mean = [round(sum(col) / len(cdfs), 10) for col in zip(*cdfs)]

    def distance(a: list[float], b: list[float]) -> float:
        pa = [a[0]] + [y - x for x, y in zip(a, a[1:])] + [1 - a[-1]]
        pb = [b[0]] + [y - x for x, y in zip(b, b[1:])] + [1 - b[-1]]
        return 0.5 * sum(abs(x - y) for x, y in zip(pa, pb))

    gap = max((distance(a, b) for a in cdfs for b in cdfs), default=0.0)
    return {"continuous_cdf": mean}, "large" if gap > 0.5 else "small"


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------


def cmd_discover(args: argparse.Namespace) -> int:
    tournaments = discover_tournaments(
        mode=args.mode,
        explicit=[t for t in args.tournaments.split(",") if t.strip()]
        if args.tournaments
        else None,
    )
    print(json.dumps({"mode": args.mode, "tournaments": tournaments}, indent=2))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    tournaments = discover_tournaments(
        mode=args.mode,
        explicit=[t for t in args.tournaments.split(",") if t.strip()]
        if args.tournaments
        else None,
    )
    questions = fetch_open_questions(
        tournaments,
        include_forecasted=args.include_forecasted,
        min_minutes_left=args.min_minutes_left,
        limit=args.limit,
    )
    qids = sorted(q["question_id"] for q in questions)
    dedup_hash = hashlib.sha256(",".join(map(str, qids)).encode("utf-8")).hexdigest()[
        :12
    ]
    summary = {
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": args.mode,
        "tournaments": tournaments,
        "unforecasted_count": len(questions),
        "question_ids": qids,
        "dedup_hash": dedup_hash,
        "questions": [
            {
                "question_id": q["question_id"],
                "post_id": q["post_id"],
                "tournament": q["tournament"],
                "type": q["type"],
                "title": q["title"],
                "close_time": q.get("close_time"),
                "minutes_until_close": q.get("minutes_until_close"),
                "url": q["url"],
            }
            for q in questions
        ],
    }
    text = json.dumps(summary, indent=2, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    if args.exit_code_on_found and questions:
        return 10
    return 0


def verify_metaculus_auth() -> str:
    """Return the logged-in Metaculus username, or raise if no valid token reaches Metaculus.

    Anonymous GETs on /posts/ succeed, so without this check a missing token
    (e.g. a cloud network secret that is not attached) would only surface at
    submit time, after all the research was done.
    """
    me = http_json(
        "GET",
        f"{METACULUS_BASE_URL}/users/me/",
        headers=get_metaculus_headers(require_auth=True),
        timeout=20,
        max_retries=1,
    )
    username = str((me or {}).get("username") or "").strip()
    if not username:
        raise RuntimeError("Metaculus /users/me/ returned no username")
    return username


def cmd_whoami(args: argparse.Namespace) -> int:
    try:
        print(f"Metaculus auth OK: {verify_metaculus_auth()}")
        return 0
    except Exception as exc:
        print(f"AUTH FAILED: {exc}", file=sys.stderr)
        return 3


def cmd_fetch(args: argparse.Namespace) -> int:
    if not args.skip_auth_check:
        try:
            print(f"Metaculus auth OK: {verify_metaculus_auth()}")
        except Exception as exc:
            print(
                f"AUTH FAILED: no valid Metaculus token reached www.metaculus.com ({exc}). "
                "Stop here: forecasts cannot be submitted.",
                file=sys.stderr,
            )
            return 3
    tournaments = discover_tournaments(
        mode=args.mode,
        explicit=[t for t in args.tournaments.split(",") if t.strip()]
        if args.tournaments
        else None,
    )
    qid_filter = (
        {int(x.strip()) for x in args.question_ids.split(",") if x.strip()}
        if args.question_ids
        else None
    )
    questions = fetch_open_questions(
        tournaments,
        include_forecasted=args.include_forecasted,
        min_minutes_left=args.min_minutes_left,
        question_ids=qid_filter,
        limit=args.limit,
    )

    if args.with_asknews and _real_env("ASKNEWS_API_KEY"):
        max_asknews = min(len(questions), 4)
        if len(questions) > max_asknews:
            print(
                f"[info] AskNews capped to first {max_asknews} soonest-closing questions (of {len(questions)}) to respect 10s rate limit.",
                file=sys.stderr,
            )
        for i, q in enumerate(questions[:max_asknews]):
            if i > 0:
                time.sleep(10.5)  # AskNews free tier: 1 call / 10s
            news = fetch_asknews_summary(q["title"])
            if news:
                q["asknews_summary"] = news

    payload = {
        "fetched_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": args.mode,
        "tournaments": tournaments,
        "count": len(questions),
        "questions": questions,
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        print(
            f"Fetched {len(questions)} question(s) from {tournaments} -> {out_path}"
        )
        if args.split_dir:
            for line in write_question_folders(questions, Path(args.split_dir)):
                print(line)
    else:
        print(text)
    return 0


def _validate_all(
    questions_file: Path, predictions_file: Path
) -> tuple[list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]], list[str]]:
    qmap = load_questions_map(questions_file)
    preds = load_predictions_list(predictions_file)
    valid: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]] = []
    errors: list[str] = []

    seen: set[int] = set()
    for idx, pred in enumerate(preds):
        try:
            qid = int(pred["question_id"])
            if qid in seen:
                raise ValueError(f"Duplicate prediction for question_id={qid}")
            seen.add(qid)
            if qid not in qmap:
                raise ValueError(
                    f"question_id={qid} not found in {questions_file}"
                )
            question = qmap[qid]
            payload, summary = build_metaculus_payload(pred, question)
            valid.append((question, pred, payload, summary))
        except Exception as exc:
            errors.append(f"Item #{idx} (qid={pred.get('question_id')}): {exc}")
    return valid, errors


def cmd_validate(args: argparse.Namespace) -> int:
    valid, errors = _validate_all(Path(args.questions), Path(args.predictions))
    for q, _, _, summary in valid:
        print(f"OK   q={q['question_id']} post={q['post_id']} | {summary}")
    for err in errors:
        print(f"ERR  {err}", file=sys.stderr)
    if errors or not valid:
        if not valid and not errors:
            print("ERR  No predictions provided.", file=sys.stderr)
        return 1
    print(f"Validation passed for {len(valid)} prediction(s).")
    return 0


def _check_live_already_forecasted(
    post_id: int, question_id: int, headers: dict[str, str]
) -> bool:
    """Fail-closed live check: raises on API failure so we do not blindly double-submit."""
    post = http_json("GET", f"{METACULUS_BASE_URL}/posts/{post_id}/", headers=headers)
    for rec in unpack_post_to_questions(post, "live-check"):
        if rec["question_id"] == question_id:
            return bool(rec["already_forecasted"])
    return False


def cmd_submit(args: argparse.Namespace) -> int:
    valid, errors = _validate_all(Path(args.questions), Path(args.predictions))
    if errors:
        for err in errors:
            print(f"ERR  {err}", file=sys.stderr)
        print("Aborting submit due to validation errors.", file=sys.stderr)
        return 1
    if not valid:
        print("No predictions to submit.")
        return 0

    if args.dry_run:
        for q, pred, payload, summary in valid:
            print(
                f"DRY-RUN q={q['question_id']} post={q['post_id']} | {summary} | comment_len={len(pred['reasoning'])}"
            )
        print(f"Dry-run succeeded for {len(valid)} prediction(s). Nothing submitted.")
        return 0

    headers = get_metaculus_headers(require_auth=True)
    submitted = 0
    skipped = 0
    failed = 0

    for i, (q, pred, payload, summary) in enumerate(valid):
        qid = q["question_id"]
        pid = q["post_id"]
        if i > 0:
            time.sleep(2.5)
        if not args.force:
            try:
                if _check_live_already_forecasted(pid, qid, headers):
                    print(f"SKIP q={qid} post={pid} (already forecasted)")
                    skipped += 1
                    continue
            except Exception as exc:
                print(
                    f"FAIL q={qid} post={pid} | live already-forecasted check failed (use --force to override): {exc}",
                    file=sys.stderr,
                )
                failed += 1
                continue
        forecast_posted = False
        try:
            http_json(
                "POST",
                f"{METACULUS_BASE_URL}/questions/forecast/",
                headers=headers,
                payload=[{"question": qid, "source": "api", **payload}],
                max_retries=2,
            )
            forecast_posted = True
            time.sleep(1.5)
            http_json(
                "POST",
                f"{METACULUS_BASE_URL}/comments/create/",
                headers=headers,
                payload={
                    "on_post": pid,
                    "text": pred["reasoning"].strip(),
                    "is_private": not args.public_comment,
                    "included_forecast": True,
                },
                max_retries=1,  # Non-idempotent POST: avoid duplicate comments on timeout
            )
            print(f"SENT q={qid} post={pid} | {summary} | {q['url']}")
            submitted += 1
        except Exception as exc:
            if forecast_posted:
                print(
                    f"PARTIAL_COMMENT_FAIL q={qid} post={pid} | forecast was submitted, but reasoning comment failed: {exc}",
                    file=sys.stderr,
                )
            else:
                print(f"FAIL q={qid} post={pid} | {exc}", file=sys.stderr)
            failed += 1

    print(
        f"Submit summary: submitted={submitted}, skipped={skipped}, failed={failed}"
    )
    return 1 if failed > 0 else 0


def cmd_combine(args: argparse.Namespace) -> int:
    folder = Path(args.dir)
    question = load_folder_question(folder)
    preds: list[dict[str, Any]] = []
    lines: list[str] = []
    for path in sorted(folder.glob("forecast_*.json")):
        try:
            pred = load_predictions_list(path)[0]
            if int(pred["question_id"]) != question["question_id"]:
                raise ValueError(f"is for question {pred['question_id']}")
            _, summary = build_metaculus_payload(pred, question)
        except Exception as exc:
            print(f"ERR  {path.name}: {exc}", file=sys.stderr)
            continue
        preds.append(pred)
        lines.append(f"{path.stem}: {summary}")
    if not preds:
        print(f"ERR  no usable forecast_*.json in {folder}", file=sys.stderr)
        return 1

    merged, gap = combine_predictions(preds, question)
    if len(preds) == 1:
        reasoning = str(preds[0]["reasoning"]).strip()
    else:
        parts = [
            f"### {line}\n{str(pred['reasoning']).strip()[:1800]}"
            for line, pred in zip(lines, preds)
        ]
        reasoning = "Combined from independent forecasts.\n\n" + "\n\n".join(parts)
    combined = {
        "question_id": question["question_id"],
        "post_id": question["post_id"],
        "type": question["type"],
        **merged,
        "reasoning": reasoning,
        "method": f"{len(preds)} independent forecast(s): " + "; ".join(lines),
    }
    _, summary = build_metaculus_payload(combined, question)
    lines.append(f"COMBINED ({len(preds)} forecast(s), {gap} disagreement): {summary}")
    (folder / "combined.json").write_text(
        json.dumps(combined, indent=1, ensure_ascii=False), encoding="utf-8"
    )
    (folder / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    """Return as soon as a question needs a command, or after --seconds.

    The hourly run calls this in a loop. That keeps the run alive while its agents work
    in the background, and tells it when it may end.
    """
    root = Path(args.root)
    folders = sorted(p.parent for p in root.glob("*/question.json"))
    if not folders:
        print(f"No question folders in {root}", file=sys.stderr)
        return 1
    deadline = time.monotonic() + args.seconds
    while True:
        steps = [(folder, *next_step(folder)) for folder in folders]
        open_steps = [x for x in steps if x[1] != "done"]
        ready = [x for x in open_steps if x[1] != "wait"]
        if ready or not open_steps or time.monotonic() >= deadline:
            break
        time.sleep(3)
    for folder, step, why in open_steps:
        if step == "wait":
            minutes = _age_minutes(folder / "question.json")
            print(f"WAITING {folder.name}: {why} ({minutes:.0f} min since fetch)")
        else:
            print(f"READY {folder.name}: {why}. Run: "
                  f"python3 claude_bot.py {step} --dir {folder.as_posix()}")
    if not open_steps:
        print(f"ALL DONE: finish has run for {len(steps)} question(s).")
    elif ready:
        print("Do the READY steps, then run wait again.")
    else:
        print("Nothing is ready yet. Do not end the run: run wait again.")
    return 0


def cmd_finish(args: argparse.Namespace) -> int:
    """Apply review.json, if there is one, to combined.json and submit the result.

    A missing or unusable review never costs the question: the combined forecast goes in.
    """
    folder = Path(args.dir)
    question = load_folder_question(folder)
    if not (folder / "combined.json").is_file() and cmd_combine(args) != 0:
        return 1
    combined = load_predictions_list(folder / "combined.json")[0]
    final = dict(combined)
    outcome = "no separate review"
    if (folder / "review.json").is_file():
        try:
            final, outcome = read_review(folder, question, combined)
        except Exception as exc:
            print(
                f"[warn] review.json not used ({exc}); submitting the combined forecast.",
                file=sys.stderr,
            )
    print(f"q={question['question_id']}: {outcome}")
    final.pop("method", None)
    final["reasoning"] = (
        f"{str(final['reasoning']).strip()}\n\n---\nMethod: {combined['method']}; {outcome}."
    )
    (folder / "final.json").write_text(
        json.dumps(final, indent=1, ensure_ascii=False), encoding="utf-8"
    )
    args.questions = str(folder / "question.json")
    args.predictions = str(folder / "final.json")
    code = cmd_submit(args)
    if not args.dry_run:  # the critic's own check is a dry run and must not count
        (folder / "submitted.txt").write_text(f"exit code {code}\n", encoding="utf-8")
    return code


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Metaculus FutureEval CLI helper for Claude Cloud Routines"
    )
    sub = p.add_subparsers(dest="command", required=True)

    p_disc = sub.add_parser("discover", help="Discover active target tournaments")
    p_disc.add_argument(
        "--mode", choices=["tournament", "test_questions"], default="tournament"
    )
    p_disc.add_argument("--tournaments", default=None, help="Comma-separated IDs/slugs")
    p_disc.set_defaults(func=cmd_discover)

    p_chk = sub.add_parser("check", help="Check for open unforecasted questions")
    p_chk.add_argument(
        "--mode", choices=["tournament", "test_questions"], default="tournament"
    )
    p_chk.add_argument("--tournaments", default=None)
    p_chk.add_argument("--include-forecasted", action="store_true")
    p_chk.add_argument("--min-minutes-left", type=float, default=10.0)
    p_chk.add_argument("--limit", type=int, default=None)
    p_chk.add_argument("--out", default=None)
    p_chk.add_argument("--exit-code-on-found", action="store_true")
    p_chk.set_defaults(func=cmd_check)

    p_fet = sub.add_parser("fetch", help="Fetch full open question payloads")
    p_fet.add_argument(
        "--mode", choices=["tournament", "test_questions"], default="tournament"
    )
    p_fet.add_argument("--tournaments", default=None)
    p_fet.add_argument("--question-ids", default=None, help="Comma-separated qids")
    p_fet.add_argument("--include-forecasted", action="store_true")
    p_fet.add_argument("--min-minutes-left", type=float, default=2.0)
    p_fet.add_argument("--limit", type=int, default=None)
    p_fet.add_argument("--with-asknews", action="store_true")
    p_fet.add_argument("--out", default="/tmp/metac_questions.json")
    p_fet.add_argument(
        "--split-dir",
        default=None,
        help="Also write one folder per question here, for combine / finish",
    )
    p_fet.add_argument(
        "--skip-auth-check",
        action="store_true",
        help="Do not call /users/me/ before fetching",
    )
    p_fet.set_defaults(func=cmd_fetch)

    p_who = sub.add_parser("whoami", help="Check that the Metaculus token works")
    p_who.set_defaults(func=cmd_whoami)

    p_val = sub.add_parser("validate", help="Validate predictions JSON")
    p_val.add_argument("--questions", required=True)
    p_val.add_argument("--predictions", required=True)
    p_val.set_defaults(func=cmd_validate)

    p_wai = sub.add_parser("wait", help="Wait until a question folder needs the next step")
    p_wai.add_argument("--root", required=True, help="Folder given to fetch --split-dir")
    p_wai.add_argument("--seconds", type=float, default=100.0, help="Longest wait")
    p_wai.set_defaults(func=cmd_wait)

    p_com = sub.add_parser("combine", help="Merge the forecast_*.json of one question folder")
    p_com.add_argument("--dir", required=True, help="Folder written by fetch --split-dir")
    p_com.set_defaults(func=cmd_combine)

    p_fin = sub.add_parser("finish", help="Apply review.json to a question folder and submit")
    p_fin.add_argument("--dir", required=True, help="Folder written by fetch --split-dir")
    p_fin.add_argument("--dry-run", action="store_true")
    p_fin.add_argument("--force", action="store_true", help="Allow re-forecasting")
    p_fin.add_argument("--public-comment", action="store_true")
    p_fin.set_defaults(func=cmd_finish)

    p_sub = sub.add_parser("submit", help="Validate and submit predictions to Metaculus")
    p_sub.add_argument("--questions", required=True)
    p_sub.add_argument("--predictions", required=True)
    p_sub.add_argument("--dry-run", action="store_true")
    p_sub.add_argument("--force", action="store_true", help="Allow re-forecasting")
    p_sub.add_argument(
        "--public-comment",
        action="store_true",
        help="Post public comment instead of default private comment",
    )
    p_sub.set_defaults(func=cmd_submit)

    return p


def main(argv: list[str] | None = None) -> int:
    load_local_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
