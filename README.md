# OpenSeats

A website that watches full USC classes and tells you when a seat opens, so you don't have to keep refreshing the schedule.

Status: Active. Self-hosted.

![Watched sections with seat counts, one of them open. Sample data.](docs/alerts.png)

## What it does

- Search a class, pick the sections you want, and get a phone or email alert when a seat opens.
- Get told when USC adds a new section to a class, even one with nothing posted yet.
- Get told when a section stops needing D-clearance (department permission to enroll).
- Get told when USC drops a class or section you're watching from the schedule.
- Optionally, upload a STARS degree report to see which requirements are left and plan the remaining terms.
- Run it for a group: accounts, invitations, approvals and limits are built in.

## How it works

Python, Flask and SQLite. Pages are rendered on the server with one stylesheet and no front-end build.

| Path | Contents |
| --- | --- |
| `usc_alarm/poller.py` | Background loop that checks seat counts and sends alerts |
| `usc_alarm/usc_api.py` | Client for USC's public class schedule |
| `usc_alarm/guardian.py` | Restarts stuck checks, warns the administrator, backs up the database |
| `usc_alarm/notify.py` | Email and [ntfy](https://ntfy.sh) push messages |
| `usc_alarm/storage.py` | Database and settings |
| `usc_alarm/planner/` | Degree requirements, prerequisites and term planning |
| `usc_alarm/web.py` | Pages, accounts, and the API used by a browser extension |

- **One request per class.** People watching the same class share a check, and requests to USC are spaced out.
- **One slow class never holds up the rest.** A request that stalls is retried after the others. Checks slow down only when USC itself stops answering.
- **It says when it's broken.** A guardian restarts stuck checks and tells the administrator if USC stops answering, a class can't be read, or the email password stops working. `/healthz` answers 503 when seats should be getting checked and aren't, so point a free uptime monitor at it.
- **Quiet checks are nearly free.** If a class and the database haven't changed since the last check, there is nothing to parse, query or save.
- **One process.** The website and the background loop run together, so there is no queue or separate worker to manage.
- **The planner says what it can't verify** and leaves a placeholder instead of guessing.

## Run locally

You need Python 3.11 or newer.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
HOST=127.0.0.1 .venv/bin/python run.py
```

Open http://127.0.0.1:8080 and register. **The first account becomes the administrator**, so create it before anyone else can reach the site.

A new site shows only alarms and class search. The administrator can turn on the degree planner, program comparison and professor ratings on the Root page, under Features.

For phone alerts, add an ntfy topic on the Account page. Anyone who knows the topic's name can read it, so pick one that is hard to guess. For email, add a Gmail app password on the accounts page, linked from Root.

| Variable | Default | Use |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | Address to listen on |
| `PORT` | `8080` | Port |
| `FORCE_HTTPS` | off | Set to `1` behind an HTTPS proxy on the same machine |
| `FLASK_SECRET_KEY` | created in `data/` | Session signing key |

On a public server, use HTTPS and set `FORCE_HTTPS=1` so sign-in cookies are never sent unencrypted. `deploy/` holds an optional helper that runs as root so the site can install system updates. Leave it out if you don't need it.

### Changing a running server

The Root page says whether the server runs exactly what was committed. **Download audit + code** there gives a zip of the measurements and the source it is running. Before changing anything, check that your copy is the same:

```
python3 scripts/check-server-code.py coursepilot-audit-....zip
```

If files differ, add `--take` to copy the server's versions into your checkout, then review with `git diff`. Commit and push before running `scripts/build-release.sh`, which records the commit in the package and warns you if you didn't.

## Contributing

```sh
.venv/bin/python -m unittest discover -s tests
```

The tests make no network requests. `tests/live_alarm_check.py` does, and only runs if you start it yourself.

- A new alert channel goes in `notify.py`. Another school would need its own version of `usc_api.py`.
- Keep the request spacing in place; it protects USC's site.
- Never commit `data/` or a real STARS report. It holds a name, ID number and grades.

---

Independent of USC. It does not register you for classes, and an advisor should confirm any plan. Professor ratings come from Rate My Professors, which has no official public API.
