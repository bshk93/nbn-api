"""`/api/clientlog`: browser errors from members' pages. It is a public write, so
the limits are what's pinned: repeats count, private text is cut, rate and size
caps hold, and only an admin reads it.

    venv/bin/python -m tests.test_client_log
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import routers.client_log as cl  # noqa: E402

cl.LOG_FILE = Path(tempfile.mkdtemp(prefix="nbn-clientlog-")) / "state" / "client-errors.json"
FAILS = []


def check(name, cond):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


app = FastAPI()
app.include_router(cl.router)
client = TestClient(app)
saved = lambda: list(cl._load_json(cl.LOG_FILE, {}).values())


def send(ip="1.1.1.1", **body):
    return client.post("/api/clientlog", json=body, headers={"x-real-ip": ip}).status_code


TOKEN = "0123456789abcdef" * 4
err = {"message": f"x is undefined ada@example.com {TOKEN}", "source": f"https://nbn.today/nav.js?t={TOKEN}",
       "line": 12, "col": 3, "page": "/teams/BOS/", "stack": f"at f (https://nbn.today/nav.js?t={TOKEN}:12:3)"}
check("accepted", send(**err) == 204)
check("a repeat from someone else too", send("2.2.2.2", **err) == 204)
check("one entry, counted twice", len(saved()) == 1 and saved()[0]["count"] == 2)
text = cl.LOG_FILE.read_text()
check("no token, email or IP is stored", not any(s in text for s in (TOKEN, TOKEN[:24], "ada@", "1.1.1.1")))
check("the stack keeps its line number", ":12:3)" in saved()[0]["stack"])
long = "a " * 140 + TOKEN
send(message=long, page="/")
check("a token across the length limit isn't left readable", TOKEN[:10] not in cl.LOG_FILE.read_text())

n = len(saved())
for m in ("Script error.", "TypeError: Failed to fetch", "ResizeObserver loop limit exceeded", ""):
    send(message=m, page="/")
send(message="boom", source="chrome-extension://abc/x.js", page="/")
check("noise is dropped", len(saved()) == n)

check("not JSON is refused", client.post("/api/clientlog", content=b"hi").status_code == 422)
check("a list is refused", client.post("/api/clientlog", content=b"[]").status_code == 422)
check("wrong types don't break it", send(message="odd", line="x", stack=5, page=None) == 204)
check("too big is refused", client.post("/api/clientlog", content=b"x" * 9000).status_code == 413)

codes = [send("3.3.3.3", message=f"e{i}", page="/") for i in range(cl.PER_VISITOR + 1)]
check("a visitor is cut off at the limit", codes[-1] == 429 and codes[-2] == 204)
check("others are not", send("4.4.4.4", message="fine", page="/") == 204)
cl._hits.clear()
codes = [send(f"9.9.{i}.1", message="same", page="/") for i in range(cl.OVERALL + 1)]
check("and there is an overall limit", codes[-1] == 429 and codes[-2] == 204)

cl._hits.clear()
cl.MAX_GROUPS = 5
send(message="newest", page="/")
check("the oldest go past the entry limit", len(saved()) == 5 and any(g["message"] == "newest" for g in saved()))
groups = cl._load_json(cl.LOG_FILE, {})
old = next(k for k, g in groups.items() if g["message"] != "newest")
groups[old]["last"] = "2020-01-01T00:00:00+00:00"
cl.LOG_FILE.write_text(json.dumps(groups))
send(message="newest", page="/")
check("and so does one past 14 days", old not in cl._load_json(cl.LOG_FILE, {}))

check("reading needs a sign-in", client.get("/api/clientlog").status_code == 401)
app.dependency_overrides[cl.require_admin] = lambda: {"name": "ada"}
rows = client.get("/api/clientlog").json()
check("an admin reads it", rows[0]["message"] == "newest")
check("and clears one", client.delete(f"/api/clientlog/{rows[0]['id']}").status_code == 200
      and not any(g["message"] == "newest" for g in saved()))

print("\nFAILED: " + ", ".join(FAILS) if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
