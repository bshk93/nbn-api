# What's installed on the server

Copies of the files the server runs that live outside any checkout, so a
rebuilt box can be set up from this repo. Editing one here changes nothing by
itself: copy it into place, then `sudo systemctl daemon-reload`.

| In this repo | Installed at |
|---|---|
| `*.service`, `*.timer` (repo root) | `/etc/systemd/system/` |
| `server/*.d/*.conf` | `/etc/systemd/system/` (same folder name) |
| `server/nbs-snapshot` | `/usr/local/bin/nbs-snapshot` |

A new timer also needs `sudo systemctl enable --now <name>.timer`.

One job runs from skim's crontab instead of a timer:

```
TZ=America/New_York
0 4 * * * /home/skim/projects/nbn-api/venv/bin/python3 /home/skim/projects/nbn-api/perry_daily.py >> /var/lib/nothing-but-stats/perry-daily.log 2>&1
```

Secrets are not here. The units read them from `/home/skim/projects/nbn-api/.env`
and `~skim/.config/nbn/`.

`tests/test_server_units.py` compares these with the installed copies when it
runs on the server, and skips elsewhere.
