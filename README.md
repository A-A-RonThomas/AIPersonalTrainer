# AI Personal Trainer

[![Tests](https://github.com/A-A-RonThomas/AIPersonalTrainer/actions/workflows/tests.yml/badge.svg)](https://github.com/A-A-RonThomas/AIPersonalTrainer/actions/workflows/tests.yml)

A personal trainer I talk to in the Claude app on my phone. It looks at what I actually lifted last week, plans the next one, and sends the workouts to [Hevy](https://hevy.com), the app I log them in. After a bad night's sleep, it offers me a lighter day.

I built it for myself and use it for my own training.

<img src="docs/images/week-card.png" width="600" alt="A week's plan drawn as a card in a Claude chat: each exercise with sets, reps, and weight, what changed since last week, and an Approve button">

*Sample data. The card appears right in the chat.*

## Who decides what

Claude programs the week like a coach would, from what I actually lifted. Plain code supplies the evidence and holds the line on limits that shouldn't depend on anyone's judgment:

| | Does | Can't |
|---|---|---|
| **Claude** | Picks exercises, reads my notes, and writes every set, rep, weight and target RPE, with a reason | Get a week past the limits, or send anything to Hevy |
| **The app** (plain Python) | Syncs Hevy, estimates 1-rep maxes from reps and RPE, tracks how each prescription went, and checks every week against hard limits | Change Claude's numbers: it rejects a week, with every error, and Claude fixes it |
| **Me** | Whether a plan goes to Hevy | |

The limits: reps and sets inside the goal's ranges, target RPE capped, a load no heavier than 105% of what my estimated max supports, no extra weight under endurance or on a lift I've flagged for pain, sensible weekly volume per muscle group. The tools that write to Hevy are hidden from Claude altogether. Only my tap on a card can run them, and only if the plan still matches what that card shows.

```mermaid
flowchart LR
    Me([Me]) <-->|chat| Claude[Claude app]
    Claude <-->|MCP tools| App
    Me -->|Approve button| App
    subgraph App[This app, on my home server]
        Evidence[Evidence: e1RM, RPE, outcomes] <--> DB[(Postgres)]
        Limits[Checks every prescription against the limits] <--> DB
    end
    Hevy[Hevy: logged workouts] --> App
    Garmin[Garmin: sleep, HRV, resting HR] --> App
    App -->|only after approval| Routines[Hevy: next routines]
```

## How it works

**Each week:**

1. I ask Claude to plan next week, with any notes ("bored of barbell rows").
2. It syncs my Hevy history, picks exercises, and writes each lift's prescription from my recent sessions, RPE and how last week's prescriptions went. The app rejects anything outside the limits and Claude fixes it.
3. The week appears as a card. I ask for changes in the chat ("move Thursday to Friday") until I'm happy with it.
4. I tap **Approve & push to Hevy**.

**Each morning,** I can ask how I recovered. Claude compares last night with my own last four weeks, and if it was rough, asks whether I want the lighter version: same weights, one set fewer per lift. Lighter days don't count as a miss.

<img src="docs/images/morning-check.png" width="380" alt="The morning check card: last night's sleep, HRV, and resting heart rate next to normal, then the planned and lighter versions of the day's workout">

There's also a small web app for settings (goal, schedule, which exercises are available), weight tracking, and past plans.

**Built with** Python, FastAPI, SQLAlchemy, Postgres, and the MCP Python SDK. Claude runs on a regular Claude subscription, so there's no Anthropic API key and no per-use cost.

## Prerequisites

- Python 3.12+
- PostgreSQL
- [Hevy Pro](https://hevy.com) account (API key from hevy.com/settings?developer)
- Optional: a Garmin watch and a [Garmin Personal API key](https://connect.garmin.com/app/settings/personalApiToken)
- A Claude plan that supports custom connectors
- Only for a local Claude Desktop connection: Node.js, for the `mcp-remote` bridge

## Setup

### 1. Clone and create a virtual environment

```bash
git clone https://github.com/A-A-RonThomas/AIPersonalTrainer.git
cd AIPersonalTrainer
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
```

`postgresql://` URLs are automatically switched to the `psycopg` (v3) driver. Leave the `MCP_` settings empty when running locally; see [Running on the home server](#running-on-the-home-server).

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

### 6. Connect Claude

To use it from your phone and every other Claude app, follow [Using it from the Claude phone app](#using-it-from-the-claude-phone-app).

To try it on one computer without publishing anything, add the server to Claude Desktop's `claude_desktop_config.json`:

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

### 7. Run the tests (optional)

```bash
pip install -r requirements-dev.txt
pytest
```

They use a temporary database and made-up workouts, with Hevy and Garmin blocked. GitHub runs them on every push, against Postgres.

## Usage

Ask in plain words, or use the prompts in Claude Desktop's + menu:

| Prompt | What happens |
|---|---|
| **Plan next week** prompt (profile, notes) | Syncs Hevy, gathers the evidence, Claude writes the prescriptions, shows the card |
| **Morning check** prompt | Compares last night with your normal and shows today's workout, planned and lighter |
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

- **Planning:** Claude sees how your last 7 days of HRV, sleep, and resting heart rate compare with your own previous 28. Poor recovery can be a reason to hold a heavy lift, but never to deload by itself, and good recovery never makes a week harder.
- **Any other chat:** ask for your steps, calories burned, or sleep ("use my steps from the last week to plan meals") and Claude calls `get_daily_health`. It covers up to 90 days at a time.

Garmin keys last a year at most. When yours expires, create a new one and update `.env`; until then planning carries on without recovery data.

### Morning check: going lighter after a bad night (optional, needs Garmin)

Sync your watch with Garmin Connect, then ask Claude for your morning check. Claude compares last night's sleep, HRV, and resting heart rate with your previous 28 days. If recovery was bad, it asks whether you want an easier day.

The lighter version keeps the same weights and reps with one set fewer per lift. To switch, click **Use the lighter version** on the card, or open `/today` in the web app (handy on a phone). Only that day's Hevy routine changes, and you can switch back. The routine is marked `(light)`; keep that in the title, because it's how the app knows the missing set wasn't a miss.

### How each week's numbers are decided

- **Evidence:** for every exercise, the last 8 weeks of sessions (planned vs done, with RPE), an estimated 1-rep max (e1RM = load × (1 + (reps + 10 − RPE) / 30), median of the last 3 sessions, marked low confidence when RPE wasn't logged or reps were over 10), and how each past prescription went: hit or missed, RPE against target, e1RM change. Warm-ups never count.
- **Claude** writes the sets, reps, weight and target RPE, with a reason shown on the card. It also sees what a simple double-progression rule would do (priced at RPE 8 and kept inside the same limits), and the card shows that number where Claude differs.
- **Days** are built from slots. A lower day is squat → hinge (deadlift, RDL, good morning) → leg curl + leg extension → calf + core; the leg curl, leg extension and glute slots are optional, and glute is off unless asked for. Compound slots are chest, shoulder press, squat, hinge, and both pulls; everything else is isolation.
- **Limits,** checked in code before anything is saved and again before anything reaches Hevy (defaults in [app/engine/limits.py](app/engine/limits.py); override any of them with a JSON file named in `LIMITS_FILE`):

  | Rule | Default |
  |---|---|
  | Reps | strength 4–6 compound / 6–12 isolation; hypertrophy 6–12 / 8–15; endurance 12–20 |
  | Sets per exercise | strength 3–5, hypertrophy 2–4, endurance 2–5 |
  | Target RPE | at most 9 on compounds, 10 on isolation |
  | Weight | implied e1RM at most 105% of current; 5 lb steps; 45 lb minimum on barbell compounds |
  | Endurance | no weight above last session's top set |
  | Pain | no increase on a lift flagged by Claude or by a pain word in my notes |
  | New exercise | the reason names the lift its weight was worked out from |
  | Weekly volume | 3–20 working sets per muscle group (hinges count toward hamstrings and glutes) |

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

Update (back up first; a migration can change data). Postgres runs in the Docker container `postgres`
(the host has no Postgres client), so the backup runs inside it; use the user and database from `DATABASE_URL`:

```bash
cd ~/AIPersonalTrainer
docker exec postgres pg_dump -Fc -U aaront personal_trainer_dev > ~/trainer-backup-$(date +%F-%H%M).dump
docker exec -i postgres pg_restore --list < "$(ls -t ~/trainer-backup-*.dump | head -1)" | grep -c "TABLE DATA"   # one per table
git pull
venv/bin/pip install -r requirements.txt
venv/bin/alembic upgrade head
sudo systemctl restart personal-trainer
```

To test a branch before merging it, use `git fetch && git checkout <branch>` in place of `git pull`. To go back
from a branch whose migrations main doesn't have, run `venv/bin/alembic downgrade <main's head>` before
`git checkout main`: the downgrade code only exists on the branch.

Roll back to the backup and the code it matched:

```bash
cd ~/AIPersonalTrainer
sudo systemctl stop personal-trainer
git checkout main                     # or the commit you were on
docker exec -i postgres pg_restore --clean --if-exists -U aaront -d personal_trainer_dev < ~/trainer-backup-<date>.dump
sudo systemctl start personal-trainer
```

Restoring the backup undoes data changes the code made too, such as the one-time Hevy backfill, so use it rather than `alembic downgrade` alone.

`/mcp` rejects requests whose Host header isn't localhost (DNS-rebinding protection). To reach it over Tailscale, list the hostnames in `.env`:

```
MCP_ALLOWED_HOSTS=homeserver:8001,homeserver.your-tailnet.ts.net:8001
```

and point a local Claude Desktop config at `http://homeserver:8001/mcp`, adding `--allow-http` to the `mcp-remote` args for a non-localhost `http://` URL.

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
