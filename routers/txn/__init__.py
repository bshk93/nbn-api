"""The transaction system, one file per subject.

routers/transactions.py was 11,500 lines. It keeps the routes and the entry
points other routers call (`apply_sign`, `apply_trade`, ...). Everything that
checks or applies a deal is here, and a subject's checks sit beside the code
that applies it.

    models.py         request and result models (SignDetails, TradeIn, CheckResult, ...)
    rules.py          pure rules: scales, min/max salary, raises, exceptions, hard caps
    picks.py          conveyance registration, pick ownership, swaps, protections, Stepien
    ledger.py         loading and appending to the transaction ledger
    caps.py           roster counts, team salary, holds, the room zone, exception funding
    tenure.py         Bird rights and the holds they price
    options.py        options, guarantee dates, the team-option sweep
    releases.py       releases, dead cap, voided contracts
    signing.py        free-agent signings, minimums and proration
    draft_signing.py  signing a drafted player
    extensions.py     extensions
    free_agents.py    renouncing, qualifying offers, the free-agent hold sweeps
    offer_sheets.py   RFA offer sheets
    stash.py          stashing an unsigned pick
    trades.py         trades
    two_way.py        two-way conversions

Imports go one way: later files in that list use earlier ones, and nothing here
imports transactions.py. transactions.py re-exports every name, so
`routers.transactions.<name>` works wherever the code lives.

In a test, stub a name by assigning to the transactions module
(`tx.load_player_bios = ...`). It forwards the assignment to every file here
that has the name. Assigning to one of these files instead changes that file
only. A new file has to be added to `_TXN_MODULES` in transactions.py;
tests/test_txn_package.py fails if it isn't.
"""
