import unittest

import slack_delete_tool as tool


class FakeClient:
    def __init__(self):
        self.calls = []

    def conversations_replies(self, *, channel, ts, cursor, limit):
        self.calls.append((channel, ts, cursor, limit))
        if ts in {"1000.000001", "1000.000002", "1000.000003"}:
            return {
                "ok": True,
                "messages": [
                    {"ts": "1000.000001", "text": "root"},
                    {"ts": "1000.000002", "thread_ts": "1000.000001", "text": "reply 1"},
                    {"ts": "1000.000003", "thread_ts": "1000.000001", "text": "reply 2"},
                ],
            }
        return {"ok": True, "messages": [{"ts": ts, "text": "single"}]}


class SlackDeleteToolTests(unittest.TestCase):
    def test_build_plan_merges_matches_from_same_thread(self):
        matches = [
            {
                "channel": {"id": "C1", "name": "general"},
                "ts": "1000.000002",
                "thread_ts": "1000.000001",
                "text": "reply 1",
            },
            {
                "channel": {"id": "C1", "name": "general"},
                "ts": "1000.000003",
                "thread_ts": "1000.000001",
                "text": "reply 2",
            },
        ]

        plan = tool.build_plan(
            query="test",
            matches=matches,
            client=FakeClient(),
            fetch_threads=True,
            thread_limit=15,
        )

        self.assertEqual(len(plan["groups"]), 1)
        self.assertEqual(plan["groups"][0]["root_ts"], "1000.000001")
        self.assertEqual([message["ts"] for message in plan["groups"][0]["messages"]], [
            "1000.000001",
            "1000.000002",
            "1000.000003",
        ])

    def test_delete_order_replies_before_root(self):
        plan = {
            "groups": [
                {
                    "channel_id": "C1",
                    "channel_name": "general",
                    "root_ts": "1000.000001",
                    "fetch_errors": [],
                    "messages": [
                        {"ts": "1000.000001", "text": "root"},
                        {"ts": "1000.000002", "text": "reply 1"},
                        {"ts": "1000.000003", "text": "reply 2"},
                    ],
                }
            ]
        }

        targets = tool.deletion_targets(plan)

        self.assertEqual([target["ts"] for target in targets], [
            "1000.000003",
            "1000.000002",
            "1000.000001",
        ])
        self.assertEqual(targets[-1]["is_root"], "true")

    def test_plan_id_changes_when_targets_change(self):
        plan = {
            "groups": [
                {
                    "channel_id": "C1",
                    "root_ts": "1000.000001",
                    "fetch_errors": [],
                    "messages": [{"ts": "1000.000001"}],
                }
            ]
        }
        changed = {
            "groups": [
                {
                    "channel_id": "C1",
                    "root_ts": "1000.000001",
                    "fetch_errors": [],
                    "messages": [{"ts": "1000.000001"}, {"ts": "1000.000002"}],
                }
            ]
        }

        self.assertNotEqual(tool.compute_plan_id(plan), tool.compute_plan_id(changed))

    def test_restrict_plan_messages_to_bot_keeps_only_bot_authored_messages(self):
        plan = {
            "groups": [
                {
                    "channel_id": "C1",
                    "root_ts": "1000.000001",
                    "fetch_errors": [],
                    "messages": [
                        {"ts": "1000.000001", "bot_id": "B1", "text": "root"},
                        {"ts": "1000.000002", "user": "U1", "text": "human reply"},
                        {"ts": "1000.000003", "bot_id": "B1", "text": "bot reply"},
                    ],
                }
            ]
        }

        tool.restrict_plan_messages_to_bot(plan, "B1")

        self.assertEqual([message["ts"] for message in plan["groups"][0]["messages"]], [
            "1000.000001",
            "1000.000003",
        ])

    def test_scan_match_defaults_to_authenticated_bot(self):
        class Args:
            case_sensitive = False
            only_own_bot = True
            user = None
            bot_id = None
            contains = ["deploy"]
            regex = None

        self.assertTrue(
            tool.message_matches_scan(
                {"bot_id": "B1", "text": "Deploy finished"},
                Args,
                "B1",
            )
        )
        self.assertFalse(
            tool.message_matches_scan(
                {"bot_id": "B2", "text": "Deploy finished"},
                Args,
                "B1",
            )
        )

    def test_token_kind_identifies_user_and_bot_tokens(self):
        self.assertEqual(tool.token_kind("xoxp-abc"), "user")
        self.assertEqual(tool.token_kind("xoxb-abc"), "bot")
        self.assertEqual(tool.token_kind("xapp-abc"), "app")
        self.assertEqual(tool.token_kind("not-a-slack-token"), "unknown")

    def test_search_rejects_bot_token_before_api_call(self):
        with self.assertRaises(SystemExit):
            tool.require_user_token_for_search("xoxb-abc")


if __name__ == "__main__":
    unittest.main()
