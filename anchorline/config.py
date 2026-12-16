"""Static configuration (from environment) and the pilot's default rules.

The *rules* can be changed at runtime by an authenticated email from Karthik;
the live values are stored in the database (see `rules.py`). Values here are
the starting point and the hard safety ceilings that no email can override.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# --- Accounts / services ----------------------------------------------------
ALPACA_KEY_ID = _env("ALPACA_KEY_ID")
ALPACA_SECRET_KEY = _env("ALPACA_SECRET_KEY")
# Locked to the paper endpoint. The brief forbids live trading; we refuse anything else.
ALPACA_TRADING_URL = "https://paper-api.alpaca.markets"
ALPACA_DATA_URL = "https://data.alpaca.markets"

ANTHROPIC_MODEL = _env("ANTHROPIC_MODEL", "claude-opus-5-5")
# Price per million tokens, used for the daily "cost of running" figure.
LLM_INPUT_PRICE_PER_M = float(_env("LLM_INPUT_PRICE_PER_M", "4.0"))
LLM_OUTPUT_PRICE_PER_M = float(_env("LLM_OUTPUT_PRICE_PER_M", "20.0"))
LLM_CACHE_READ_PRICE_PER_M = float(_env("LLM_CACHE_READ_PRICE_PER_M", "0.20"))
# Fixed daily infrastructure cost (hosting, DB). Free tiers -> 0.
INFRA_COST_PER_DAY_USD = float(_env("INFRA_COST_PER_DAY_USD", "0"))

# On Vercel the filesystem is read-only except /tmp; without a DATABASE_URL the
# dashboard still opens (empty) instead of crashing.
DATABASE_URL = _env("DATABASE_URL") or (
    "sqlite:////tmp/anchorline.db" if os.environ.get("VERCEL") else "sqlite:///anchorline.db")

# Email: the system's own mailbox (it sends from and reads this address).
SYSTEM_EMAIL = _env("SYSTEM_EMAIL")
SYSTEM_EMAIL_PASSWORD = _env("SYSTEM_EMAIL_PASSWORD")  # e.g. a Gmail app password
SMTP_HOST = _env("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(_env("SMTP_PORT", "465"))
IMAP_HOST = _env("IMAP_HOST", "imap.gmail.com")
REPORT_TO = _env("REPORT_TO", "squad_1@pg27.mesaschool.co")
# Only these senders can change the pilot's rules.
AUTHORISED_SENDERS = [
    s.strip().lower()
    for s in _env("AUTHORISED_SENDERS", "squad_1@pg27.mesaschool.co").split(",")
    if s.strip()
]

# SEC asks automated clients to identify themselves in the User-Agent.
SEC_USER_AGENT = _env("SEC_USER_AGENT", "AnchorlineCapitalPilot research-bot")

DASHBOARD_URL = _env("DASHBOARD_URL")

# --- Pilot window -----------------------------------------------------------
PILOT_START = _env("PILOT_START", "2026-12-14")
PILOT_END = _env("PILOT_END", "2026-12-18")
STARTING_CAPITAL = float(_env("STARTING_CAPITAL", "100000"))
MIN_COMPLETED_TRADES = 20

# When to send the daily report: US/Eastern clock time, before the 09:30 open
# (08:45 ET = 19:15 IST in December).
# 07:00 ET leaves 2.5 h of slack before the open if the scheduler runs late.
REPORT_TIME_ET = _env("REPORT_TIME_ET", "07:00")
# Entries only inside this window (ET), to avoid the opening auction chaos
# and to leave time for exits before the close.
ENTRY_START_ET = _env("ENTRY_START_ET", "09:40")
# Time-based exits (holding deadline, pilot end) start this many minutes before the
# close, so several scheduler runs get a chance even if one or two are late or lost.
FORCED_EXIT_MIN_BEFORE_CLOSE = int(_env("FORCED_EXIT_MIN_BEFORE_CLOSE", "120"))
# No new entries in the last N minutes of the session.
NO_ENTRY_MIN_BEFORE_CLOSE = int(_env("NO_ENTRY_MIN_BEFORE_CLOSE", "45"))
# On the pilot's last day, no entries after this time (ET): a trade needs time to work.
LAST_DAY_ENTRY_CUTOFF_ET = _env("LAST_DAY_ENTRY_CUTOFF_ET", "13:00")

# --- Guardrails (see GUARDRAILS.md) -------------------------------------------
DAILY_LOSS_HALT_PCT = float(_env("DAILY_LOSS_HALT_PCT", "2.5"))     # vs yesterday's close: no entries today
DRAWDOWN_PAUSE_PCT = float(_env("DRAWDOWN_PAUSE_PCT", "6"))         # vs starting capital: pause until resumed
ENTRY_TIMEOUT_MIN = int(_env("ENTRY_TIMEOUT_MIN", "10"))            # cancel unfilled entries after this
ENTRY_LIMIT_SLIPPAGE_PCT = float(_env("ENTRY_LIMIT_SLIPPAGE_PCT", "0.5"))
MAX_QUOTE_AGE_MIN = int(_env("MAX_QUOTE_AGE_MIN", "15"))            # stale price -> no entry
MAX_SPREAD_PCT = float(_env("MAX_SPREAD_PCT", "1.0"))
MAX_DAY_MOVE_PCT = float(_env("MAX_DAY_MOVE_PCT", "25"))            # bigger moves: bad data / halt risk
STOP_COOLDOWN_DAYS = int(_env("STOP_COOLDOWN_DAYS", "3"))           # no re-entry after a stop-loss
HARD_MAX_ORDER_USD = float(_env("HARD_MAX_ORDER_USD", "25000"))     # absolute cap on any single buy
LLM_DAILY_BUDGET_USD = float(_env("LLM_DAILY_BUDGET_USD", "3"))     # then rule-based fallback
TICK_TIME_BUDGET_S = int(_env("TICK_TIME_BUDGET_S", "200"))         # Vercel kills at 300 s
MAX_REPLIES_PER_SENDER_PER_DAY = 10

# Lock in gains: once a position is up LOCK_GAIN_AT_PCT, its stop-loss moves up to the
# buy price (+ a little for costs), so a winner cannot turn into a loser. From
# TRAIL_FROM_PCT up, the stop follows the highest price seen, TRAIL_PCT below it.
# Stops only ever move up.
LOCK_GAIN_AT_PCT = float(_env("LOCK_GAIN_AT_PCT", "2"))
LOCK_GAIN_BUFFER_PCT = float(_env("LOCK_GAIN_BUFFER_PCT", "0.2"))
TRAIL_FROM_PCT = float(_env("TRAIL_FROM_PCT", "4"))
TRAIL_PCT = float(_env("TRAIL_PCT", "2"))


# --- Hard ceilings: no email can push the rules past these ------------------
HARD_MAX_POSITION_PCT = 25.0
HARD_MIN_CASH_RESERVE_PCT = 2.0
HARD_MAX_HOLD_DAYS = 3  # the committee's own limit
HARD_MAX_STOP_LOSS_PCT = 15.0


@dataclass
class Rules:
    """The pilot's live rules. Defaults follow the brief, set conservatively."""

    max_position_pct: float = 10.0          # brief: no stock > 10% of portfolio
    target_position_pct: float = 8.0        # buy at 8% so price drift stays under 10%
    cash_reserve_pct: float = 10.0          # account must never run out of cash
    max_hold_trading_days: int = 3          # sell within three trading days
    max_new_trades_per_day: int = 8
    max_open_positions: int = 10
    min_confidence: float = 0.6             # analyst confidence needed to trade
    stop_loss_pct: float = 4.0
    take_profit_pct: float = 8.0
    trading_paused: bool = False
    blocked_symbols: list[str] = field(default_factory=list)
    allowed_symbols: list[str] = field(default_factory=list)  # empty = any
    min_price: float = 5.0                  # avoid penny stocks
    min_avg_dollar_volume: float = 20_000_000
    close_all_at_pilot_end: bool = True
    extra_instructions: list[str] = field(default_factory=list)

    def clamp(self) -> list[str]:
        """Force rules inside the hard ceilings. Returns notes on anything clamped."""
        notes = []
        if self.max_position_pct > HARD_MAX_POSITION_PCT:
            notes.append(f"max_position_pct {self.max_position_pct} capped at {HARD_MAX_POSITION_PCT}")
            self.max_position_pct = HARD_MAX_POSITION_PCT
        if self.max_position_pct <= 0:
            self.max_position_pct = 1.0
        if self.target_position_pct > self.max_position_pct * 0.9:
            self.target_position_pct = round(self.max_position_pct * 0.8, 2)
        if self.cash_reserve_pct < HARD_MIN_CASH_RESERVE_PCT:
            notes.append(f"cash_reserve_pct raised to {HARD_MIN_CASH_RESERVE_PCT}")
            self.cash_reserve_pct = HARD_MIN_CASH_RESERVE_PCT
        if self.max_hold_trading_days > HARD_MAX_HOLD_DAYS:
            notes.append(f"max_hold_trading_days capped at {HARD_MAX_HOLD_DAYS}")
            self.max_hold_trading_days = HARD_MAX_HOLD_DAYS
        if self.max_hold_trading_days < 1:
            self.max_hold_trading_days = 1
        if self.stop_loss_pct > HARD_MAX_STOP_LOSS_PCT:
            notes.append(f"stop_loss_pct capped at {HARD_MAX_STOP_LOSS_PCT}")
            self.stop_loss_pct = HARD_MAX_STOP_LOSS_PCT
        self.stop_loss_pct = max(self.stop_loss_pct, 0.5)
        self.take_profit_pct = max(self.take_profit_pct, 0.5)
        self.min_confidence = min(max(self.min_confidence, 0.0), 1.0)
        self.blocked_symbols = sorted({s.upper() for s in self.blocked_symbols})
        self.allowed_symbols = sorted({s.upper() for s in self.allowed_symbols})
        return notes
