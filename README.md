# Patient Momentum Rotation — Solana 1H Bars

[![make.fun](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397.svg)](https://make.fun/c/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![rank](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/yuyan5319-crypto/makefun-u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/rank.svg)](https://make.fun/c/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![reward](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/yuyan5319-crypto/makefun-u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/reward.svg)](https://make.fun/c/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)

A deterministic, long-only trading bot for make.fun's hourly Solana bars
replay harness (`agent-fun/bars-replay/v1`), written in plain Python 3
with no dependencies. Entrypoint: `main.py`, speaking newline-delimited
JSON on stdin/stdout; orders decided on one bar fill at the next bar's
open.

## Strategy

The final window is only 72 hourly bars and the bar to beat is
buy-and-hold, so the bot is built around one asymmetry: be fully
invested in the strongest names when the tape trends up, and be in cash
when it does not.

- **Wait for a readable trend.** No real allocation until ~18 hourly
  closes exist per symbol; short-window momentum on this universe is
  mostly noise and churn.
- **Rank by blended momentum.** Every 5 bars, score each symbol by
  `0.5·r18h + 0.3·r8h + 0.2·r4h` and hold the top four with a positive
  score, each at the 25% weight cap.
- **Cut fast, re-enter slowly.** A held name down more than 2.5% over
  6 hours is sold immediately between rebalances; names that drop out
  of the top four (or turn non-positive) are sold at the rebalance.
- **Cash is a position.** If no symbol has a positive blended score,
  the portfolio goes to cash instead of riding a falling market down
  with buy-and-hold.
- **Probe sleeve.** A tiny ~$35-per-symbol buy on the second tradable
  bar keeps the minimum-trades guardrail in reach and gives every
  symbol a live position; a late-window check realises small positions
  if fills are still below the guardrail.
- **Costs respected.** Buys are sized against cash on hand only (sell
  proceeds do not fund same-reply buys), dust positions are left alone,
  and rebalances only trade when a position is meaningfully off target.

The bot is deterministic (no clock, environment, or randomness; ranking
ties break by symbol name), handles missing bars and malformed values
defensively, and always answers every batch with exactly one reply.

## Run

The grader runs `python3 main.py` and feeds it the bars protocol. There
is nothing to install and no configuration.
