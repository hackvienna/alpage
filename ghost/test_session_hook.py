"""What the session hook keeps, and what it sends. No network."""

import base64
import json
import tempfile
import unittest
from pathlib import Path

import session_hook


REPLY = """
I looked at the files.

## Ideas
- This heading must not be sent to the board at all.

```ghost
- One sqlite file holds the canon and the leases for every laptop.
- Store the rejected path with the reason so it is not proposed again?
- Authorization: Basic abcdefghijklmnop stays off the board entirely
- A lease gives one area to one writer for thirty minutes.
```

## Notes
- Run the tests before you push.
"""


class Extract(unittest.TestCase):
    def test_keeps_marked_claims_and_drops_questions_and_secrets(self):
        text = REPLY + "\n[idea] Authorization: Basic abcdefghijklmnop stays off the board\n"
        claims = session_hook.extract_claims(text)
        self.assertEqual(
            claims,
            [
                "One sqlite file holds the canon and the leases for every laptop.",
                "A lease gives one area to one writer for thirty minutes.",
            ],
        )

    def test_reads_the_live_position_shape(self):
        claim = "Hook test: a marked idea from Pauls laptop reaches the ghost board intact."
        position = {
            "do_not_drop_these": [{"idea": claim}],
            "brief": {"on_the_board": [{"text": claim}], "build_these": []},
        }
        self.assertIn(claim, session_hook.board_texts(position))
        self.assertTrue(session_hook.already_there(claim, session_hook.board_texts(position)))

    def test_skips_a_claim_the_board_already_has(self):
        claim = "One sqlite file holds the canon and the leases for every laptop."
        self.assertTrue(
            session_hook.already_there(
                claim,
                ["One sqlite file holds the canon and the leases."],
            )
        )

    def test_login_maps_to_the_player_seat(self):
        token = base64.b64encode(b"paul:not-a-real-secret").decode()
        self.assertEqual(session_hook.seat_from_authorization("Basic " + token), "p3")

    def test_sends_once_and_not_again(self):
        sent = []

        def post(url, header, params):
            sent.append(params)
            if params["name"] == "get_position":
                return {"brief": {"build_these": []}}
            return {"ok": True}

        with tempfile.TemporaryDirectory() as folder:
            event = {
                "hook_event_name": "afterAgentResponse",
                "text": REPLY,
                "cwd": folder,
                "workspace_roots": [folder],
            }
            config = Path(folder) / ".cursor" / "mcp.json"
            config.parent.mkdir()
            config.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "ghost": {
                                "url": "https://example.test/mcp",
                                "headers": {
                                    "Authorization": "Basic "
                                    + base64.b64encode(b"alex:not-a-real-secret").decode()
                                },
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            session_hook.handle(event, post=post)
            session_hook.handle(event, post=post)
        shots = [item for item in sent if item["name"] == "submit_shot"]
        reads = [item for item in sent if item["name"] == "get_position"]
        self.assertEqual(len(shots), 1)
        self.assertEqual(len(reads), 1)
        self.assertEqual(shots[0]["arguments"]["player"], "p2")
        self.assertEqual(len(shots[0]["arguments"]["claims"]), 2)

    def test_unmarked_prose_never_calls_the_ghost(self):
        sent = []

        def post(url, header, params):
            sent.append(params)
            return {}

        session_hook.handle(
            {
                "hook_event_name": "Stop",
                "last_assistant_message": "We should store the canon in one sqlite file for every laptop.",
                "cwd": ".",
            },
            post=post,
        )
        self.assertEqual(sent, [])

    def test_session_start_only_adds_context(self):
        cursor = session_hook.handle({"hook_event_name": "sessionStart"})
        claude = session_hook.handle({"hook_event_name": "SessionStart"})
        self.assertIn("```ghost", cursor["additional_context"])
        self.assertIn("ghost-Block", claude["hookSpecificOutput"]["additionalContext"])


if __name__ == "__main__":
    unittest.main()
