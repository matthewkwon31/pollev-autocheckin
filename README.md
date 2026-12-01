# pollev-autocheckin

Automatically answers a Poll Everywhere attendance poll with your own account, so you still get marked present while you're busy running the meeting.

Built for club officers who show the attendance poll on screen and can't also pull out their phone to answer it.

> **Use it only for yourself, at meetings you actually attend.** This tool signs in to **your own** PollEv account. It is not meant for checking in someone else or for faking attendance at an event you're not at.

---

## How it works

1. Opens a headless browser with [Playwright](https://playwright.dev/python/).
2. Signs in to PollEv with your credentials from a local `.env` file.
3. Goes to your presenter page (`pollev.com/<username>`) and checks every 3 seconds for an open question, until `--until` / `--duration` runs out.
4. Answers the first open question once: for multiple choice, the first available option; for open-ended, `FREE_TEXT_ANSWER`. Locked questions are skipped.
5. Confirms PollEv shows the response as recorded, logs it, and exits with code 0. If time runs out, exits with code 1.
6. If the page errors, the network drops or the session expires, it reloads and signs in again from the saved session.

---

## Requirements

- Python 3.10+
- A Poll Everywhere participant account
- macOS, Linux or Windows

---

## Installation

```bash
git clone https://github.com/<your-username>/pollev-autocheckin.git
cd pollev-autocheckin

python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

pip install -r requirements.txt
playwright install chromium
```

---

## Web app (no terminal needed)

Double-click **`Start PollEv Checkin.command`** in Finder. It starts a local server and opens <http://localhost:8765> in your browser. Close the Terminal window it opens to quit.

The page has:

- **Settings:** PollEv host, end time *or* duration, and the answer for open-ended questions. They're prefilled from `.env`, and changes are saved back to `.env`.
- **Dry run** and **Show browser** toggles.
- **Start / Stop**, and **Sign in…** to run the SSO/Duo sign-in in a visible browser window.
- A big **status card** (Signed in, Waiting for question, Answered ✓, Timed out, Error) and a **live log**.

While a run is active the Mac is kept awake (`caffeinate -i`), and you get a macOS notification when it answers, times out or fails.

The server only listens on `127.0.0.1` and refuses requests from other websites. You can also start it from a terminal with `python app.py`.

> The first time you double-click the `.command` file, macOS may block it. Right-click it and choose **Open**, then confirm.

---

## Configuration

Copy the example env file and fill it in:

```bash
cp .env.example .env
```

```dotenv
# .env  — never commit this file
POLLEV_EMAIL=you@example.edu
POLLEV_PASSWORD=your-password
POLLEV_HOST=yourclubname          # the part after pollev.com/
FREE_TEXT_ANSWER=here             # reply for open-ended questions
END_TIME=                         # stop waiting at HH:MM (24h); blank = use POLL_TIMEOUT_MIN
POLL_TIMEOUT_MIN=120              # minutes to wait if no END_TIME / --until / --duration
```

`.env` is listed in `.gitignore`. Keep it out of version control.

> **SSO accounts:** If your school signs you in to PollEv through SSO or Duo, password login won't work. Run once with `--login-interactive` to sign in by hand. The session will be saved to `.auth/state.json` and reused.

---

## Command line

The CLI works the same as the web app. Start it shortly before the meeting:

```bash
python checkin.py
```

Options:

| Flag | Description |
|------|-------------|
| `--host NAME` | Override `POLLEV_HOST` |
| `--free-text TEXT` | Override `FREE_TEXT_ANSWER` |
| `--until HH:MM` | Stop waiting at this time today (overrides `END_TIME`) |
| `--duration MIN` | Stop waiting after this many minutes |
| `--login-interactive` | Open a visible browser so you can sign in by hand (SSO/Duo) |
| `--headed` | Show the browser window for debugging |
| `--dry-run` | Find the question and the answer, but don't submit |
| `-v`, `--verbose` | Log every 3-second check |

Example:

```bash
python checkin.py --host cornellclub --until 21:00
```

---

## Project structure

```
pollev-autocheckin/
├── checkin.py          # CLI entry point
├── app.py              # local web UI server (http://localhost:8765)
├── Start PollEv Checkin.command  # double-click launcher for the web UI
├── web/
│   └── index.html      # the web UI (single file, no build step)
├── pollev/
│   ├── auth.py         # login, session persistence, recovery
│   ├── poll.py         # waits for an open question, answers it once, confirms
│   ├── runner.py       # one full run: keep-awake, sign in, answer, notify
│   └── config.py       # loads/saves .env and CLI flags
├── .env.example
├── .gitignore          # includes .env and .auth/
├── requirements.txt    # playwright, python-dotenv, flask
└── README.md
```

---

## Troubleshooting

- **Check what it would pick:** multiple choice always gets the first available option. Run with `--dry-run --headed` to see the options it finds.
- **Login loops or Duo prompt:** Click **Sign in…** in the web app, or use `--login-interactive`.
- **Port 8765 already in use:** The launcher just opens the page if the app is already running. Otherwise quit whatever is using the port.
- **Selectors broke:** If PollEv changes its page layout, update the selectors in `pollev/poll.py`.

---

## Disclaimer

This project is not affiliated with Poll Everywhere. Automated access may go against Poll Everywhere's Terms of Service or your organization's rules, so you use it at your own risk. It's intended only for checking yourself in to meetings you're actually at.

## License

MIT
