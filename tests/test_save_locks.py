"""Two saves at once can't lose one, and two transactions can't both pass the
same check.

members.json is loaded, changed and saved whole by about a dozen endpoints. Each
has to hold `auth._members_lock` from the load to the save, or the later save
writes over the earlier one. The transaction endpoints have the same shape: the
checks must run under `_txn_lock` with the write they clear, or two submits in
the same second both pass on the same cap room.

Most of this is read from the source, because a race can't be tested for
reliably and a new endpoint should fail here the day it's written.

Run: venv/bin/python -m tests.test_save_locks
"""
import ast
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from routers import auth  # noqa: E402

FAILS = []


def check(label, ok):
    print(f"  [{'ok' if ok else 'FAIL'}] {label}")
    if not ok:
        FAILS.append(label)


def _name(node):
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""


def _calls(node, wanted):
    return [n for n in ast.walk(node) if isinstance(n, ast.Call) and wanted(_name(n.func))]


def _locked(fn, lock):
    """Every node of `fn` inside a `with <lock>:`."""
    return {id(n) for w in ast.walk(fn) if isinstance(w, ast.With)
            and any(_name(i.context_expr) == lock for i in w.items)
            for stmt in w.body for n in ast.walk(stmt)}


def _functions(path):
    return [n for n in ast.parse(path.read_text()).body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


print("members.json")
savers = 0
for path in sorted((ROOT / "routers").glob("*.py")):
    for fn in _functions(path):
        saves = _calls(fn, lambda n: n == "save_members")
        if not saves:
            continue
        savers += 1
        inside = _locked(fn, "_members_lock")
        loads = [c for c in _calls(fn, lambda n: n == "load_members") if id(c) in inside]
        check(f"{path.stem}.{fn.name} loads and saves under the lock",
              bool(loads) and all(id(c) in inside for c in saves))
check("every endpoint that saves was found", savers >= 13)

print("\ntransactions")
found = 0
for mod in ("transactions", "waivers"):
    for fn in _functions(ROOT / "routers" / f"{mod}.py"):
        inside = _locked(fn, "_txn_lock")
        if not inside or fn.name.startswith("_"):
            continue
        checks = _calls(fn, lambda n: n == "_run_validation" or n.startswith("_validate_"))
        if checks:
            found += 1
            check(f"{mod}.{fn.name} checks under the lock it writes under",
                  all(id(c) in inside for c in checks))
check("every submit path was found", found >= 14)

print("\ntwo saves at once")
STORE = {"a": {"token": "ta", "roles": []}, "b": {"token": "tb", "roles": []}}


def _slow_load():
    copy = {k: dict(v) for k, v in STORE.items()}
    time.sleep(0.05)
    return copy


def _save(members):
    STORE.clear()
    STORE.update(members)


auth.load_members, auth.save_members, auth.log_write = _slow_load, _save, lambda *a, **k: None
threads = [threading.Thread(target=auth.update_my_profile,
                            args=(auth.MemberSelfUpdate(dob=d), {"name": n, "roles": []}))
           for n, d in (("a", "1990-01-01"), ("b", "1991-01-01"))]
for t in threads:
    t.start()
for t in threads:
    t.join(5)
check("both are kept", STORE["a"].get("dob") == "1990-01-01" and STORE["b"].get("dob") == "1991-01-01")

print("\n" + "=" * 40)
print(f"FAILED ({len(FAILS)}): {FAILS}" if FAILS else "ALL PASS")
sys.exit(1 if FAILS else 0)
