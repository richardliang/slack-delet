#!/usr/bin/env python3
"""Search Slack messages, review a frozen deletion plan, then delete approved threads."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


API_BASE = "https://slack.com/api/"
MAX_SEARCH_COUNT = 100
DEFAULT_THREAD_LIMIT = 15


class SlackApiError(RuntimeError):
    def __init__(self, method: str, error: str, response: dict[str, Any] | None = None):
        super().__init__(f"{method} failed: {error}")
        self.method = method
        self.error = error
        self.response = response or {}


class SlackClient:
    def __init__(self, token: str, timeout: float = 30.0, retries: int = 3):
        self.token = token
        self.timeout = timeout
        self.retries = retries

    def api(
        self,
        method: str,
        *,
        http_method: str = "GET",
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params = clean_params(params or {})
        url = API_BASE + method
        body: bytes | None = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "slack-delete-tool/1.0",
        }

        if http_method == "GET":
            if params:
                url += "?" + urllib.parse.urlencode(params)
        else:
            body = json.dumps(params).encode("utf-8")

        attempt = 0
        while True:
            request = urllib.request.Request(url, data=body, headers=headers, method=http_method)
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    payload = json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt < self.retries:
                    retry_after = parse_retry_after(exc.headers.get("Retry-After"))
                    time.sleep(retry_after)
                    attempt += 1
                    continue
                raise SlackApiError(method, f"http_{exc.code}") from exc
            except urllib.error.URLError as exc:
                raise SlackApiError(method, str(exc.reason)) from exc

            if payload.get("ok"):
                return payload

            error = str(payload.get("error") or "unknown_error")
            if error == "ratelimited" and attempt < self.retries:
                time.sleep(60)
                attempt += 1
                continue
            raise SlackApiError(method, error, payload)

    def search_messages(
        self,
        query: str,
        *,
        count: int,
        page: int,
        sort: str,
        sort_dir: str,
        team_id: str | None = None,
    ) -> dict[str, Any]:
        return self.api(
            "search.messages",
            params={
                "query": query,
                "count": count,
                "page": page,
                "sort": sort,
                "sort_dir": sort_dir,
                "team_id": team_id,
            },
        )

    def conversations_history(
        self,
        *,
        channel: str,
        cursor: str | None,
        limit: int,
        oldest: str | None = None,
        latest: str | None = None,
        inclusive: bool = False,
    ) -> dict[str, Any]:
        return self.api(
            "conversations.history",
            params={
                "channel": channel,
                "cursor": cursor,
                "limit": limit,
                "oldest": oldest,
                "latest": latest,
                "inclusive": "true" if inclusive else None,
            },
        )

    def conversations_replies(
        self,
        *,
        channel: str,
        ts: str,
        cursor: str | None,
        limit: int,
    ) -> dict[str, Any]:
        return self.api(
            "conversations.replies",
            params={
                "channel": channel,
                "ts": ts,
                "cursor": cursor,
                "limit": limit,
            },
        )

    def auth_test(self) -> dict[str, Any]:
        return self.api("auth.test", http_method="POST")

    def chat_delete(self, *, channel: str, ts: str) -> dict[str, Any]:
        return self.api(
            "chat.delete",
            http_method="POST",
            params={
                "channel": channel,
                "ts": ts,
            },
        )


def clean_params(params: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in params.items() if value is not None}


def parse_retry_after(value: str | None) -> int:
    if not value:
        return 60
    try:
        return max(1, int(value))
    except ValueError:
        return 60


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def default_plan_path() -> str:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    return f"slack-delete-plan-{stamp}.json"


def default_result_path(plan_id: str) -> str:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    return f"slack-delete-result-{plan_id}-{stamp}.json"


def preview_text(text: str | None, limit: int = 160) -> str:
    cleaned = re.sub(r"[\ue000\ue001]", "", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "..."


def channel_id_from_match(match: dict[str, Any]) -> str | None:
    channel = match.get("channel")
    if isinstance(channel, dict):
        return channel.get("id")
    if isinstance(channel, str):
        return channel
    return None


def channel_name_from_match(match: dict[str, Any]) -> str | None:
    channel = match.get("channel")
    if isinstance(channel, dict):
        return channel.get("name")
    return None


def lookup_ts_from_match(match: dict[str, Any]) -> str | None:
    return match.get("thread_ts") or match.get("ts")


def summarize_match(match: dict[str, Any]) -> dict[str, Any]:
    return {
        "channel_id": channel_id_from_match(match),
        "channel_name": channel_name_from_match(match),
        "match_ts": match.get("ts"),
        "lookup_ts": lookup_ts_from_match(match),
        "user": match.get("user"),
        "username": match.get("username"),
        "permalink": match.get("permalink"),
        "text": preview_text(match.get("text")),
    }


def summarize_message(message: dict[str, Any]) -> dict[str, Any]:
    return {
        "ts": message.get("ts"),
        "thread_ts": message.get("thread_ts"),
        "user": message.get("user"),
        "username": message.get("username"),
        "bot_id": message.get("bot_id"),
        "subtype": message.get("subtype"),
        "reply_count": message.get("reply_count"),
        "text": preview_text(message.get("text")),
    }


def fetch_thread_messages(
    client: SlackClient,
    *,
    channel_id: str,
    ts: str,
    limit: int,
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        response = client.conversations_replies(
            channel=channel_id,
            ts=ts,
            cursor=cursor,
            limit=limit,
        )
        messages.extend(response.get("messages") or [])
        cursor = ((response.get("response_metadata") or {}).get("next_cursor") or "").strip()
        if not cursor:
            return messages


def merge_group(target: dict[str, Any], source: dict[str, Any]) -> None:
    seen_matches = {(m.get("channel_id"), m.get("match_ts")) for m in target["matches"]}
    for match in source["matches"]:
        key = (match.get("channel_id"), match.get("match_ts"))
        if key not in seen_matches:
            target["matches"].append(match)
            seen_matches.add(key)

    seen_messages = {message.get("ts") for message in target["messages"]}
    for message in source["messages"]:
        if message.get("ts") not in seen_messages:
            target["messages"].append(message)
            seen_messages.add(message.get("ts"))

    if not target.get("channel_name"):
        target["channel_name"] = source.get("channel_name")
    target["fetch_errors"].extend(source.get("fetch_errors") or [])


def build_plan(
    *,
    query: str,
    matches: list[dict[str, Any]],
    client: SlackClient,
    fetch_threads: bool,
    thread_limit: int,
) -> dict[str, Any]:
    groups_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    thread_cache: dict[tuple[str, str], tuple[str, list[dict[str, Any]], list[dict[str, str]]]] = {}

    for match in matches:
        channel_id = channel_id_from_match(match)
        lookup_ts = lookup_ts_from_match(match)
        if not channel_id or not lookup_ts:
            continue

        match_summary = summarize_match(match)
        messages: list[dict[str, Any]] = []
        fetch_errors: list[dict[str, str]] = []
        root_ts = lookup_ts

        if fetch_threads:
            cache_key = (channel_id, lookup_ts)
            if cache_key not in thread_cache:
                try:
                    raw_messages = fetch_thread_messages(
                        client,
                        channel_id=channel_id,
                        ts=lookup_ts,
                        limit=thread_limit,
                    )
                    cached_root_ts = str(raw_messages[0].get("ts") or lookup_ts) if raw_messages else lookup_ts
                    cached_messages = [
                        summarize_message(message) for message in raw_messages if message.get("ts")
                    ]
                    thread_cache[cache_key] = (cached_root_ts, cached_messages, [])
                except SlackApiError as exc:
                    thread_cache[cache_key] = (
                        lookup_ts,
                        [],
                        [
                            {
                                "lookup_ts": lookup_ts,
                                "error": exc.error,
                            }
                        ],
                    )
            root_ts, messages, fetch_errors = thread_cache[cache_key]
        else:
            messages = [
                {
                    "ts": lookup_ts,
                    "thread_ts": match.get("thread_ts"),
                    "user": match.get("user"),
                    "username": match.get("username"),
                    "bot_id": match.get("bot_id"),
                    "subtype": match.get("subtype"),
                    "reply_count": match.get("reply_count"),
                    "text": preview_text(match.get("text")),
                }
            ]

        group = {
            "channel_id": channel_id,
            "channel_name": channel_name_from_match(match),
            "root_ts": root_ts,
            "matches": [match_summary],
            "messages": messages,
            "fetch_errors": fetch_errors,
        }

        key = (channel_id, root_ts)
        if key in groups_by_key:
            merge_group(groups_by_key[key], group)
        else:
            groups_by_key[key] = group

    groups = sorted(groups_by_key.values(), key=lambda item: (item["channel_id"], item["root_ts"]))
    for group in groups:
        group["matches"] = sorted(group["matches"], key=lambda item: str(item.get("match_ts") or ""))
        group["messages"] = sorted(group["messages"], key=lambda item: str(item.get("ts") or ""))

    plan = {
        "schema_version": 1,
        "created_at": utc_now(),
        "query": query,
        "mode": "frozen-delete-plan",
        "groups": groups,
        "notes": [
            "Deletion is not run by this file being created.",
            "Delete order is thread replies first, then each top-level/root message.",
            "Groups with fetch_errors or no messages are skipped by the delete command.",
        ],
    }
    plan["plan_id"] = compute_plan_id(plan)
    return plan


def build_plan_from_messages(
    *,
    query: str,
    channel_id: str,
    channel_name: str | None,
    messages: list[dict[str, Any]],
    client: SlackClient,
    fetch_threads: bool,
    thread_limit: int,
) -> dict[str, Any]:
    matches = []
    for message in messages:
        if not message.get("ts"):
            continue
        match = dict(message)
        match["channel"] = {"id": channel_id, "name": channel_name or channel_id}
        matches.append(match)

    return build_plan(
        query=query,
        matches=matches,
        client=client,
        fetch_threads=fetch_threads,
        thread_limit=thread_limit,
    )


def compute_plan_id(plan: dict[str, Any]) -> str:
    canonical_groups = []
    for group in sorted(plan.get("groups") or [], key=lambda item: (item.get("channel_id"), item.get("root_ts"))):
        messages = sorted({message.get("ts") for message in group.get("messages") or [] if message.get("ts")})
        canonical_groups.append(
            {
                "channel_id": group.get("channel_id"),
                "root_ts": group.get("root_ts"),
                "messages": messages,
                "fetch_errors": group.get("fetch_errors") or [],
            }
        )
    payload = json.dumps(canonical_groups, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def deletion_targets(plan: dict[str, Any]) -> list[dict[str, str]]:
    targets: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for group in plan.get("groups") or []:
        if group.get("fetch_errors") or not group.get("messages"):
            continue
        channel_id = group["channel_id"]
        root_ts = group["root_ts"]
        messages = [message for message in group["messages"] if message.get("ts")]

        replies = sorted(
            [message for message in messages if message["ts"] != root_ts],
            key=lambda message: message["ts"],
            reverse=True,
        )
        ordered = replies + [message for message in messages if message["ts"] == root_ts]

        for message in ordered:
            key = (channel_id, message["ts"])
            if key in seen:
                continue
            seen.add(key)
            targets.append(
                {
                    "channel_id": channel_id,
                    "channel_name": group.get("channel_name") or "",
                    "root_ts": root_ts,
                    "ts": message["ts"],
                    "is_root": str(message["ts"] == root_ts).lower(),
                    "text": message.get("text") or "",
                }
            )

    return targets


def collect_search_matches(client: SlackClient, args: argparse.Namespace) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for page in range(1, args.pages + 1):
        response = client.search_messages(
            args.query,
            count=args.count,
            page=page,
            sort=args.sort,
            sort_dir=args.sort_dir,
            team_id=args.team_id,
        )
        messages = response.get("messages") or {}
        matches.extend(messages.get("matches") or [])

        paging = messages.get("paging") or messages.get("pagination") or {}
        page_count = int(paging.get("pages") or paging.get("page_count") or page)
        if page >= page_count:
            break

    return matches


def message_matches_scan(message: dict[str, Any], args: argparse.Namespace, own_bot_id: str | None) -> bool:
    text = message.get("text") or ""
    haystack = text if args.case_sensitive else text.lower()

    if args.only_own_bot and own_bot_id and message.get("bot_id") != own_bot_id:
        return False
    if args.user and message.get("user") != args.user:
        return False
    if args.bot_id and message.get("bot_id") != args.bot_id:
        return False
    if args.contains:
        needles = args.contains if args.case_sensitive else [needle.lower() for needle in args.contains]
        if not all(needle in haystack for needle in needles):
            return False
    if args.regex:
        flags = 0 if args.case_sensitive else re.IGNORECASE
        if not re.search(args.regex, text, flags=flags):
            return False
    return True


def collect_scan_matches(
    client: SlackClient,
    args: argparse.Namespace,
    *,
    own_bot_id: str | None,
) -> dict[str, list[dict[str, Any]]]:
    matches_by_channel: dict[str, list[dict[str, Any]]] = {}

    for channel_id in args.channels:
        cursor: str | None = None
        matches_by_channel[channel_id] = []
        pages_read = 0

        while True:
            response = client.conversations_history(
                channel=channel_id,
                cursor=cursor,
                limit=args.history_limit,
                oldest=args.oldest,
                latest=args.latest,
                inclusive=args.inclusive,
            )
            pages_read += 1
            for message in response.get("messages") or []:
                if message_matches_scan(message, args, own_bot_id):
                    matches_by_channel[channel_id].append(message)

            cursor = ((response.get("response_metadata") or {}).get("next_cursor") or "").strip()
            if not cursor or (args.max_pages and pages_read >= args.max_pages):
                break

    return matches_by_channel


def print_plan_summary(plan: dict[str, Any], *, file_path: str | None = None, wrote: bool = False) -> None:
    targets = deletion_targets(plan)
    skipped = [
        group
        for group in plan.get("groups") or []
        if group.get("fetch_errors") or not group.get("messages")
    ]
    if file_path:
        label = "Wrote plan" if wrote else "Plan file"
        print(f"{label}: {file_path}")
    print(f"Plan id: {plan['plan_id']}")
    print(f"Thread roots: {len(plan.get('groups') or [])}")
    print(f"Messages queued for deletion: {len(targets)}")
    if skipped:
        print(f"Skipped groups needing attention: {len(skipped)}")
    print()
    print("Review the JSON plan, then delete with:")
    print(f"  SLACK_TOKEN=... python3 slack_delete_tool.py delete {file_path or '<plan.json>'} --confirm {plan['plan_id']}")


def write_json(path: str, payload: dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")


def read_json(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def token_from_env(args: argparse.Namespace) -> str:
    token = os.environ.get(args.token_env)
    if not token:
        raise SystemExit(f"Missing Slack token. Set {args.token_env}=xoxp-or-xoxb-token.")
    return token


def token_kind(token: str) -> str:
    if token.startswith("xoxp-"):
        return "user"
    if token.startswith("xoxb-"):
        return "bot"
    if token.startswith("xapp-"):
        return "app"
    if token.startswith("xwfp-"):
        return "workflow"
    return "unknown"


def require_user_token_for_search(token: str) -> None:
    kind = token_kind(token)
    if kind == "user":
        return
    if kind == "bot":
        raise SystemExit(
            "The search command uses Slack search.messages, which rejects bot tokens (xoxb-...). "
            "Create/use a user OAuth token (xoxp-...) for admin-user deletion, or use scan for bot-owned messages only."
        )
    raise SystemExit(f"The search command requires a Slack user token (xoxp-...), got token type: {kind}.")


def run_search(args: argparse.Namespace) -> int:
    if args.count < 1 or args.count > MAX_SEARCH_COUNT:
        raise SystemExit(f"--count must be between 1 and {MAX_SEARCH_COUNT}")
    if args.pages < 1:
        raise SystemExit("--pages must be at least 1")
    if args.thread_limit < 1:
        raise SystemExit("--thread-limit must be at least 1")

    token = token_from_env(args)
    require_user_token_for_search(token)
    client = SlackClient(token, timeout=args.timeout, retries=args.retries)
    matches = collect_search_matches(client, args)
    plan = build_plan(
        query=args.query,
        matches=matches,
        client=client,
        fetch_threads=not args.skip_thread_fetch,
        thread_limit=args.thread_limit,
    )
    out = args.out or default_plan_path()
    write_json(out, plan)
    print_plan_summary(plan, file_path=out, wrote=True)
    return 0


def run_scan(args: argparse.Namespace) -> int:
    if args.history_limit < 1 or args.history_limit > 999:
        raise SystemExit("--history-limit must be between 1 and 999")
    if args.thread_limit < 1:
        raise SystemExit("--thread-limit must be at least 1")
    if not (args.contains or args.regex or args.user or args.bot_id or args.all):
        raise SystemExit("Refusing to scan without a filter. Pass --contains, --regex, --user, --bot-id, or --all.")
    if args.only_own_bot and args.bot_id:
        raise SystemExit("--only-own-bot and --bot-id are mutually exclusive")

    client = SlackClient(token_from_env(args), timeout=args.timeout, retries=args.retries)
    own_bot_id: str | None = None
    auth: dict[str, Any] = {}
    if args.only_own_bot:
        auth = client.auth_test()
        own_bot_id = auth.get("bot_id")
        if not own_bot_id:
            raise SystemExit("The token did not report a bot_id. Use --no-only-own-bot or pass --bot-id explicitly.")

    matches_by_channel = collect_scan_matches(client, args, own_bot_id=own_bot_id)
    query = scan_query_description(args, own_bot_id)
    combined_plan = {
        "schema_version": 1,
        "created_at": utc_now(),
        "query": query,
        "mode": "frozen-delete-plan",
        "groups": [],
        "notes": [
            "Deletion is not run by this file being created.",
            "Delete order is thread replies first, then each top-level/root message.",
            "This plan was built by scanning conversations.history, not search.messages.",
            "Bot tokens can delete only messages posted by that bot.",
        ],
    }

    for channel_id, messages in matches_by_channel.items():
        channel_plan = build_plan_from_messages(
            query=query,
            channel_id=channel_id,
            channel_name=channel_id,
            messages=messages,
            client=client,
            fetch_threads=not args.skip_thread_fetch,
            thread_limit=args.thread_limit,
        )
        if args.only_own_bot and own_bot_id:
            restrict_plan_messages_to_bot(channel_plan, own_bot_id)
        for group in channel_plan["groups"]:
            existing = next(
                (
                    item
                    for item in combined_plan["groups"]
                    if item["channel_id"] == group["channel_id"] and item["root_ts"] == group["root_ts"]
                ),
                None,
            )
            if existing:
                merge_group(existing, group)
            else:
                combined_plan["groups"].append(group)

    combined_plan["groups"] = sorted(
        combined_plan["groups"],
        key=lambda item: (item["channel_id"], item["root_ts"]),
    )
    if auth:
        combined_plan["auth"] = {
            "team_id": auth.get("team_id"),
            "user_id": auth.get("user_id"),
            "bot_id": auth.get("bot_id"),
            "user": auth.get("user"),
        }
    combined_plan["plan_id"] = compute_plan_id(combined_plan)

    out = args.out or default_plan_path()
    write_json(out, combined_plan)
    print_plan_summary(combined_plan, file_path=out, wrote=True)
    return 0


def run_doctor(args: argparse.Namespace) -> int:
    token = token_from_env(args)
    kind = token_kind(token)
    print(f"Token type: {kind}")

    client = SlackClient(token, timeout=args.timeout, retries=args.retries)
    auth = client.auth_test()
    print(f"Workspace: {auth.get('team')} ({auth.get('team_id')})")
    print(f"Authed user: {auth.get('user')} ({auth.get('user_id')})")
    if auth.get("bot_id"):
        print(f"Bot id: {auth.get('bot_id')}")

    print()
    if kind == "user":
        print("Use this token with `search` for the admin-user deletion workflow.")
        print("The token still needs user scopes: search:read, chat:write, and relevant *:history scopes.")
    elif kind == "bot":
        print("This token cannot use Slack workspace search and cannot delete arbitrary users' messages.")
        print("Use `scan` only for bot-owned messages, or create a user OAuth token (xoxp-) for admin-user deletion.")
    else:
        print("This token type is not supported for this deletion workflow.")
    return 0


def restrict_plan_messages_to_bot(plan: dict[str, Any], bot_id: str) -> None:
    filtered_groups = []
    for group in plan.get("groups") or []:
        messages = [message for message in group.get("messages") or [] if message.get("bot_id") == bot_id]
        if not messages:
            continue
        group["messages"] = messages
        group.setdefault("notes", []).append(f"Filtered to messages posted by bot_id {bot_id}.")
        filtered_groups.append(group)
    plan["groups"] = filtered_groups


def scan_query_description(args: argparse.Namespace, own_bot_id: str | None) -> str:
    parts = [f"scan channels={','.join(args.channels)}"]
    if args.contains:
        parts.append("contains=" + ",".join(args.contains))
    if args.regex:
        parts.append(f"regex={args.regex}")
    if args.user:
        parts.append(f"user={args.user}")
    if args.bot_id:
        parts.append(f"bot_id={args.bot_id}")
    if args.only_own_bot:
        parts.append(f"only_own_bot={own_bot_id}")
    if args.oldest:
        parts.append(f"oldest={args.oldest}")
    if args.latest:
        parts.append(f"latest={args.latest}")
    if args.all:
        parts.append("all=true")
    return " ".join(parts)


def run_show(args: argparse.Namespace) -> int:
    plan = read_json(args.plan)
    expected = compute_plan_id(plan)
    if plan.get("plan_id") != expected:
        raise SystemExit(f"Plan id mismatch: file has {plan.get('plan_id')}, computed {expected}")
    print_plan_summary(plan, file_path=args.plan)
    print()
    print("Deletion order:")
    for index, target in enumerate(deletion_targets(plan), start=1):
        channel = target["channel_name"] or target["channel_id"]
        kind = "root" if target["is_root"] == "true" else "reply"
        print(f"{index:>3}. #{channel} {target['ts']} ({kind}) {target['text']}")
    return 0


def run_delete(args: argparse.Namespace) -> int:
    plan = read_json(args.plan)
    expected = compute_plan_id(plan)
    if plan.get("plan_id") != expected:
        raise SystemExit(f"Plan id mismatch: file has {plan.get('plan_id')}, computed {expected}")
    if args.confirm != expected:
        raise SystemExit(f"Refusing to delete. Pass --confirm {expected} for this exact plan.")

    targets = deletion_targets(plan)
    if args.dry_run:
        print(f"Dry run: {len(targets)} messages would be deleted.")
        return run_show(args)

    token = token_from_env(args)
    kind = token_kind(token)
    if kind == "bot":
        print("Using a bot token. Slack will only delete messages posted by this bot.")
    elif kind == "user":
        print("Using a user token. Slack will delete only messages this user is allowed to delete.")
    else:
        print(f"Using token type {kind}. Slack may reject delete calls for this workflow.")

    client = SlackClient(token, timeout=args.timeout, retries=args.retries)
    results: list[dict[str, Any]] = []

    for index, target in enumerate(targets, start=1):
        label = "root" if target["is_root"] == "true" else "reply"
        print(f"Deleting {index}/{len(targets)} {target['channel_id']} {target['ts']} ({label})")
        try:
            response = client.chat_delete(channel=target["channel_id"], ts=target["ts"])
            results.append({"target": target, "ok": True, "response": response})
        except SlackApiError as exc:
            results.append(
                {
                    "target": target,
                    "ok": False,
                    "error": exc.error,
                    "response": exc.response,
                }
            )
            if args.stop_on_error:
                break
        if args.pause > 0:
            time.sleep(args.pause)

    payload = {
        "schema_version": 1,
        "created_at": utc_now(),
        "plan_id": expected,
        "plan_file": args.plan,
        "results": results,
    }
    out = args.out or default_result_path(expected)
    write_json(out, payload)

    failures = [result for result in results if not result["ok"]]
    print(f"Wrote result: {out}")
    print(f"Deleted: {len(results) - len(failures)}")
    print(f"Failed: {len(failures)}")
    return 1 if failures else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create an approved Slack message deletion plan, then delete top-level messages and thread replies.",
    )
    parser.add_argument("--token-env", default="SLACK_TOKEN", help="Environment variable containing the Slack token.")
    parser.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout in seconds.")
    parser.add_argument("--retries", type=int, default=3, help="Retries for Slack rate limits.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor = subparsers.add_parser("doctor", help="Identify the Slack token and print the supported workflow.")
    doctor.set_defaults(func=run_doctor)

    search = subparsers.add_parser("search", help="Search Slack and write a frozen deletion plan.")
    search.add_argument("query", help="Slack search query, e.g. 'from:<@U123> in:general error text'.")
    search.add_argument("--out", help="Path to write the JSON deletion plan.")
    search.add_argument("--count", type=int, default=20, help="Results per search page. Max 100.")
    search.add_argument("--pages", type=int, default=1, help="Number of search pages to collect.")
    search.add_argument("--sort", choices=["score", "timestamp"], default="timestamp")
    search.add_argument("--sort-dir", choices=["asc", "desc"], default="desc")
    search.add_argument("--team-id", help="Workspace team id, required for org-level tokens.")
    search.add_argument("--thread-limit", type=int, default=DEFAULT_THREAD_LIMIT, help="conversations.replies page size.")
    search.add_argument(
        "--skip-thread-fetch",
        action="store_true",
        help="Only queue matched messages. This does not expand threads.",
    )
    search.set_defaults(func=run_search)

    scan = subparsers.add_parser("scan", help="Scan known channel IDs with conversations.history and write a plan.")
    scan.add_argument("channels", nargs="+", help="Channel IDs to scan, e.g. C123 G123 D123.")
    scan.add_argument("--out", help="Path to write the JSON deletion plan.")
    scan.add_argument("--contains", action="append", help="Require this text in the message. Can be repeated.")
    scan.add_argument("--regex", help="Require this Python regex to match the message text.")
    scan.add_argument("--user", help="Require this Slack user ID on the matched message.")
    scan.add_argument("--bot-id", help="Require this Slack bot_id on the matched message.")
    scan.add_argument(
        "--only-own-bot",
        dest="only_own_bot",
        action="store_true",
        default=True,
        help="Only plan messages posted by the authenticated bot. Default for bot-token deletion.",
    )
    scan.add_argument(
        "--no-only-own-bot",
        dest="only_own_bot",
        action="store_false",
        help="Do not restrict matches to the authenticated bot.",
    )
    scan.add_argument("--all", action="store_true", help="Match every message visible in the scan window.")
    scan.add_argument("--case-sensitive", action="store_true", help="Make --contains and --regex case-sensitive.")
    scan.add_argument("--oldest", help="Only scan messages after this Slack timestamp.")
    scan.add_argument("--latest", help="Only scan messages before this Slack timestamp.")
    scan.add_argument("--inclusive", action="store_true", help="Include messages matching oldest/latest exactly.")
    scan.add_argument("--history-limit", type=int, default=100, help="conversations.history page size. Max 999.")
    scan.add_argument("--max-pages", type=int, help="Stop after this many history pages per channel.")
    scan.add_argument("--thread-limit", type=int, default=DEFAULT_THREAD_LIMIT, help="conversations.replies page size.")
    scan.add_argument(
        "--skip-thread-fetch",
        action="store_true",
        help="Only queue matched messages. This does not expand threads.",
    )
    scan.set_defaults(func=run_scan)

    show = subparsers.add_parser("show", help="Show a deletion plan and the exact delete order.")
    show.add_argument("plan")
    show.set_defaults(func=run_show)

    delete = subparsers.add_parser("delete", help="Delete every message in an approved plan.")
    delete.add_argument("plan")
    delete.add_argument("--confirm", required=True, help="Plan id printed by search/show.")
    delete.add_argument("--out", help="Path to write deletion results.")
    delete.add_argument("--pause", type=float, default=0.25, help="Seconds to pause between delete calls.")
    delete.add_argument("--stop-on-error", action="store_true", help="Stop after the first failed deletion.")
    delete.add_argument("--dry-run", action="store_true", help="Validate the plan and print what would be deleted.")
    delete.set_defaults(func=run_delete)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except SlackApiError as exc:
        print(f"Slack API error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
