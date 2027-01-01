"""Regression tests for the join form's Discord notice (routers/misc.py).

What must keep being true:

  * the first message pings the Recruiter role, and only the first;
  * nothing an applicant types can ping anyone;
  * the social handle is in the notice;
  * a long application is split within Discord's limit with nothing lost, and
    a huge one is capped rather than flooding the channel.

    venv/bin/python -m tests.test_join_notice
"""
from __future__ import annotations

from unittest import mock

from routers import misc

SUB = {
    "flags": [], "discord": "newguy", "reddit": "u/newguy",
    "social_platform": "Instagram", "social_handle": "newguy_ig",
    "location": "Boston", "activity_level": "daily", "background": ["2k", "fan"],
    "background_notes": "notes", "teams_interest": "BOS", "team_plan": "win",
    "how_found": "reddit",
}


def test_short_notice():
    [m] = misc._join_messages(SUB)
    assert m["content"].startswith(f"<@&{misc._RECRUITER_ROLE}>")
    assert "Instagram: `newguy_ig`" in m["content"]
    assert m["allowed_mentions"] == {"parse": [], "roles": [misc._RECRUITER_ROLE]}


def test_long_notice_splits_without_loss():
    plan, notes = "p" * 1700, "n" * 1700
    msgs = misc._join_messages({**SUB, "team_plan": plan, "background_notes": notes})
    assert len(msgs) > 1
    assert all(len(m["content"]) <= 2000 for m in msgs)
    joined = "\n".join(m["content"] for m in msgs)
    assert plan in joined and notes in joined and joined.endswith("reddit")


def test_only_first_pings_and_never_everyone():
    msgs = misc._join_messages({**SUB, "team_plan": "@everyone " * 300})
    assert len(msgs) > 1
    assert all(m["allowed_mentions"]["parse"] == [] for m in msgs)
    assert all(m["allowed_mentions"]["roles"] == [] for m in msgs[1:])


def test_huge_notice_is_capped():
    msgs = misc._join_messages({**SUB, "team_plan": "x" * 50_000})
    assert len(msgs) == misc._JOIN_MAX_MESSAGES
    assert "Cut here" in msgs[-1]["content"]


def test_every_message_goes_to_the_shared_queue():
    with mock.patch.object(misc.discord_transport, "send") as send:
        misc._notify_join_discord({**SUB, "team_plan": "p" * 3000})
    assert send.call_count == len(misc._join_messages({**SUB, "team_plan": "p" * 3000}))
    assert all(c.args[0] == misc._DISCORD_JOIN_CHANNEL for c in send.call_args_list)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
