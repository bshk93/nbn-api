"""A stub assigned to routers.transactions reaches all of routers/txn/.

Tests stub data by assigning to the transactions module
(`tx.load_player_bios = ...`). The code that calls it lives in routers/txn/,
where each file holds its own reference to the name. The transactions module
forwards the assignment to each of them (`_ForwardingModule`). If that broke,
a test that believed it was isolated would read, or write, the live data dir.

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

from routers import transactions as tx  # noqa: E402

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


paths = sorted(p for p in (ROOT / "routers" / "txn").glob("*.py") if p.stem != "__init__")
mods = {m.__name__.rsplit(".", 1)[1]: m for m in tx._TXN_MODULES}
check("every file in routers/txn/ is forwarded to", set(mods) == {p.stem for p in paths},
      set(mods) ^ {p.stem for p in paths})

for path in paths:
    tree = ast.parse(path.read_text())
    imports = {(n.module or "").split(".")[-1] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    check(f"{path.name}: does not import transactions.py", "transactions" not in imports)
    mod = mods[path.stem]
    defined = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    missing = sorted(n for n in defined if not hasattr(tx, n))
    check(f"{path.name}: everything it defines is re-exported", not missing, missing)
    # Forwarding goes by name, so a name must mean the same thing in both.
    clash = sorted(n for n, v in vars(mod).items()
                   if not n.startswith("__") and n in vars(tx) and vars(tx)[n] is not v)
    check(f"{path.name}: a name it shares with transactions is the same object", not clash, clash)

found = set().union(*(patched_names(p.read_text()) for p in FILES))
check("found the patched names", len(found) > 20, len(found))
missed = []
for name in sorted(n for n in found if hasattr(tx, n)):
    real, stub = getattr(tx, name), object()
    holders = [m for m in tx._TXN_MODULES if name in vars(m)]
    setattr(tx, name, stub)
    missed += [(m.__name__, name) for m in holders if getattr(m, name) is not stub]
    setattr(tx, name, real)
    missed += [(m.__name__, name, "not restored") for m in holders if getattr(m, name) is not real]
check("a stub assigned to transactions reaches every txn module, and so does undoing it", not missed, missed)

if FAILS:
    print(f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("all checks passed")
