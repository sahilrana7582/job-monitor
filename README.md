# Job Monitor

A personal job alert bot. Every hour a GitHub Actions run reads the careers boards of ~110 companies, keeps **Go, Java/Spring Boot, full-stack (React) and platform/DevOps roles in India that ask for 1-3 years of experience and were posted in the last 3 days**, and sends each one to Telegram with an **Apply** button. It needs no server and fits in GitHub's free minutes.

## What an alert looks like

```
🔥 Strong match
Software Engineer II (Backend)          <- tap to open the posting
🏢 Mastercard
📍 Pune, India
🎯 Experience: 2-4 years
🛠 Stack: Java, Spring Boot
📄 From your CV: AWS · Kafka · PostgreSQL · Microservices · Payments / Fintech
📅 Posted: 2026-12-10
#swe #java #springboot
[ Apply now ↗ ]
```

- **Fit** comes from your CV. A score adds 3 per stack match (Go, Java, Spring Boot, React, TypeScript, Node.js, Rust), 1 per CV skill (Kubernetes, Kafka, gRPC, PostgreSQL, AWS, …) and 2 if Go or Java is in the title. 🔥 means 9 or more, ✅ means 5 or more, and 🔹 is anything below that. The best matches are sent first.
- The same role listed in several cities is merged into one alert. You never get the same posting twice.
- The hashtags make the chat searchable: tap `#golang` to see every Go role you've received.
- A short **daily summary** (jobs sent, queue size, broken companies) confirms the bot is alive.

## How it decides

| Check | Rule |
|---|---|
| **Title** | Must be one of the `ROLE_FAMILIES`: Go, Java, Rust, React, Full Stack, Backend, Software Engineer (SDE, SWE, MTS, …), Platform/DevOps/SRE. Excluded: managers, leads, staff/principal, intern/junior, QA/SDET, data/ML, mobile, embedded, sales, support, and titles naming another stack ("Python Developer", ".NET"). |
| **Location** | India: any major Indian city or state, or "Remote - India". Workday companies are filtered to India by Workday itself. |
| **Posted** | Published in the last `MAX_POSTING_AGE_DAYS = 3` days (today counts as day 0). The date comes from the board: Greenhouse `first_published`, Lever `createdAt`, Ashby `publishedAt`, SmartRecruiters `releasedDate`, Workday "Posted N Days Ago". Postings with no date are skipped (`ALLOW_UNKNOWN_POST_DATE`). Alerts still waiting in the queue are dropped once they pass 3 days. |
| **Experience** | Read from the title first ("SDE (2 to 4 Years)"), then from the description ("3+ years of experience"; "preferred" mentions are ignored). It is skipped if the minimum is above `MAX_YEARS = 3` or the maximum is below `MIN_YEARS = 1`. Postings that don't say are kept. |
| **Stack** | Generic titles ("Software Engineer II", "Backend Engineer", "Full Stack") are kept only if the description mentions your stack, or names no language at all. A "Software Engineer" posting that asks only for Python, C/C++ or embedded work is skipped. |

All of this is in the **PROFILE** section at the top of `monitor.py`.

## Setup (about 10 minutes)

### 1. Put the code in your own **private** repo
This folder is still connected to the repo it was cloned from. Create an **empty private** repository on GitHub (for example `job-monitor`), then:

```bash
git remote set-url origin https://github.com/<your-username>/job-monitor.git
git add -A
git commit -m "Job monitor for Go / Java / full-stack roles"
git push -u origin main
```

Keep it private: your GitHub profile is on your CV, and a public repo would show your job search to anyone, including your current employer.

### 2. Create the Telegram bot
1. In Telegram, message **@BotFather**, send `/newbot` and follow the prompts. Copy the bot token.
2. Open your new bot and press **Start** (send it any message).
3. Open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in a browser and find `"chat":{"id": 123456789`. That number is your chat ID.

### 3. Add the secrets
In the repo, go to **Settings → Secrets and variables → Actions → New repository secret** and add:
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

### 4. Let the workflow save its state
Go to **Settings → Actions → General → Workflow permissions** and choose **Read and write permissions**. Without this, saving `seen_jobs.json` fails with a 403 error.

### 5. Warm up once
Go to **Actions → Job Monitor → Run workflow**, set the budget to **900**, and run it. This one 15-minute run reads every company in full, so the hourly runs only need to check what's new. After that the schedule runs it every hour. The first runs deliver the openings from the last 3 days, up to 25 alerts an hour. After that you'll only get new postings.

## Schedule and GitHub free minutes

The schedule is `cron: "23 * * * *"`: every hour at minute 23 (UTC), which is :53 past every hour in India. GitHub delays runs that start exactly on the hour.

| | Private repo (recommended) | Public repo |
|---|---|---|
| Free allowance (GitHub Free) | 2,000 Linux minutes/month (shown as $12 of usage at $0.006/min) | Unlimited |
| Hourly runs in a 31-day month | 744 | 744 |
| Billed per run | ≤ 2 min (each job is rounded up to whole minutes) | 0 |
| **Monthly total** | **≤ ~1,490 min (≈ 75%)** | 0 |
| Left for manual runs | ~500 min | n/a |

Each run stops itself after `RUN_BUDGET_SECONDS = 75` (whole run ≈ 1.5 min with GitHub's setup) and has a hard `timeout-minutes: 4`. Anything not finished waits for the next run. Without a payment method on your account, GitHub simply pauses Actions if a month's allowance runs out, and never bills you. Check usage under **Settings → Billing and licensing → Usage** (your personal settings, not the repo's).

**Don't** set the schedule more often than hourly on a private repo: every 30 minutes would need ~3,000 minutes.

## Day-to-day

- **Pushing your own changes:** the bot commits `seen_jobs.json` every hour, so run `git pull --rebase` before you push.
- **Preview what matches right now** (no Telegram, saves nothing):
  ```bash
  pip install -r requirements.txt
  python monitor.py --dry-run --csv matches.csv
  ```
- **Tune it:** edit the PROFILE section of `monitor.py`. For example, set `MAX_YEARS = 4` to see more senior roles, set `MAX_POSTING_AGE_DAYS = 7` to see a week of postings, or delete the `"Platform / DevOps"` line to stop SRE/DevOps alerts. If you tighten or loosen the filters and want already-skipped postings reconsidered, bump `STATE_VERSION`. The next run then starts fresh and resends the current matches.
- **Run locally with Telegram:** put `TELEGRAM_BOT_TOKEN=...` and `TELEGRAM_CHAT_ID=...` in a `.env` file and run `python monitor.py`. Don't do this while the scheduled workflow is active: both would write `seen_jobs.json`.

## Adding companies

Company lists are at the top of `monitor.py`: `GREENHOUSE`, `LEVER`, `ASHBY`, `SMARTRECRUITERS` (slug → name) and `WORKDAY` (name, host, tenant, site).

1. Find the slug in the company's careers link:
   - Greenhouse: `boards.greenhouse.io/<slug>` or `job-boards.greenhouse.io/<slug>`
   - Lever: `jobs.lever.co/<slug>`
   - Ashby: `jobs.ashbyhq.com/<slug>`
   - SmartRecruiters: `jobs.smartrecruiters.com/<Slug>`
   - Workday: `https://<tenant>.wdN.myworkdayjobs.com/<site>` gives `("Name", "<tenant>.wdN.myworkdayjobs.com", "<tenant>", "<site>")`
2. Add it and run **Actions → Check Job Slugs** (or `python check_slugs.py`). Every company should be `OK`. `fit` counts its India postings with a matching title. To discover new companies, add guesses to `CANDIDATES` in `check_slugs.py`.

Companies with their own careers site (Google, Microsoft, Amazon, Flipkart, Swiggy's own site, Zerodha, and others) can't be read this way.

## Files

| File | Purpose |
|---|---|
| `monitor.py` | The monitor: profile, company lists and run limits at the top. |
| `check_slugs.py` | Health check for every company plus discovery of new ones. |
| `seen_jobs.json` | State: handled postings, alert queue, Workday progress. Managed automatically. |
| `.github/workflows/job_monitor.yml` | The hourly schedule. |
| `.github/workflows/check_slugs.yml` | Manual run of the slug checker. |

## Notes and limits

- **Experience and stack detection** use regular expressions, so unusual wording can be misread. Postings with no stated experience are still sent (`ALLOW_UNKNOWN_EXPERIENCE`).
- **Workday** reads the newest India postings per company (up to 200, and it stops at the first page that is entirely older than 3 days) and visits a few companies per run, so a new Workday posting can take a few hours to arrive. Other boards are read in full every hour.
- **Broken companies:** a company failing 3 runs in a row triggers a Telegram warning (the slug changed, or the company moved platforms). Failures also appear as `::warning::` lines in the Actions log.
- **Inactivity:** in *public* repos, GitHub turns off schedules after 60 days without activity. The hourly state commits count as activity, and private repos aren't affected.
- **Secrets:** the bot token never appears in logs. If it leaks, send `/revoke` to @BotFather and update the secret.
