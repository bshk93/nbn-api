"""routers/txn/ never uses a name a test patches on routers.transactions alone.

Tests stub data by assigning to the transactions module
(`tx.load_player_bios = ...`). Code in routers/txn/ looks names up in its own
module, so it would keep calling the real loader under such a stub, and a test
that believed it was isolated would read, or write, the live data dir. The
package's rule (routers/txn/__init__.py) is that nothing which reaches a
patched name lives there, unless the test patches it in that module as well;
this keeps the rule true as tests add patches.

The patched names are read off the test files themselves, by the aliases
they import routers.transactions under.

    venv/bin/python -m tests.test_txn_package
"""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FAILS = []


def check(name, cond, extra=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {name}{(' — ' + str(extra)) if extra else ''}")
    if not cond:
        FAILS.append(name)


FILES = [*(ROOT / "tests").glob("*.py"), *(ROOT / "picks_conveyance" / "tests").glob("*.py"),
         *(ROOT / "routers").glob("*.py"), *ROOT.glob("*.py")]


def patched_names(s: str, module: str = "transactions", pkg: str = "routers") -> set[str]:
    """The names one file's source patches on `pkg`.`module`."""
    names = set()
    dotted = re.escape(f"{pkg}.{module}")
    aliases = set(re.findall(rf"import {dotted} as (\w+)", s))
    aliases |= set(re.findall(rf"from (?:{re.escape(pkg)}|\.) import {module} as (\w+)", s))
    if re.search(rf"from (?:{re.escape(pkg)}|\.) import {module}\b(?! as)", s):
        aliases.add(module)
    for a in aliases:
        names |= set(re.findall(rf"\b{re.escape(a)}\.([A-Za-z_]\w*)\s*=[^=]", s))
        names |= set(re.findall(r"setattr\(" + re.escape(a) + r",\s*['\"](\w+)", s))
    names |= set(re.findall(rf"patch(?:\.object)?\(['\"]{dotted}\.(\w+)", s))
    # saved = {n: getattr(T, n) for n in ("a", "b")} ... setattr(T, n, f)
    for a in aliases:
        for m in re.finditer(r"getattr\(" + re.escape(a) + r",\s*\w+\)\s+for\s+\w+\s+in\s+\(([^)]*)\)", s):
            names |= set(re.findall(r"['\"](\w+)['\"]", m.group(1)))
    return names


sources = {p: p.read_text() for p in FILES}
patched = {p: patched_names(s) for p, s in sources.items()}
found = set().union(*patched.values())
check("found the patched names", len(found) > 20, len(found))
for path in sorted((ROOT / "routers" / "txn").glob("*.py")):
    used = {n.id for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.Name)}
    bad = sorted((p.name, n) for p, s in sources.items()
                 for n in (used & patched[p]) - patched_names(s, path.stem, "routers.txn"))
    check(f"{path.name}: whatever a test patches on transactions and this uses is patched here too",
          not bad, bad)

if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("all checks passed")
