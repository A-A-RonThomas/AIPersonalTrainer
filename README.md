# AI Personal Trainer

A weekly workout-programming service on an Upper/Lower or Push/Pull/Legs skeleton. It evaluates last week's lifts from Hevy, builds next week's plan, lets you review and edit it in a chat, then pushes the approved plan to Hevy as routines.

All progression math (sets, reps, loads, deloads) is done by a deterministic engine. Claude handles exercise selection, reading your notes, a downgrade-only review of the engine's decisions, and the explanation. Claude runs in **Claude Desktop on a Claude Pro (or higher) subscription** through an MCP server built into this app, so there's no Anthropic API key and no API credits.

## How it works

1. In Claude Desktop, pick **+ → Plugins → Plan next week** (or just say "plan next week"), with any notes like "left shoulder's cranky".
2. Claude calls the app's tools: it syncs your Hevy history, picks exercises from your enabled pool, and reviews the engine's proposed progressions.
3. The week appears in the chat as a card: days, exercises, sets × reps @ load, and what changed from last week.
4. Ask for changes in the chat ("swap the barbell rows", "move Thursday to Friday"). The card is redrawn.
5. Click **Approve & push to Hevy** on the card. This is the only thing that writes to Hevy, and Claude can't trigger it.

The web app handles settings and history: program setup (goal, schedule, days per week), exercise opt-outs and profiles, weight tracking, and read-only plan pages.

## Prerequisites

- Python 3.12+
- PostgreSQL
- [Hevy Pro](https://hevy.com) account (API key from hevy.com/settings?developer)
- Optional: a Garmin watch and a [Garmin Personal API key](https://connect.garmin.com/app/settings/personalApiToken)
- Claude Desktop with a Claude Pro, Max, or Team plan
- Node.js (Claude Desktop launches the `mcp-remote` bridge through `npx`)

## Setup

### 1. Clone and create a virtual environment

```bash
git clone <repo-url>
cd personal-trainer
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\Activate.ps1
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Configure environment variables

```bash
cp .env.example .env
```

Edit `.env`:

```
DATABASE_URL=postgresql://user:password@localhost/personal_trainer
HEVY_API_KEY=your_hevy_api_key_here
GARMIN_API_KEY=
GARMIN_PROFILE=
MCP_ALLOWED_HOSTS=
```

`postgresql://` URLs are automatically switched to the `psycopg` (v3) driver. Leave `MCP_ALLOWED_HOSTS` empty when running locally; see [Running on the home server](#running-on-the-home-server).

### 4. Create the database and run migrations

```bash
createdb personal_trainer
alembic upgrade head
```

### 5. Run the app

```bash
uvicorn app.main:app --reload
```

The web app runs at `http://localhost:8000` and the MCP endpoint at `http://localhost:8000/mcp`. On first run, open the web app and complete **Setup** (goal, schedule, training days, cold start from your Hevy history).

### 6. Connect Claude Desktop

Add the server to Claude Desktop's `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "personal-trainer": {
      "command": "cmd",
      "args": ["/c", "npx", "-y", "mcp-remote", "http://localhost:8000/mcp"]
    }
  }
}
```

On macOS/Linux use `"command": "npx"` and `"args": ["-y", "mcp-remote", "http://localhost:8000/mcp"]`.

Where the file lives:
- **Windows, Microsoft Store install:** `%LOCALAPPDATA%\Claude-Data\claude_<id>\claude_desktop_config.json`. Claude Desktop already keeps its own settings in this file, so add the `mcpServers` key alongside them rather than replacing the file, and quit Claude Desktop first so it doesn't overwrite your edit.
- **Windows, standard install:** `%APPDATA%\Claude\claude_desktop_config.json`
- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`

Fully quit Claude Desktop (from the system tray / menu bar, not just the window) and reopen it. Its log (`main.log` in the Claude logs folder) should say `Connected to personal-trainer`. The app must be running whenever Claude Desktop starts, or the server won't connect until you restart Claude Desktop.

## Usage

| In Claude Desktop | What happens |
|---|---|
| **Plan next week** prompt (profile, notes) | Syncs Hevy, evaluates last week, builds the plan, shows the card |
| **Show this week** prompt | Redraws the current week as a card |
| **Change this week** prompt, or just ask | Swaps exercises or moves days, then redraws the card |
| **Approve** on the card | Pushes the week to Hevy (with a confirm step) |

- When exercise profiles exist, a plan needs one: Claude asks if you didn't say.
- Only the newest card can approve. If the plan changed after a card was drawn, its Approve button is refused, so ask Claude to show the week again.
- Changes after approval show a **Push changes to Hevy** button on the card. Nothing reaches Hevy until you click it.
- Each approved week adds its routines to Hevy. Hevy's API can't delete routines, so remove old weeks' routines by hand in the Hevy app.
- Claude will ask permission the first time it uses each tool. Allowing the planning tools always is safe: they only edit drafts in this app's database.

### Garmin data (optional)

Set `GARMIN_API_KEY`, and set `GARMIN_PROFILE` to the exercise profile of whoever wears the watch.

- **Planning:** Claude sees how your last 7 days of HRV, sleep, and resting heart rate compare with your own previous 28. Poor recovery can turn a progression into a hold. It never makes a week harder.
- **Any other chat:** ask for your steps, calories burned, or sleep ("use my steps from the last week to plan meals") and Claude calls `get_daily_health`. It covers up to 90 days at a time.

Garmin keys last a year at most. When yours expires, create a new one and update `.env`; until then planning carries on without recovery data.

### Morning check: going lighter after a bad night (optional, needs Garmin)

Sync your watch with Garmin Connect, then pick **Morning check** from Claude Desktop's + menu. Claude compares last night's sleep, HRV, and resting heart rate with your previous 28 days. If recovery was bad, it asks whether you want an easier day.

The lighter version keeps the same weights and reps with one set fewer per lift. To switch, click **Use the lighter version** on the card, or open `/today` in the web app (handy on a phone). Only that day's Hevy routine changes, and you can switch back. The routine is marked `(light)`; keep that in the title, because it's how the app knows not to count the session for or against your progression.

### How progression is decided

- Each logged set is scored against the reps the approved plan prescribed that week.
- All sets hit: +1 rep. At the top of the rep range: more load (strength/hypertrophy) or one more set (endurance), with reps reset.
- First session with missed reps: repeat the same weight and reps.
- Missed again the next session at the same prescription, or had to drop the weight on 2+ sets: deload ~10% and reset reps.
- Claude can only make a decision more conservative (progress → hold or deload, hold → deload for pain notes), never pick its own numbers.

## Running on the home server

The app runs as a systemd service on port 8001. The unit file is [deploy/personal-trainer.service](deploy/personal-trainer.service); change its user and paths if yours differ.

First install:

```bash
git clone https://github.com/A-A-RonThomas/AIPersonalTrainer.git ~/AIPersonalTrainer
cd ~/AIPersonalTrainer
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env   # then fill it in
venv/bin/alembic upgrade head
sudo cp deploy/personal-trainer.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now personal-trainer
```

Update:

```bash
cd ~/AIPersonalTrainer
git pull
venv/bin/pip install -r requirements.txt
venv/bin/alembic upgrade head
sudo systemctl restart personal-trainer
```

`/mcp` rejects requests whose Host header isn't localhost (DNS-rebinding protection). To reach it over Tailscale, list the hostnames in `.env`:

```
MCP_ALLOWED_HOSTS=homeserver:8001,homeserver.your-tailnet.ts.net:8001
```

and point the Claude Desktop config at `http://homeserver:8001/mcp`, adding `--allow-http` to the `mcp-remote` args for a non-localhost `http://` URL.

The web app has no login, so keep it on your home network and Tailscale.

### Using it from the Claude phone app

Custom connectors are called from Anthropic's servers, so `/mcp` needs a public HTTPS address, protected by a key. [Tailscale Funnel](https://tailscale.com/kb/1223/funnel) can publish that one path and leave the web app private.

1. Add a key and the public hostname to the server's `.env`, then restart. The app won't start with a public hostname and no key.

   ```bash
   cd ~/AIPersonalTrainer
   echo "MCP_API_KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
   echo "MCP_PUBLIC_HOST=homeserver.your-tailnet.ts.net" >> .env
   sudo systemctl restart personal-trainer
   ```

2. Publish only `/mcp`:

   ```bash
   sudo tailscale funnel --bg --set-path /mcp http://127.0.0.1:8001/mcp
   ```

3. On claude.ai, add a custom connector with the URL `https://homeserver.your-tailnet.ts.net/mcp`, sign-in method **API key**, sent as `Authorization: Bearer`. It then works in every Claude app on that account.
4. Remove `personal-trainer` from `claude_desktop_config.json`. With a key set, the local entry is refused, and the connector replaces it.

To revoke access, replace `MCP_API_KEY` and restart. To unpublish, run `sudo tailscale funnel --https=443 off`.
