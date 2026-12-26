# OpenSeats

Watches full USC class sections and alerts you when a seat opens. It also reads a STARS degree report and helps plan the terms you have left.

**Developer preview. Self-hosted, USC only.** Expect rough edges and changes.

The app still uses its earlier name, CoursePilot, on screen and in some file names.

## Run it

Needs Python 3.11 or newer.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
HOST=127.0.0.1 .venv/bin/python run.py
```

Open http://127.0.0.1:8080 and register. **The first account becomes the Root Admin**, so do this before anyone else can reach the app.

To get alerts, add an [ntfy](https://ntfy.sh) topic in Settings, or set up email under Admin with your own Gmail app password. Anyone who knows an ntfy topic's name can read it, so pick one that is hard to guess.

## Test it

```sh
.venv/bin/python -m unittest discover -s tests
```

`tests/live_alarm_check.py` contacts USC and ntfy. It only runs if you start it yourself.

## Before you put it on a server

- Serve it over HTTPS behind one reverse proxy on the same machine, and set `FORCE_HTTPS=1`. Without that setting, every visitor shares one login limit.
- Use a strong Root Admin password. That account can open other accounts, manage files and install app updates.
- `deploy/` holds an optional helper that runs as root so the app can ask for system updates and restarts. Leave it out if you don't need it.

## Data

The app creates `data/` for its database, secret key and mail password. It is ignored by Git. Never commit it, and never commit a STARS report: it holds a name, ID number and grades.

Seat counts come from USC's public class schedule, at a limited rate. Professor ratings are fetched from Rate My Professors, which has no official public API, so that part may stop working. Check that your use fits each site's terms.

This preview includes a rebuilt degree report page and rebuilt service files, so they may differ from the hosted version.

OpenSeats is independent of USC. It does not register you for classes. Check your plan with an advisor.
