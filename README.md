<div align="center">

![Webtoon Radar Banner](assets/banner.svg)

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![discord.py 2.x](https://img.shields.io/badge/discord.py-2.x-5865F2?logo=discord&logoColor=white)
![MIT License](https://img.shields.io/badge/License-MIT-2ea44f.svg)
![Tests](https://img.shields.io/badge/tests-passing-brightgreen.svg)

</div>

Webtoon Radar is a lightweight, multi-series Discord bot for WEBTOON episode
releases and creator Instagram updates.

## Features

- **Multi-series tracking:** Follow any number of WEBTOON series in **Indonesian
  (`id`) and English (`en`)**, with language detection from the series URL and
  an optional override.
- **Creator updates:** Optionally monitor Instagram creators alongside each
  series, with non-English captions automatically translated into English when
  translation is available using Google Translate with automatic language
  detection.
- **On-demand translation:** Use the **Translate to English** message context
  menu to privately translate a Discord message.
- **Flexible routing:** Send updates to a `TextChannel`, with an optional
  dedicated discussion `Thread`, or create a dedicated `ForumChannel` post.
- **Components v2 cards:** Post structured announcement cards with episode or
  creator details, images, source links, and language badges.
- **Polite polling:** Check update sources serially, with a three-second delay
  between requests.
- **Voice watchdog:** Restore the saved voice connection and monitor it with a
  60-second reconnect watchdog.
- **Admin recovery alerts:** Mirror downtime and voice-channel reset alerts to
  an optional log channel and configured owner/admin direct messages.
- **Administration:** Edit announcement templates and bot messages, configure
  bot activity, and hot-reload or restart the bot.

## Slash commands

| Command | Description |
| --- | --- |
| `/tracker add` | Add a WEBTOON series and optionally an Instagram creator. |
| `/tracker list` | List configured trackers. |
| `/tracker remove` | Remove a tracker. |
| `/tracker run` | Test-post latest updates, sync new updates, or backfill WEBTOON episodes from a chosen episode number. |
| `/whois` | Meet Warm Pillow and find Lunar Star's reading shelf. |
| `/admin restart` | Hot-reload the bot extensions without disconnecting. |
| `/admin hard_restart` | Restart the bot process. |
| `/admin edit_template` | Edit a WEBTOON or Instagram announcement template. |
| `/admin reset_template` | Restore an announcement template to its default. |
| `/admin activity` | Configure the bot's Discord activity. |
| `/admin join` | Join the invoking user's voice channel. |
| `/admin leave` | Leave the current voice channel. |
| `/ping` | Check Gateway and live Discord API latency. |
| `/admin status` | Show uptime, RAM, Gateway, OS, voice, and tracker status. |
| `/admin sysinfo` | Show CPU, temperature, RAM, and disk telemetry. |
| `/admin logs [lines]` | Show the most recent 10–50 log lines ephemerally. |
| `/admin backup` | Download a ZIP backup of tracker and template data. |
| `/admin set_ig_session` | Owner-only update of `IG_SESSIONID`. |
| `/admin pull_update` | Owner-only `git pull --ff-only origin main` and restart. |

Tracker commands are available to server managers. Bot administration commands
require the configured admin or owner role, as appropriate.

### Editing bot messages

Use the **Edit Bot Message** context-menu action on a bot message, or reply to
one with `!edit <new text>`. Editing an announcement also updates the name of
its attached discussion thread when one exists.

Use the **Translate to English** message context-menu action to request a
private translation of any message with text. Instagram cards retain the
original caption and add an English translation when an automatic translation
is available.

## Setup

1. Create a Discord application and bot, then invite it to your server with
   permissions to send messages, use Components v2, create threads and forum
   posts, and connect to voice if you plan to use the voice commands.
2. Enable **Message Content Intent** if you want to use the `!edit` reply
   command and **Server Members Intent** so the bot can find role holders for
   admin alert DMs.
3. Copy `.env.example` to `.env`. Set `DISCORD_BOT_TOKEN` and `ADMIN_ROLE_IDS`
   (or `ADMIN_ROLE_ID`). `OWNER_ROLE_ID` is optional; role IDs may be
   comma-separated. Admin alerts DM every human member with an owner role, or
   every member with an admin role when no owner role is configured, and post
   to `LOG_CHANNEL_ID`. Warm Pillow uses `MOM_ROLE_ID` to override the role
   mentioned as Mom in `/whois`; it defaults to `1585770686763503748`. This
   does not change `OWNER_ROLE_ID`. `GUILD_ID` is optional. `IG_SESSIONID` is
   optional and may help retrieve public Instagram posts. Warm Pillow's
   displayed name comes from the Discord bot profile, not an environment
   setting.
4. Install the dependencies and start the bot:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
py -3.11 -m pip install -r requirements.txt
Copy-Item .env.example .env
py -3.11 bot.py
```

## Ubuntu Server 26.04 local deployment

The repository includes a 100% local systemd and Git receive deployment:

```bash
sudo useradd --system --create-home webtoon-radar
sudo mkdir -p /opt/webtoon-radar
sudo git clone <your-local-repository-url> /opt/webtoon-radar
cd /opt/webtoon-radar
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
sudo cp deploy/webtoon-radar.service /etc/systemd/system/webtoon-radar.service
sudo systemctl daemon-reload
sudo systemctl enable --now webtoon-radar.service
```

For LAN SSH pushes, initialize a bare repository on Ubuntu and install
`deploy/post-receive` as its `hooks/post-receive`:

```bash
sudo -u webtoon-radar mkdir -p /srv/git/webtoon-radar.git
sudo -u webtoon-radar git init --bare /srv/git/webtoon-radar.git
sudo cp deploy/post-receive /srv/git/webtoon-radar.git/hooks/post-receive
sudo chmod 0755 /srv/git/webtoon-radar.git/hooks/post-receive
```

Push locally with:

```bash
git remote add ubuntu ssh://webtoon-radar@ubuntu-host/srv/git/webtoon-radar.git
git push ubuntu main
```

## Adding trackers

Run `/tracker add` with a WEBTOON series-list URL containing a numeric
`title_no` and a destination channel. WEBTOON URLs under `/id/` and `/en/` are
recognized automatically; choose a language override if needed. The bot saves
the current episode as the starting point, so existing episodes are not
announced as new.

To track an Instagram creator too, provide both `instagram_username` and
`instagram_channel`. Choose an optional role mention and whether to create a
discussion thread for text-channel announcements. The current creator post is
also saved as the starting point.

`/tracker run` offers **Latest Update (Test)** and **Sync New Updates** modes.
To replay a series from an older WEBTOON episode, select that series, choose
**Sync New Updates**, and set `start_from` to the first episode to post. Episodes
are announced in ascending order with a two-second pause between posts, and
progress is saved after each episode. The backfill applies to WEBTOON episodes;
an associated Instagram tracker is checked normally afterward.

Tracker records are stored in `data/trackers.json` (initially
`{"trackers": []}`). Episode and post history, voice settings, activity
settings, and the runtime heartbeat are stored in `data/state.json`. Editable
announcement templates are in `data/templates.json`.

## Development

Run the test suite with:

```powershell
pytest tests/
```

## Disclaimer

Webtoon Radar is an independent, unofficial fan project and is not affiliated
with, endorsed by, or sponsored by WEBTOON or Instagram. All trademarks and
content belong to their respective owners.
