# Anchorline Capital — News-Driven Paper-Trading Pilot

An autonomous system that reads company news and regulator filings, trades US stocks in an
**Alpaca paper account** (pretend money, real prices), explains every trade, emails a daily report,
takes rule changes by email, and shows a dashboard for three audiences.

> Paper trading only. The code is hard-locked to `paper-api.alpaca.markets`. Not investment advice.

## How it works

```
GitHub Actions cron (every 15 min in US hours, hourly otherwise)
        │  POST https://<dashboard>/tick   (the loop runs on Vercel, where the keys live)
        ▼
 1. Inbox ── Karthik's verified email → Claude maps it to rule fields → code clamps & saves
 2. Sync  ── fills, stop-loss / take-profit exits from Alpaca → learn source trust
 3. Report ─ before the US open (from 07:00 ET / 17:30 IST): emailed to squad_1@pg27.mesaschool.co
 4. Exits ── holding deadline · pilot end · position above cap · blocked symbol · bad news
 5. Entries ─ news → filters → Claude analyst → risk checks in code → bracket order
 6. Snapshot of the portfolio
        │
        ▼
   Postgres  ◄──── FastAPI dashboard (Vercel): /karthik · /family · /owner
```

### News sources
- **Alpaca News API** (Benzinga feed: press-wire releases, company announcements, analyst actions).
- **SEC EDGAR 8-K filings** (material events filed with the regulator), filtered to meaningful items
  (earnings 2.02, agreements 1.01, acquisitions 2.01, officer changes 5.02, ...).

Every trade stores the news id, headline, URL, source and a written reason.

### The pilot's rules, enforced in code (not by the AI)
| Rule from the brief | How it is enforced |
|---|---|
| Every position opened because of a news event | Orders are only created from an analyst pick tied to a stored news item |
| Sold within 3 trading days | Deadline = entry day + 2 trading days; force-sold from 2 hours before that day's close (backed by a second scheduler) |
| No stock > 10% of the portfolio | New buys sized at 8%; anything that drifts above 10% is sold |
| Never run out of cash | Long-only, cash-only sizing (never `buying_power`), 10% cash reserve always kept |
| ≥ 20 completed trades, but no trade without a good reason | Up to 8 trades/day; analyst told the pace but not to lower its bar; confidence threshold |
| Written, checkable reason | Stored per trade, shown in the report and dashboard with the news link |
| Single bad decision can't wipe out the portfolio | Every position has a server-side stop-loss (4%) and target (8%) bracket |

### Guardrails and failure scenarios
See [GUARDRAILS.md](GUARDRAILS.md): about 40 failure scenarios (orders, broker, news/AI, email,
infrastructure, market risk), the guardrail for each one, and the risk that is left. In short: the
broker itself enforces no-margin, no-shorting and a stop-loss on every position. Each tick reconciles
the broker against the records (orphan, short and unprotected positions, stuck orders). Circuit breakers
stop new buying after a 2.5% down day or a 6% drawdown. Lock-in gains moves a winner's stop to break-even
at +2% and trails it 2% below the high from +4%. Alerts appear on the dashboard and at
`/healthz`, and critical ones are emailed.

### Which AI, and what happens without it
The analyst and the email reader use **Claude**. On Vercel the system reaches Claude through
**Vercel AI Gateway** (model `anthropic/claude-haiku-5.5`), authenticated automatically by the
project's OIDC token, so no Anthropic account is needed. With `ANTHROPIC_API_KEY` set it calls the
Anthropic API directly instead. If no AI is reachable (no credentials, credits used up, outage),
a **rule-based fallback** takes over: it trades only explicit positive catalysts in the headline
(FDA approval, takeover offer, earnings beat, raised guidance, buyback, contract win, upgrade),
with no negative words, confirmed by a +0.3% to +12% price move; emails are read with patterns.
Every fallback decision is labelled as such in its reason.

### Learning from closed trades
Each source (`feed|publisher`, e.g. `alpaca:benzinga|Business Wire`, `sec:8-K|SEC 8-K Item 2.02`) has
a trust score starting at 0.60. When a trade closes, it counts as a win if it beat SPY over the
same holding period; trust = (wins+3)/(wins+losses+5), with bigger misses weighing more. The analyst
sees each source's trust, and its confidence is scaled by trust before the threshold check, so a
source that keeps leading the system wrong stops triggering trades.

### Rule changes by email
Only mail **from an authorised address that passes DMARC/DKIM/SPF** can change the rules. Claude maps
the text onto a fixed set of rule fields (position cap, holding days, cash reserve, stop/target,
pause, blocked/allowed symbols, standing instructions, close positions now). Code then clamps to hard
ceilings (e.g. max 25% per stock, 3-day hold, ≥2% cash). The system replies with what it changed.
Mail from anyone else is logged, shown on the dashboard and in the report, and never acted on.

### Dashboard

![Terminal view](docs/terminal-preview.png)

The `/terminal` view is a live trading-terminal style screen on the same data (refreshes every 30 s).

- `/karthik` — every trade with its reason and news link, costs per day, rules and history, emails,
  source trust, ideas that were rejected and why, run logs.
- `/family/F01` … `/family/F14` — one family's share of the pool (the split is illustrative; set
  `FAMILIES_JSON` to the real one).
- `/owner` — Mr Anand's summary: value, gain/loss, safety checks, day by day.

## Setup

Keys are stored as environment variables on the Vercel project (Settings → Environment Variables):
`ALPACA_KEY_ID`, `ALPACA_SECRET_KEY` (paper), `DATABASE_URL` (Neon Postgres), `SYSTEM_EMAIL`,
`SYSTEM_EMAIL_PASSWORD` (a Gmail **App Password**, not the account password), `SEC_USER_AGENT`,
`DASHBOARD_URL`, optionally an AI key (`ANTHROPIC_API_KEY`, or a free `GEMINI_API_KEY` from Google AI Studio) and `FAMILIES_JSON`. Vercel's FastAPI preset serves
`app.py`; the GitHub workflow `pilot-tick` only calls `/tick` and needs no secrets. Run it once by
hand from the Actions tab to check, and read the returned log.

### Local
```bash
pip install -r requirements.txt
cp .env.example .env   # fill in, then export the variables
python -m anchorline check   # tests Alpaca, Claude, email and the database
python -m anchorline tick
uvicorn dashboard.app:app --reload
python -m pytest -q    # offline simulation of the whole loop
```

Useful commands: `python -m anchorline report-preview`, `python -m anchorline close-all` (emergency stop).
