#!/usr/bin/env python3
"""Register NBN's Discord slash commands with the Discord API.

Run this once, and again whenever COMMANDS in routers/discord_commands.py
changes. That table holds each command's definition, help line and handler;
this script only sends the definitions to Discord.

Env vars required:
  DISCORD_APP_ID     — the application (client) ID
  DISCORD_BOT_TOKEN  — a bot token for the same application (Bot -> Reset Token)
  DISCORD_GUILD_ID   — optional; if set, registers to that one server (instant).
                       Without it, commands register globally (up to ~1h to appear).

  venv/bin/python register_discord_commands.py
"""

import os
import sys

import httpx

APP_ID    = os.environ["DISCORD_APP_ID"]
BOT_TOKEN = os.environ["DISCORD_BOT_TOKEN"]
GUILD_ID  = os.environ.get("DISCORD_GUILD_ID", "").strip()

# The definitions live with their handlers, in routers/discord_commands.py.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from routers.discord_commands import discord_definitions  # noqa: E402

COMMANDS = discord_definitions()

if GUILD_ID:
    url = f"https://discord.com/api/v10/applications/{APP_ID}/guilds/{GUILD_ID}/commands"
else:
    url = f"https://discord.com/api/v10/applications/{APP_ID}/commands"

# PUT bulk-overwrites the full command set (removes anything not listed).
resp = httpx.put(url, json=COMMANDS,
                 headers={"Authorization": f"Bot {BOT_TOKEN}"}, timeout=30)

print(resp.status_code)
print(resp.text)
if resp.status_code >= 300:
    sys.exit(1)
print(f"\nRegistered {len(COMMANDS)} command(s) "
      + (f"to guild {GUILD_ID}." if GUILD_ID else "globally."))
