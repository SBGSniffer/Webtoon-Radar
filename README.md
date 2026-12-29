<div align="center">

![Webtoon Radar Banner](assets/banner.svg)

# Webtoon Radar
### Warm Pillow · your cozy WEBTOON radar and voice-lounge companion

[![Discord Bot | Warm Pillow](https://img.shields.io/badge/DISCORD_BOT%20%7C%20WARM_PILLOW-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://discord.com/)

[![Status | 24/7 Voice Keeper](https://img.shields.io/badge/STATUS%20%7C%2024%2F7_VOICE_KEEPER-F59E0B?style=for-the-badge&logo=discord&logoColor=white)](#the-voice-lounge)

[![Powered by | discord.py](https://img.shields.io/badge/POWERED_BY%20%7C%20DISCORD.PY-5865F2?style=for-the-badge&logo=python&logoColor=white)](https://discordpy.readthedocs.io/)

[![Read on | WEBTOON](https://img.shields.io/badge/READ_ON%20%7C%20WEBTOON-00D564?style=for-the-badge&logo=webtoon&logoColor=white)](https://www.webtoons.com/)

</div>

Meet **Warm Pillow**, the soft-spoken heart of Webtoon Radar. While Couch
Warmer keeps the other watch, Warm Pillow tends Lunar Star's reading shelf:
scanning for fresh chapters and creator posts, sharing the good news, and
keeping a seat warm in the voice lounge.

## Features & Commands

### A little radar for new stories

- Checks tracked WEBTOON series and Instagram creators every hour.
- Follows WEBTOON in Indonesian or English, with language detection from the
  series link or a manual choice.
- Remembers the latest episode and post when a tracker is added, so only new
  updates get announced.
- Shares polished Components v2 cards with artwork, links, and optional role
  pings. Send updates to text channels, forums, or existing threads, with an
  optional discussion thread for each channel post.
- Translates creator captions into English when possible.

### The reading shelf

| Command | What it does |
| --- | --- |
| `/tracker add` | Follow a WEBTOON series, with an optional Instagram creator and announcement destination. |
| `/tracker list` | See the series and creators on the shelf. |
| `/tracker remove` | Make room by removing a tracker. |
| `/tracker run` | Preview the latest updates, sync new ones, or backfill WEBTOON episodes from a chosen episode. |

### The voice lounge

Warm Pillow keeps a quiet, self-deaf presence in the configured voice room,
sends silence keepalives, and reconnects after a dropped session. If a voice
connection keeps failing, it tries alternate Discord regions. Room resets,
voice outages, and unexpected downtime can reach the log channel and owners.

| Command | What it does |
| --- | --- |
| `/admin join` | Join your current voice channel and keep that seat saved. |
| `/admin leave` | Leave voice and clear the saved seat. |
| `/admin test_alert` | Send a sample downtime or voice alert to check alert delivery. |

### A helpful little companion

- `/whois` introduces Warm Pillow and points to the reading shelf.
- `/ping` checks the Discord connection and API response.
- **Translate to English** privately translates a message.
- **Edit Bot Message** opens an editor for a message Warm Pillow sent.
- Reply to one of Warm Pillow's messages with `!edit <new text>` to update it.
- Cleans up a discussion thread when its parent message is deleted.

### Admin corner

| Command | What it does |
| --- | --- |
| `/admin activity` | Set or clear the bot's status, with optional custom text, artwork, or streaming link. |
| `/admin edit_template` | Customize WEBTOON and creator announcement wording. |
| `/admin reset_template` | Restore announcement wording to its cozy defaults. |
| `/admin status` | Check uptime, memory, connection, voice, and tracker status. |
| `/admin sysinfo` | View available CPU, memory, temperature, and disk details. |
| `/admin logs` | Peek at recent bot logs. |
| `/admin backup` | Get a backup of tracker, state, and template data. |
| `/admin restart` | Refresh bot features without leaving the voice connection. |
| `/admin hard_restart` | Restart the bot process. |
| `/admin set_ig_session` | Update the Instagram session. |
| `/admin pull_update` | Fetch the latest bot update and restart when needed. |

Administrative actions are reserved for the appropriate server managers or
bot owners.

## The vibe

Fresh chapters, creator moments, thoughtful notifications, and a steady
companion on the voice couch—Webtoon Radar keeps the reading routine feeling
warm, tidy, and a little more magical. 🛋️✨

---

Webtoon Radar is an independent fan project and is not affiliated with,
endorsed by, or sponsored by WEBTOON or Instagram. All trademarks and content
belong to their respective owners.
