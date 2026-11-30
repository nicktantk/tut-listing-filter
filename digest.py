"""Daily run: read new posts from each source channel, keep matches, DM one digest, save state.

State is saved only after the digest is sent, so a failed run repeats posts next time
but never skips them.
"""

from __future__ import annotations

import html
from dataclasses import replace
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

from collections import Counter

from filters import reject_reason
from geo import Geocoder, distance_km
from jobs import split_jobs, summary_lines
from reader import Post, fetch_new_posts

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.yaml"
STATE_PATH = ROOT / "state.json"
SGT = timezone(timedelta(hours=8))
TELEGRAM_LIMIT = 4000  # Telegram allows 4096 characters per message
PREVIEW_LINES = 6
DRY_RUN = os.environ.get("DRY_RUN") == "true"  # print digests instead of sending
BACKFILL_MAX_PAGES = 10000  # one-off backfill runs read far back
LAST_SENT = "_last_sent"  # date of the last digest, kept in state.json


def load_state() -> dict[str, int]:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {}


def save_state(state: dict[str, int]) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def collect(
    channel: str, last_id: int | None, now: datetime, backfill_days: int | None = None
) -> tuple[list[Post], int | None, bool]:
    """New posts since last_id, the ID to store next, and whether the page cap was hit."""
    if backfill_days:
        posts, capped = fetch_new_posts(
            channel, since=now - timedelta(days=backfill_days), max_pages=BACKFILL_MAX_PAGES
        )
        return posts, None, capped
    if last_id is not None:
        posts, capped = fetch_new_posts(channel, after_id=last_id)
        return posts, max([p.id for p in posts], default=last_id), capped
    # First time we see this channel: take the last 24 hours so the first digest isn't empty.
    posts, capped = fetch_new_posts(channel, since=now - timedelta(hours=24))
    return posts, max([p.id for p in posts], default=None), capped


def format_entry(n: int, post: Post, km: float | None = None) -> str:
    body = "\n".join(html.escape(l) for l in summary_lines(post.text, PREVIEW_LINES))
    distance = f"\n📍 {km:.1f} km away" if km is not None else ""
    posted = f" · {post.date.astimezone(SGT).strftime('%d %b')}" if post.date else ""
    return (
        f"<b>{n}.</b> {body}{distance}\n"
        f"<a href=\"{post.link}\">Open post</a> · @{html.escape(post.channel)}{posted}"
    )


def build_messages(
    matched: list[Post], checked: int, now: datetime, distances: list[float | None] | None = None
) -> list[str]:
    day = now.astimezone(SGT).strftime("%d %b")
    header = f"<b>{len(matched)} match{'es' if len(matched) != 1 else ''} today ({day})</b>, from {checked} new posts"
    if not matched:
        return [header]
    messages, current = [], header
    for i, post in enumerate(matched, 1):
        entry = format_entry(i, post, distances[i - 1] if distances else None)
        if len(current) + len(entry) + 2 > TELEGRAM_LIMIT:
            messages.append(current)
            current = entry
        else:
            current += "\n\n" + entry
    messages.append(current)
    return messages


def send(messages: list[str], token: str, chat_id: str) -> None:
    for text in messages:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=30,
        )
        if not resp.ok:
            raise RuntimeError(f"Telegram sendMessage failed: {resp.status_code} {resp.text}")
        time.sleep(1)  # stay under Telegram's per-chat rate limit on long digests


def _parse_ids(raw: str) -> dict[str, str]:
    """Parse "name: value" lines. Values are kept as text, so leading zeros survive."""
    out = {}
    for line in raw.splitlines():
        name, sep, value = line.partition(":")
        if sep and name.strip() and value.strip():
            out[name.strip().lower()] = value.strip().strip("\"'")
    return out


def load_chat_ids(users: list[dict]) -> dict[str, str]:
    """Chat IDs come from secrets, so they never appear in this (public) repo.

    Either secret, CHAT_IDS or CHAT_ID, can hold one "name: id" line per person.
    CHAT_ID can also be just a number, which goes to the first person in config.yaml.
    """
    single = os.environ.get("CHAT_ID", "").strip()
    ids = _parse_ids(single)
    ids.update(_parse_ids(os.environ.get("CHAT_IDS", "")))
    first = str(users[0]["name"]).lower() if users else None
    if first and first not in ids and single and not _parse_ids(single):
        ids[first] = single
    return ids


def main() -> int:
    token = os.environ["BOT_TOKEN"]
    config = yaml.safe_load(CONFIG_PATH.read_text())
    users = config.get("users", [])
    chat_ids = load_chat_ids(users)
    # One-off backfill: read the last N days, send only to ONLY_USER (if set), save nothing.
    backfill_days = int(os.environ.get("BACKFILL_DAYS") or 0) or None
    only_user = (os.environ.get("ONLY_USER") or "").strip().lower()
    if only_user:
        users = [u for u in users if str(u["name"]).lower() == only_user]
    state = {} if os.environ.get("FULL_DAY") == "true" or backfill_days else load_state()
    now = datetime.now(timezone.utc)
    today = now.astimezone(SGT).date().isoformat()

    # The schedule fires twice as a backup, since GitHub sometimes drops scheduled runs.
    # A scheduled run does nothing if today's digest already went out.
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and state.get(LAST_SENT) == today:
        print(f"Today's digest ({today}) was already sent; nothing to do.")
        return 0

    new_state = dict(state)
    matched: dict[str, list[Post]] = {u["name"]: [] for u in users}
    checked = 0
    failed: list[str] = []
    capped_channels: list[str] = []
    reasons: dict[str, Counter] = {u["name"]: Counter() for u in users}
    near_misses: dict[str, list[str]] = {u["name"]: [] for u in users}

    for channel in config["sources"]:
        key = channel.lstrip("@").lower()
        try:
            posts, next_id, capped = collect(channel.lstrip("@"), state.get(key), now, backfill_days)
        except Exception as exc:  # one broken channel shouldn't stop the digest
            print(f"[warn] {channel}: {exc}", file=sys.stderr)
            failed.append(channel)
            continue
        checked += len(posts)
        for post in posts:
            # A post can hold several jobs; match and show each one on its own.
            jobs = [replace(post, text=t) for t in split_jobs(post.text)]
            for user in users:
                for job in jobs:
                    why = reject_reason(job, user.get("criteria", {}))
                    reasons[user["name"]][why or "matched"] += 1
                    if why is None:
                        matched[user["name"]].append(job)
                    elif why not in ("level", "subject", "empty") and len(near_misses[user["name"]]) < 15:
                        near_misses[user["name"]].append(f"{why}: {job.link}")
        if next_id is not None:
            new_state[key] = next_id
        if capped:
            capped_channels.append(channel)
        print(f"{channel}: {len(posts)} new{' (page cap reached, older posts skipped)' if capped else ''}")

    for user in users:
        name = user["name"]
        print(f"{name}: jobs by outcome (first failed check): {dict(reasons[name].most_common())}")
        for line in near_misses[name]:
            print(f"  near miss, right level and subject but {line}")

    geo = Geocoder()
    homes = _parse_ids(os.environ.get("HOME_POSTALS", ""))
    sent_any = False
    for i, user in enumerate(users):
        name = user["name"]
        chat_id = chat_ids.get(str(name).lower())
        if not chat_id:
            print(f"Skipping {name}: no chat ID yet (add '{name}: <id>' to the CHAT_IDS secret)")
            continue
        home = homes.get(str(name).lower())
        distances = [distance_km(j.text, home, geo) for j in matched[name]] if home else None
        messages = build_messages(matched[name], checked, now, distances)
        if backfill_days:
            messages[0] = messages[0].replace("today", f"in the last {backfill_days} days", 1)
        if i == 0:  # problems are only reported to the first person (the admin)
            if failed:
                messages[-1] += "\n\nCouldn't read: " + ", ".join(html.escape(c) for c in failed)
            if capped_channels:
                messages[-1] += (
                    "\n\nToo many posts to read them all in: "
                    + ", ".join(html.escape(c) for c in capped_channels)
                    + ". Consider running more often."
                )
        if DRY_RUN:
            print(f"--- {name} (dry run, not sent) ---\n" + "\n\n".join(messages))
        else:
            send(messages, token, chat_id)
        sent_any = True
        print(f"Sent {name} {len(matched[name])} matches from {checked} posts.")

    if not sent_any:
        print("No one has a chat ID, so nothing was sent and state was not saved.", file=sys.stderr)
        return 1
    if DRY_RUN or backfill_days:
        print("Dry run or backfill: state not saved.")
        return 0
    new_state[LAST_SENT] = today
    save_state(new_state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
