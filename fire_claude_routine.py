#!/usr/bin/env python3
"""
Fire a Claude Cloud Routine (/fire API trigger) only when Metaculus has
unforecasted open questions.

Zero third-party dependencies (Python 3.10+ stdlib only).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ANTHROPIC_BETA = os.getenv(
    "CLAUDE_ROUTINE_BETA", "experimental-cc-routine-2026-04-01"
)
ANTHROPIC_VERSION = "2023-06-01"


def build_fire_message(check_data: dict[str, Any], dry_run_bot: bool = False) -> str:
    mode = check_data.get("mode", "tournament")
    tournaments = ",".join(str(t) for t in (check_data.get("tournaments") or []))
    questions = check_data.get("questions") or []
    qids = ",".join(str(q["question_id"]) for q in questions)

    lines = [
        "Follow CLAUDE_ROUTINE_PROMPT.md strictly.",
        f"Mode: {mode}",
        f"Tournaments: {tournaments}",
        f"Target unforecasted question_ids ({len(questions)}): {qids}",
    ]
    if dry_run_bot:
        lines.append("IMPORTANT: Run submit with --dry-run (do NOT publish live).")
    lines.append("")
    lines.append("Open questions summary:")
    for q in questions[:25]:
        mins = q.get("minutes_until_close")
        mins_str = f"{mins}m left" if mins is not None else "unknown close"
        lines.append(
            f"- q={q['question_id']} ({q['type']}, {mins_str}): {q['title']}"
        )
    return "\n".join(lines)


def fire_routine(
    fire_url: str,
    token: str,
    text: str,
    *,
    dry_run: bool = False,
    max_retries: int = 3,
) -> dict[str, Any]:
    body = {"text": text}
    if dry_run:
        return {"dry_run": True, "url": fire_url, "payload": body}

    data = json.dumps(body).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": ANTHROPIC_BETA,
        "anthropic-version": ANTHROPIC_VERSION,
        "Content-Type": "application/json",
        "User-Agent": "metac-claude-watcher/1.0",
    }

    last_err: Exception | None = None
    for attempt in range(max_retries):
        req = urllib.request.Request(
            fire_url, data=data, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
                return {"status": resp.status, "response": parsed}
        except urllib.error.HTTPError as err:
            err_body = ""
            try:
                err_body = err.read().decode("utf-8", errors="replace")[:400]
            except Exception:
                pass
            # Only retry non-idempotent POST /fire on explicit 429/503 (request rejected before execution)
            if err.code in (429, 503) and attempt < max_retries - 1:
                time.sleep(2.0 * (2**attempt))
                last_err = RuntimeError(f"HTTP {err.code}: {err_body}")
                continue
            raise RuntimeError(
                f"Claude Routine /fire failed with HTTP {err.code}: {err_body}"
            ) from err
        except (urllib.error.URLError, TimeoutError) as err:
            # Do not blindly retry timeouts on /fire because the routine may already have started
            raise RuntimeError(f"Network error calling /fire (not retried to avoid duplicate runs): {err}") from err
    raise RuntimeError(f"Failed to fire routine: {last_err}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Trigger Claude Cloud Routine when Metaculus questions are open"
    )
    parser.add_argument(
        "--check-file", required=True, help="JSON output from claude_bot.py check"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Print payload without calling /fire"
    )
    parser.add_argument(
        "--dry-run-bot",
        action="store_true",
        help="Instruct the Claude routine to run submit with --dry-run",
    )
    args = parser.parse_args(argv)

    check_data = json.loads(Path(args.check_file).read_text(encoding="utf-8"))
    count = int(check_data.get("unforecasted_count") or 0)
    if count <= 0:
        print("0 unforecasted open questions. Skipping Claude Routine trigger.")
        return 0

    fire_url = (os.getenv("CLAUDE_ROUTINE_FIRE_URL") or "").strip()
    token = (os.getenv("CLAUDE_ROUTINE_TOKEN") or "").strip()
    if not args.dry_run and (not fire_url or not token):
        print(
            "ERROR: CLAUDE_ROUTINE_FIRE_URL and CLAUDE_ROUTINE_TOKEN secrets must be set "
            "in GitHub Repository Secrets before firing.",
            file=sys.stderr,
        )
        return 1

    text = build_fire_message(check_data, dry_run_bot=args.dry_run_bot)
    result = fire_routine(
        fire_url or "https://api.anthropic.com/v1/claude_code/routines/DRY_RUN/fire",
        token or "DRY_RUN_TOKEN",
        text,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
