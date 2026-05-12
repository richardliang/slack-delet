# Slack Deletion Tool

This repo contains a small, zero-dependency Python CLI for a review-first Slack deletion flow:

1. Search or scan Slack and write a frozen JSON deletion plan.
2. Review the plan locally.
3. Approve that exact plan id to delete matched top-level messages and their thread replies.

The tool does not delete anything during `search`, `scan`, or `show`.

## Token

Set a Slack Web API token in `SLACK_TOKEN`.

Required Slack API capabilities depend on the conversations you touch:

- `search.messages`: user token with `search:read`. Bot tokens are rejected by this endpoint.
- `conversations.history` and `conversations.replies`: history scopes for the channel type, such as `channels:history`, `groups:history`, `im:history`, or `mpim:history`.
- `chat.delete`: `chat:write`. Slack only permits deletion the token is allowed to perform: a bot token can delete messages posted by that bot, while a user token can delete messages that user can delete in Slack.

Slack's `search.messages` method is currently marked legacy by Slack, but it still matches the workflow requested here: search first, review matches, then approve deletion.

Check a token before running a destructive workflow:

```bash
SLACK_TOKEN=xoxp-... python3 slack_delete_tool.py doctor
```

## Admin-User Setup

Slack does not expose a separate Web API method for "admin delete any message." The supported API path is `chat.delete` with a user OAuth token. If your Slack admin account is allowed to delete the target messages in Slack, use a user token for that admin account.

To create one:

1. Go to [api.slack.com/apps](https://api.slack.com/apps) and create or open a Slack app in the target workspace.
2. Open **OAuth & Permissions**.
3. Add **User Token Scopes**:
   - `search:read`
   - `chat:write`
   - `channels:history`
   - `groups:history`
   - `im:history`
   - `mpim:history`
4. Install or reinstall the app to the workspace while signed in as the admin user that should perform deletion.
5. Copy the **User OAuth Token**. It starts with `xoxp-`.
6. Use that token as `SLACK_TOKEN`.

The existing `xoxb-` bot token can stay installed, but it is not the token for deleting arbitrary user messages.

## Usage

Create a deletion plan with the admin user token:

```bash
SLACK_TOKEN=xoxp-... python3 slack_delete_tool.py search 'from:<@U123> in:general "message text"' --count 50 --pages 2 --out plan.json
```

Create a deletion plan with a bot token:

```bash
SLACK_TOKEN=xoxb-... python3 slack_delete_tool.py scan C123456789 --contains 'message text' --oldest 1714521600.000000 --out plan.json
```

The `scan` command requires channel IDs because bot tokens cannot use Slack workspace search. By default, it calls `auth.test`, discovers the authenticated bot's `bot_id`, and only queues messages posted by that bot. This avoids planning deletes Slack will reject with `cant_delete_message`.

Review it:

```bash
python3 slack_delete_tool.py show plan.json
```

Delete exactly that plan:

```bash
SLACK_TOKEN=xoxp-... python3 slack_delete_tool.py delete plan.json --confirm <plan_id>
```

The delete command removes thread replies first and the top-level/root message last. It writes a result JSON file with every successful and failed deletion.

## Notes

- Search results are deduplicated into thread roots after `conversations.replies` expands each match.
- Bot-token scans are deduplicated the same way, but only bot-authored messages are queued by default. Human replies in a thread cannot be deleted with a bot token.
- Groups that fail thread expansion are skipped by deletion instead of being partially deleted.
- Use `--skip-thread-fetch` only when you intentionally want to delete matched messages without expanding threads.
- Use `--dry-run` on `delete` to validate the confirmation and print the deletion order without calling `chat.delete`.
