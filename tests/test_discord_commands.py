"""The Discord command table (routers/discord_commands.py) and the endpoint
around it: every command has a handler and a help line, the definitions are
ones Discord accepts, team arguments resolve, autocomplete answers, a slow
command is deferred, and an attachment goes out as multipart.

Handlers are stubbed where they would read league data.

    venv/bin/python3 tests/test_discord_commands.py
"""
from __future__ import annotations

import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import routers.discord as d  # noqa: E402
import routers.discord_commands as C  # noqa: E402
import routers.discord_league as L  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra and not cond else ''}")
    if not cond:
        FAILS.append(name)


def embed(title, url=None):
    e = {"title": title}
    if url:
        e["url"] = url
    return {"type": d.CHANNEL_MESSAGE, "data": {"embeds": [e]}}


print("the table")
rows = [s for c in C.COMMANDS for s in (c.get("subs") or [c])]
check("every command has a handler", all(callable(r.get("run")) for r in rows),
      [r["name"] for r in rows if not callable(r.get("run"))])
check("every listed command has a help line",
      all(r.get("help") for c in C.COMMANDS if c.get("section")
          for r in (c.get("subs") or [c])))
names = [c["name"] for c in C.COMMANDS]
check("names are unique", len(names) == len(set(names)))

print("definitions Discord accepts")
NAME = re.compile(r"^[-_a-z0-9]{1,32}$")


def opts_ok(opts, where):
    seen_optional = False
    for o in opts:
        check(f"{where} {o['name']}: name", bool(NAME.match(o["name"])))
        check(f"{where} {o['name']}: description length", 1 <= len(o["description"]) <= 100)
        if o.get("required"):
            check(f"{where} {o['name']}: required before optional", not seen_optional)
        else:
            seen_optional = True
        check(f"{where} {o['name']}: no private keys",
              not ({"auto", "mine", "run", "help"} & set(o)))
        check(f"{where} {o['name']}: choices or autocomplete, not both",
              not (o.get("choices") and o.get("autocomplete")))
        check(f"{where} {o['name']}: at most 25 choices", len(o.get("choices") or []) <= 25)
    check(f"{where}: at most 25 options", len(opts) <= 25)


defs = C.discord_definitions()
for body in defs:
    if body.get("type") == C.USER_COMMAND:
        check(f"{body['name']}: user command has no description", "description" not in body)
        continue
    check(f"/{body['name']}: name", bool(NAME.match(body["name"])))
    check(f"/{body['name']}: description length", 1 <= len(body["description"]) <= 100)
    for o in body.get("options", []):
        if o["type"] == C.SUB_COMMAND:
            check(f"/{body['name']} {o['name']}: description length", 1 <= len(o["description"]) <= 100)
            opts_ok(o.get("options", []), f"/{body['name']} {o['name']}")
    if not any(o["type"] == C.SUB_COMMAND for o in body.get("options", [])):
        opts_ok(body.get("options", []), f"/{body['name']}")
check("at most 100 chat commands", sum(1 for b in defs if b.get("type") != C.USER_COMMAND) <= 100)

print("team arguments")
check("abbreviation", C.resolve_team("hou") == "HOU")
check("city", C.resolve_team("houston") == "HOU")
check("nickname", C.resolve_team("Rockets") == "HOU")
check("full name", C.resolve_team("Los Angeles Lakers") == "LAL")
try:
    C.resolve_team("xyzzy")
    check("unknown team refused", False)
except C.Bad as e:
    check("unknown team refused", "xyzzy" in str(e))

print("dispatch")
seen = {}
d.roster_response = lambda team: (seen.__setitem__("roster", team), embed("roster"))[1]
d.leaders_response = lambda *a: (seen.__setitem__("leaders", a), embed("leaders"))[1]
C.invoker_team = lambda inv: "PHX" if inv.get("id") == "1" else None
C.thread_team = lambda ch: "BOS" if ch == "thread-bos" else None


def sub(group, name, **kw):
    return {"name": group, "options": [{"name": name, "type": C.SUB_COMMAND,
                                        "options": [{"name": k, "value": v} for k, v in kw.items()]}]}


d.dispatch(sub("team", "roster", team="lakers"), {"id": "1"})
check("a subcommand routes, and its team resolves", seen.get("roster") == "LAL")
d.dispatch(sub("team", "roster"), {"id": "1"})
check("no team means the invoker's team", seen.get("roster") == "PHX")
d.dispatch(sub("team", "roster"), {"id": "1"}, "thread-bos")
check("inside a front office thread, that thread's team", seen.get("roster") == "BOS")
out = d.dispatch(sub("team", "roster"), {"id": "2"})
check("no team and no link: a private ask to pick one",
      out["data"].get("flags") == d.EPHEMERAL and "Pick a team" in out["data"]["content"])
d.dispatch({"name": "leaders", "options": [{"name": "season", "value": "all"},
                                           {"name": "per_game", "value": True}]}, {})
check("/leaders passes scope and per-game", seen.get("leaders") == ("", "all", "", "reg", "pg"),
      seen.get("leaders"))
out = d.dispatch({"name": "nope"}, {})
check("unknown command answered privately", out["data"].get("flags") == d.EPHEMERAL)

print("link buttons")
out = d._with_link_button(embed("x", "https://nbn.today/teams/HOU/"))
btn = out["data"]["components"][0]["components"][0]
check("a public embed with a link gets the button", btn["url"] == "https://nbn.today/teams/HOU/"
      and btn["style"] == 5)
out = d._with_link_button(d._error("nope"))
check("a private error gets none", "components" not in out["data"])
out = d._with_link_button(embed("x"))
check("an embed with no link gets none", "components" not in out["data"])

print("autocomplete")
got = C.autocomplete({"name": "team", "options": [{"name": "picks", "type": C.SUB_COMMAND, "options": [
    {"name": "team", "value": "rock", "focused": True}]}]})
check("team suggestions inside a subcommand", [c["value"] for c in got] == ["HOU"], got)
got = C.autocomplete({"name": "h2h", "options": [{"name": "team1", "value": "", "focused": True}]})
check("an empty box lists teams, capped at Discord's 25", len(got) == 25)
got = C.autocomplete({"name": "leaders", "options": [{"name": "stat", "value": "P", "focused": True}]})
check("an option without a source suggests nothing", got == [])

print("trade lines")
desc = ("**BOS** receives:\n　← Kyrie Irving (from UTA)\n　← Hansen Yang (from UTA)\n"
        "**UTA** receives:\n　← Dennis Schroder (from BOS)")
check("two-team trade reads as one line",
      L._trade_line(desc) == "BOS get Kyrie Irving, Hansen Yang · UTA get Dennis Schroder",
      L._trade_line(desc))

print("endpoint")
d._verify = lambda body, sig, ts: True
app = FastAPI()
app.include_router(d.router)
followed = []


async def fake_follow_up(task, app_id, token):
    followed.append((await task, app_id, token))


d._follow_up = fake_follow_up
d.INLINE_BUDGET = 0.3

with TestClient(app) as client:
    r = client.post("/api/discord/interactions", json={"type": 4, "data": {
        "name": "h2h", "options": [{"name": "team1", "value": "lak", "focused": True}]}})
    check("autocomplete answers with choices", r.json()["type"] == 8
          and r.json()["data"]["choices"][0]["value"] == "LAL", r.json())

    C.COMMANDS.append({"name": "zz-fast", "description": "x", "help": "x", "section": None,
                       "run": lambda c: embed("fast")})
    C.COMMANDS.append({"name": "zz-slow", "description": "x", "help": "x", "section": None,
                       "run": lambda c: (time.sleep(0.8), embed("slow"))[1]})
    C.COMMANDS.append({"name": "zz-file", "description": "x", "help": "x", "section": None,
                       "run": lambda c: {**embed("file"), "_files": [("a.png", b"PNGDATA", "image/png")]}})

    r = client.post("/api/discord/interactions", json={"type": 2, "data": {"name": "zz-fast"}})
    check("a fast command answers inline", r.json()["type"] == 4)
    r = client.post("/api/discord/interactions", json={"type": 2, "application_id": "app",
                                                       "token": "tok", "data": {"name": "zz-slow"}})
    check("a slow command is deferred", r.json()["type"] == 5)
    for _ in range(30):
        if followed:
            break
        time.sleep(0.1)
    check("and its answer follows up on the interaction's webhook",
          followed and followed[0][1:] == ("app", "tok")
          and followed[0][0]["data"]["embeds"][0]["title"] == "slow", followed)
    r = client.post("/api/discord/interactions", json={"type": 2, "data": {"name": "zz-file"}})
    check("an attachment goes out as multipart",
          r.headers["content-type"].startswith("multipart/form-data")
          and b'name="files[0]"; filename="a.png"' in r.content and b"PNGDATA" in r.content
          and b'"attachments": [{"id": 0, "filename": "a.png"}]' in r.content)


print(f"\n{len(FAILS)} failure(s)")
sys.exit(1 if FAILS else 0)
