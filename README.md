# PortalPilot

**A resilient browser-automation worker for web portals that have no API.**

Many vendors give their partners a web portal and nothing else: no API, no
export, just pages built for a person with a mouse. When an operations team
has to repeat the same steps in those portals all day (create an account, add
credit, reset a password, check a balance), PortalPilot does the clicking.

Your own systems put jobs in a database table. PortalPilot keeps one
long-lived browser signed in to every portal, runs each job the way a careful
operator would, checks the result, and writes it back. Anything it can't
complete with certainty goes to a person, with the portal's own words
explaining why.

I built the original to automate daily back-office work across several
third-party partner portals. This public version runs against a **bundled
demo portal**, so the whole system runs on your machine with one setup
command. The production site modules and business details aren't included.

![The control panel: a live view of the demo portal beside the job board, where each job shows the portal's own confirmation](docs/control-panel.png)

---

## What it does

- **Database-driven job queue.** Any system inserts a row into `automation_jobs`
  (`create`, `credit`, `debit`, `reset`, `balance`). Jobs are claimed
  atomically, so several workers can share one queue safely.
- **One persistent browser, one tab per portal.** Sessions stay warm across
  jobs and restarts (cookies are saved), so a job starts in seconds instead of
  after a fresh login.
- **Verified money movements.** For every credit or debit, the worker reads the
  account's balance before and after. The job is only marked `done` if the
  balance moved by exactly the amount; otherwise it becomes `needs_review` with
  both numbers.
- **Never acts on the wrong record.** Searches match the exact username
  (`alice` is not `alice_m`). Confirmation dialogs are checked against the job
  before being confirmed, never accepted blind.
- **A person stays in the loop for verification.** When a portal shows a
  verification challenge at login, PortalPilot doesn't try to read it. It shows
  the challenge in the control panel with a beep, waits for a person to type
  it, and carries on. "Trust this browser" means later logins need no one.
- **Self-healing.** It notices expired sessions and logs back in, reloads idle
  tabs to keep them alive, and flags stuck jobs with a watchdog. A supervisor
  restarts the worker if it crashes.
- **Control panel** (localhost, token-protected):
  - a live **job board** in the style of an airport departures board: each
    status change flips into place, and clicking a job shows its evidence
    (the portal's own message, balance before and after)
  - a verification banner that appears, beeps and counts down only when a
    person is needed
  - watch any portal's tab live, and click and type into it
  - **Add portal** to register as many portals as you need; each one shows
    which actions it has automated
  - see each portal's login state, sign in, pause it, or **Cancel** a stuck job
  - queue jobs by hand (press <kbd>N</kbd>)

## Architecture

```mermaid
flowchart LR
    subgraph Your systems
      A[App / cron / SQL] -->|INSERT pending job| Q[(automation_jobs<br/>balance_lookups)]
    end
    subgraph PortalPilot
      W[Worker main thread<br/>poll, run, verify] <-->|claim / write result| Q
      W -->|Playwright| B[[Chromium<br/>one tab per portal]]
      CP[Control panel<br/>HTTP thread] -->|requests queued to<br/>the main thread| W
      LV[Live view<br/>WebSocket thread] -->|screencast frames,<br/>remote input| W
      V[(verification_requests)] --- CP
      W --- V
    end
    B -->|HTTPS| P[Partner portal<br/>no API]
    O((Operator)) --> CP
```

A few design decisions that shape the code:

| Decision | Why |
|---|---|
| **Every Playwright call stays on the main thread.** The control panel and live view hand work to it through a queue (`core/live_view.py`). | Playwright's sync API is not thread-safe. One thread owning the browser removes a whole class of race conditions, and the main loop drains the queue every 50 ms, so the live view stays smooth. |
| **Cancel closes the page from Playwright's own event loop.** | A stuck call (a page that never answers) blocks the main thread, so nothing on it can stop the call. Closing the page from outside makes the call fail at once; the job becomes `needs_review`, the tab is reopened and the queue moves on. |
| **Failures become `needs_review`, never retries.** | Re-running a half-finished credit could pay twice. A person checks the portal instead, with the exact error and the balances in front of them. |
| **Portal logins live in the database and are read at every login.** | A password changed in the control panel takes effect on the next login, with no restart. |
| **Timestamps are written from Python in UTC.** | The same code runs on SQLite for the demo and on Postgres in production, with no SQL dialect features. |
| **The supervisor process restarts the worker.** | "Save & restart" in the control panel and crash recovery both work without a process manager. |

## Quick start

Requires Python 3.10+.

```bash
python -m venv venv
venv\Scripts\activate             # macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
playwright install chromium

python setup_demo.py              # creates the database, registers the demo portal
```

Then, in two terminals:

```bash
python -m demo_portal.app         # 1. the demo portal on http://127.0.0.1:5050
python main.py                    # 2. the worker; opens the control panel
```

The control panel opens automatically (the link with its access token is also
printed in the terminal). Press **Queue job** (or <kbd>N</kbd>) and add credit
to `alice_m`. The worker signs in to the portal, and the portal asks for a
verification code: it appears in a banner at the top of the control panel.
Type it in, and the job runs. On the job board its status flips from
`RUNNING` to `DONE`; click it to see the portal's confirmation and the
verified balance change.

![A verification code waiting for a person: the banner shows the portal's picture and a countdown, and the job board marks the job CODE NEEDED](docs/verification.png)

Some jobs to try (from the control panel, or the command line):

```bash
python enqueue.py demo_portal credit alice_m 25
python enqueue.py demo_portal debit bharris 10.50
python enqueue.py demo_portal debit ivan_p 50          # more than the balance -> needs_review
python enqueue.py demo_portal credit alice 5           # no exact match -> needs_review
python enqueue.py demo_portal create new_customer Welcome123
python enqueue.py demo_portal reset chen_li NewPass456
python enqueue.py demo_portal balance                  # the operator's own credit pool
python enqueue.py demo_portal lookup hnguyen           # read-only balance lookup
```

The demo portal's own **Activity log** page shows every change PortalPilot makes.

### The demo portal

`demo_portal/` is a small Flask app that behaves like a real partner portal,
including the awkward parts:

- a verification challenge at sign-in, with "trust this browser"
- the work area inside an `<iframe>`
- slow, uneven responses
- HTML confirmation dialogs, and a native `confirm()` box
- sessions that expire when idle
- business-rule errors (insufficient credit, duplicate usernames)

Demo operator login: `operator` / `demo-operator-pass`. All data is in memory
and resets when the portal restarts.

## Automating another portal

Adding a portal takes two steps.

1. **Register it in the control panel.** On **Portals**, press **Add portal**
   and enter its name, address and operator login. It gets its own key (for
   example `supplier_hub`) and appears in the list as *not automated yet*.
2. **Teach PortalPilot its pages, once.** Write `sites/<key>.py`. The fastest
   start is to record yourself doing each task with Playwright's recorder:

   ```bash
   playwright codegen https://portal.example.com
   ```

   The recording gives you the selectors and the order of the clicks. Turn
   each recording into a function that takes the job's username and amount,
   waits for the portal properly, checks the result, and raises an exception
   with a clear message when something is off. For a typical portal that's a
   few hours, done once. Restart the worker, and from then on every job for
   that portal runs on its own. If the portal later changes its pages, only
   that module needs updating.

![The Portals page: the demo portal with all six actions automated, and a newly added portal waiting for its module](docs/portals.png)

[`sites/demo_portal.py`](sites/demo_portal.py) is a complete, commented example.
A module provides:

```python
def login_url(base) -> str
def dashboard_url(base) -> str
def fill_login_fields(page, username, password) -> None
def login(page, url, username, password) -> bool
def create_account(page, username, password) -> str    # the portal's own confirmation text
def credit(page, username, amount) -> str
def debit(page, username, amount) -> str
def reset_password(page, username, password) -> str
def get_balance(page) -> float                          # the operator's own balance
def get_account_balance(page, username) -> float        # optional: lookups and verification
```

There are also optional hooks: `is_logged_in`, `after_login`, `post_action`,
`VERIFY_BALANCE_CHANGES`, `SKIP_DASHBOARD_RELOAD` and `FRESH_TAB_LOGIN`.
Raise an exception on anything unexpected; the engine turns it into
`needs_review` with your message.

`python repl.py` opens a console that runs single commands
(`demo_portal credit alice_m 5`) through the same engine, for building a new
module step by step.

## Configuration

Everything is optional; see [`.env.example`](.env.example).

| Setting | Default | |
|---|---|---|
| `DATABASE_URL` | `sqlite:///portalpilot.db` | Any SQLAlchemy URL. For Postgres, also `pip install psycopg2-binary`. |
| `HEADLESS` | `false` | Run the browser without a window. |
| `PANEL_HOST` | `127.0.0.1` | Where the control panel and live view listen. |
| `PANEL_TOKEN` | random per start | Access token for the control panel. |
| `CONTROL_PANEL_PORT` / `WS_PORT` | `8766` / `8765` | The next free port is used if one is taken. |
| `STALE_JOB_TIMEOUT` | `120` | Seconds before a job stuck in progress is flagged. |

## Security notes

- The control panel and live view show portal screens and accept input, so
  they listen on `127.0.0.1` only and every request needs the access token.
  The token link sets an `HttpOnly`, `SameSite=Strict` cookie, which the live
  view's WebSocket also checks. Portal passwords are never sent to the page.
- Portal logins are stored in the database in plain text, so that the worker
  can type them. Protect the database accordingly, or plug in a secrets
  manager in `config/sites.py`.
- `sessions/` holds browser cookies for signed-in portals, and `logs/` holds
  account names. Both are git-ignored and should be treated as sensitive.
- PortalPilot is for portals you are authorised to use. It deliberately does
  not attempt to read verification challenges, or hide that it is automated.

## Project structure

```
main.py                 supervisor + worker loop
setup_demo.py           creates the database and registers the demo portal
enqueue.py              queue a job from the command line
repl.py                 interactive console for building site modules
config/sites.py         portal settings from the site_credentials table
core/browser.py         persistent browser: tabs, logins, job execution, cancel
core/jobs_db.py         tables and the job queue (SQLAlchemy Core)
core/verification.py    hands verification challenges to a person
core/control_panel.py   operator control panel (HTTP server and API)
core/panel/             the control panel page: HTML, CSS, JavaScript, fonts
core/live_view.py       screencast and remote input, main-thread safe
core/ws_server.py       WebSocket server for the live view
core/worker_settings.py runtime switches that survive a restart
sites/demo_portal.py    site module for the demo portal
demo_portal/            the demo partner portal (Flask)
```

## Tech

Python, Playwright (Chromium, DevTools protocol screencast), SQLAlchemy Core
(SQLite or Postgres), websockets, a standard-library HTTP server, and plain
HTML, CSS and JavaScript with no build step. Flask runs the demo portal only.
The control panel uses the Geist typeface (SIL Open Font License, see
`core/panel/fonts/OFL.txt`).

---

© PortalPilot. All rights reserved. The source is published for viewing and
evaluation only; no license to use, copy or modify it is granted.
