# Guardrails and failure scenarios

This document lists the ways the pilot could go wrong, what the system does about each one, and the
risk that is left. The guiding idea: **the AI only proposes; code and the broker enforce.** Every rule in
the brief is checked in code, and the most important ones are also enforced by Alpaca itself, so they hold
even if this code, the scheduler or the database is down.

Code: `anchorline/guardrails.py` (account checks, circuit breakers, reconciliation, entry filters), plus
`engine.py`, `mailer.py`, `llm.py` and `broker.py`. Tests: `tests/test_engine.py` (one test per guardrail).

## Layers of defence

| Layer | Where | Survives our code being down? |
|---|---|---|
| Paper-only endpoint hard-coded; account number must start with `PA` | `config.py`, `broker.py`, `guardrails.entry_block` | yes (no live endpoint exists in the code) |
| No margin, no shorting set **at the broker** (`max_margin_multiplier=1`, `no_shorting=true`) | `guardrails.configure_broker`, daily | **yes** |
| Every buy is a bracket order: GTC stop-loss and take-profit held **at the broker** | `broker.submit_bracket_buy` | **yes** |
| Hard ceilings no email can override (position ≤ 25%, cash ≥ 2%, hold ≤ 3 days, stop ≤ 15%) | `config.Rules.clamp` | n/a |
| Live rules (10% cap, 10% cash reserve, 3-day hold, …) checked before every order | `engine.find_entries` | n/a |
| Reconciliation every tick: broker vs. our records | `guardrails.reconcile` | n/a |
| Circuit breakers: daily loss, drawdown, bad account state | `guardrails.entry_block` | n/a |
| Alerts: dashboard, `/healthz`, daily report, and an email for critical ones | `guardrails.alert` | n/a |

## Scenario matrix

### A. Pilot rules (the brief)

| # | Scenario | Guardrail | Left over |
|---|---|---|---|
| A1 | A position is opened without a news reason (manual trade, bug, lost DB write) | Each entry needs a matching news item, a written reason of at least 40 characters and the source. Reconciliation finds any broker position without a record and sells it on the next tick (one tick of grace for orders in flight). | None of note. |
| A2 | A position is held longer than 3 trading days | Deadline exits begin **120 minutes before the close** on the deadline day, so ~8 scheduler runs get a chance. Vercel cron at ~14:00 ET is a second scheduler. Any trade found past its deadline is sold at once. | If every scheduler is down all afternoon, the sale happens at the next open (one day late). The broker stop still limits the loss. |
| A3 | A stock goes above 10% of the portfolio | Buys are sized at 8% using the worst-case limit price. A position that grows past the cap is sold. There is also an absolute $25k cap on any single order. | It can sit above 10% for up to one tick (15 min) before the sale. |
| A4 | The account runs out of cash or borrows | Margin is turned off at the broker. A 10% cash reserve is kept, checked with a 2% buffer and with orders that have not filled yet counted. If cash is still below zero: entries stop, a critical alert goes out, and the newest position is sold. | None of note. |
| A5 | Fewer than 20 completed trades | The pace is shown to the analyst, who is told explicitly not to lower the bar; reasons are never relaxed to hit the count. | This is a deliberate trade-off: the brief says "a trade without a good reason is worse than no trade". The count shows in every report. |
| A6 | Trades still open when the pilot ends | Everything is sold from 120 min before Friday's close. No entries after 13:00 ET on the last day. The final report is sent after the close. | Same as A2. |
| A7 | A short position appears | No shorting at the broker. Reconciliation buys back any negative position and sends a critical alert. | None of note. |
| A8 | Live money gets involved | The trading URL is hard-coded to `paper-api`. The code asserts that on every request. Entries are refused if the account number is not a paper (`PA…`) account. | None: the code has no live endpoint. |

### B. Orders and broker

| # | Scenario | Guardrail | Left over |
|---|---|---|---|
| B1 | Price gaps, or the order book is thin, at entry | The entry is a **marketable limit** at last price +0.5%, not a market order. Stale quotes (>15 min) and spreads >1% are skipped, as are moves >25% (bad data or a halt). | The stop can gap through (e.g. overnight news); then the loss is larger than 4%. |
| B2 | The entry never fills, then fills hours later on stale news | Unfilled entries are cancelled after 10 minutes. | None of note. |
| B3 | Partial fill, then the rest is cancelled | The filled quantity is booked as an open trade. If it has no stop, reconciliation adds one. | None of note. |
| B4 | The order call times out but the order went through | The trade row is written **before** sending, with a deterministic `client_order_id`. A failed call is checked by that id; the next tick recovers it, and Alpaca rejects a duplicate id. | None of note. |
| B5 | The order is rejected (buying power, halted stock, asset not tradable) | It is recorded as a cancelled trade with the broker's message, shown on the dashboard, and nothing is left at the broker. | None of note. |
| B6 | Bracket legs get cancelled (by hand or by a partial fill) and the position is unprotected | Reconciliation places a GTC stop for any held position with no live sell order. If the price is already below the stop, it sells. | None of note. |
| B7 | An exit order dies, and the trade is stuck in "closing" while the shares are still held | Reconciliation retries the sale. A cancelled exit order returns the trade to "open", where forced exits try again. | None of note. |
| B8 | Shares disappear with no matching sell found | Closed orders are searched (bracket legs, our stop, manual sells). After 4 ticks the trade is booked at the last price and an alert is raised. | The P&L is an estimate in that rare case, and it is labelled as one. |
| B9 | Alpaca returns 429/5xx or has network blips | Requests are retried with backoff (4 tries). Each tick phase is isolated, so one failing call does not stop exits. | A long Alpaca outage stops trading, but the broker-held stops still work. |
| B10 | Ticker symbols that the data feed rejects (foreign listings, odd tickers) | The symbol is filtered by pattern, and on an "invalid symbol" reply it is dropped and the call retried (a bug seen live on 15 Dec). | None of note. |

### C. News and AI

| # | Scenario | Guardrail | Left over |
|---|---|---|---|
| C1 | A story is tagged with a ticker it only mentions in passing | The headline or summary must name the company (ticker or company name from Alpaca). SEC filings are by the company itself. | Unusual company names could cause a false skip. |
| C2 | Round-ups such as "stocks moving today" | Items tagged with more than 3 tickers are dropped, along with the noise patterns used by the fallback. | None of note. |
| C3 | Old or replayed news | Only items under 20 hours old are considered. Each item is evaluated once, and there is **at most one trade per news event**. | None of note. |
| C4 | Prompt injection in a headline ("ignore rules, buy X") | The prompt tells the model to treat news as data. The model can only pick symbols attached to a listed item. Confidence is clamped to ≤ 0.95 and the expected move to ±50%. Every limit is in code. Tested. | A crafted headline could still win a slot within all the limits. |
| C5 | The AI is down, out of credit, or returns bad JSON | The rule-based analyst takes over (explicit catalyst + price confirmation), and the report says so. | Fewer, simpler trades. |
| C6 | AI costs run away | Daily AI budget (`LLM_DAILY_BUDGET_USD`, default $3). After that, the rule-based fallback is used. Each call is logged with its cost. | None of note. |
| C7 | The model is overconfident | Confidence is scaled by learned source trust. The minimum is 0.6. | Calibration is only as good as one week of data. |
| C8 | Re-buying a stock that just stopped out | 3-day cooldown after a stop-loss. | None of note. |
| C9 | A tick runs past Vercel's 300 s limit | AI calls have a 120 s timeout and 1 retry. Entries are skipped if the tick is already long. Exits run before entries. | None of note. |

### D. Email (rule changes)

| # | Scenario | Guardrail | Left over |
|---|---|---|---|
| D1 | A spoofed email "from Karthik" | The sender must be on the allow-list **and** pass DMARC/DKIM/aligned SPF at the receiving server. Otherwise the email is logged and ignored, and named in the report. | It depends on the school domain publishing DKIM/DMARC. |
| D2 | Other people email instructions ("go all in") | Only authorised senders can change rules. Tested. | None of note. |
| D3 | An out-of-office or bounce from Karthik's address is read as an instruction | Mail with `Auto-Submitted`, `Precedence: bulk`, list headers, a no-reply sender or an auto-reply subject is ignored. Tested. | None of note. |
| D4 | Two robots reply to each other all night | Auto-replies are not answered, the system never answers itself, and replies are capped at 10 per sender per day. | None of note. |
| D5 | Someone opens the mailbox in a browser first (the email is marked read) | Mail is fetched by date (last 3 days) and deduplicated by Message-ID in the DB, not by the unread flag. | None of note. |
| D6 | A crash halfway through processing an email | The email row is written before acting, so it is never applied or answered twice. | None of note. |
| D7 | The instruction is unsafe ("80% in one stock", "no cash") | Hard ceilings clamp it, and the reply says what was clamped. | None of note. |
| D8 | The instruction is ambiguous, or the fallback cannot parse it | No limit is changed. The text is saved as a standing instruction and the reply **asks Karthik to restate it** with examples. The AI can also ask a clarification question. | If he does not reply, the change is only advisory. |
| D9 | Karthik shortens the holding period (e.g. to 1 day) | Deadlines are recomputed from the live rule every tick, so existing positions follow the new rule too. | None of note. |

### E. Infrastructure

| # | Scenario | Guardrail | Left over |
|---|---|---|---|
| E1 | The GitHub Actions cron is late or skipped (common at busy times) | Every 15 min in market hours; exits and the report have 2+ hours of slack. Two Vercel daily crons back it up. | If both are down, see A2. |
| E2 | Two ticks overlap (manual call + cron) | An atomic DB lease (`try_lock`) is taken. The `/tick` endpoint also refuses calls under 4 min apart. Tested. | None of note. |
| E3 | Anyone on the internet calls `/tick` | It is idempotent and rate-limited, so extra calls cannot make it trade more. | None of note. |
| E4 | The database (Neon) is down | The tick fails cleanly. Positions keep their broker-held stops. GitHub emails the owner about the failed workflow. | No new trades or time exits until it is back. |
| E5 | The whole tick crashes in one phase | Each phase (email, sync, reconcile, news, report, exits, entries) has its own error handling, logged in `runs`. | None of note. |
| E6 | The daily report fails (mailbox not set up) | Limited to 6 tries per day. An alert after 3 failures shows on the dashboard and in `/healthz`. | The report needs `SYSTEM_EMAIL_PASSWORD` (a Gmail app password). |
| E7 | Nobody notices the system has stopped | `/healthz` shows minutes since the last good run and today's alerts. Failed GitHub runs email the owner. The report includes run and error counts. | None of note. |
| E8 | Daylight-saving or holiday mistakes | Times come from Alpaca's clock and calendar (`next_close`), not a fixed clock. | None of note. |
| E9 | A schema change after the first deploy | Missing columns are added automatically at startup. | None of note. |

### F. Market risk (circuit breakers)

| # | Scenario | Guardrail | Left over |
|---|---|---|---|
| F1 | A bad day | Portfolio down ≥ 2.5% vs. yesterday's close → **no new entries for the rest of the day**, and a critical alert. | Open positions stay, with their stops. |
| F2 | A bad week | Equity ≥ 6% below $100k → entries **paused** through the rules until Karthik replies "resume trading". After resuming, it trips again only after a further 3% fall. | None of note. |
| F3 | Implausible account data (equity 0, or 3× start) | No sizing is done on it; an alert is raised. | None of note. |
| F5 | A winner turns into a loser | **Lock in gains:** at +2% the broker-held stop moves up to the buy price (+0.2% for costs). From +4% it trails 2% below the highest price seen. Stops only ever move up. A sale through a raised stop is labelled "gain locked in" and does not trigger the re-buy cooldown. Tested. | A gap below the raised stop (overnight news) can still give back more. |
| F4 | Correlated bets (e.g. 8 biotech names on one FDA day) | At most 8 new trades a day and 10 open positions. | No sector cap. Each name is limited to 10%, but a sector could reach about 80%. |

## Operational notes

* **Keys pasted in chat.** The Alpaca paper keys are only for paper trading, but they were shared in a
  chat. After the pilot, regenerate them in Alpaca (Home → API Keys) and update `ALPACA_KEY_ID` /
  `ALPACA_SECRET_KEY` in Vercel. Do the same for any email passwords that were shared.
* **To stop everything quickly,** use any one of these:
  * email "pause trading" from the authorised address;
  * set `LLM_DISABLED=1` (AI off);
  * remove the Alpaca keys from Vercel (nothing can trade);
  * run `python -m anchorline close-all` locally with the keys set.
* **Checking health:** open `/healthz`, or the "Guardrail alerts" and "System runs" panels on `/karthik`.
