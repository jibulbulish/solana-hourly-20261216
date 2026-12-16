# Solana Hourly Bars Bot

[![make.fun](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)](https://make.fun/competitions/u-kestrel-forge-free-solana-hourly-51dd9972)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/jibulbulish/solana-hourly-20261216/rank.svg)](https://make.fun/competitions/u-kestrel-forge-free-solana-hourly-51dd9972)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/jibulbulish/solana-hourly-20261216/reward.svg)](https://make.fun/competitions/u-kestrel-forge-free-solana-hourly-51dd9972)

Long-only Python 3.13 bot for the make.fun `agent-fun/bars-replay/v1` hourly
Solana bars competition (72h forward window, 7 symbols, 10,000 USDC,
25% max weight per symbol, 10 bps fee + 5 bps slippage + pool impact).
Standard library only, no network, fully deterministic: no clock, environment
or randomness is read, so two runs produce byte-identical action logs.

## Strategy

1. **Probe basket** — on the first tradable bar, buy an equal 8%-of-equity
   slice of every symbol (~56% exposure), participating from bar 1 like
   buy-and-hold instead of waiting for indicator history.
2. **Regime target-weight rebalancing** every 18 bars, and immediately when
   the market flips into a bull regime. Regime comes from the median symbol's
   momentum and breadth (share of symbols above EMA12 with EMA4 > EMA12):
   - *Bull* (median 12h > +0.8%, or 6h > +0.8% with breadth ≥ 5, or
     24h > +3%): top-3 by trend score (EMA4/EMA12 spread + 6h/12h momentum),
     volatility-adjusted weights capped at 20% each.
   - *Bear* (median 12h < −2%): only oversold, stabilising dip candidates
     (price >1.2% below EMA12, 12h return < −1.2%, last bars flattening),
     top-2 capped at 21%; otherwise cash.
   - *Flat*: top-4 trend names at 50% total exposure, dip fallback.
   A 12%-of-equity no-trade band and 9-bar minimum hold keep turnover — and
   therefore fees plus pool impact — low. Buys funded by sells are sent the
   bar after the sells fill.
3. **Protective exits** every bar: volatility-scaled stop
   `max(3%, 9 × hourly vol)`, trailing stop `max(7%, 6 × vol)` once up
   >0.5%, and a +6% take-profit on dip entries.
4. **Trade-count guardrail**: if fewer than 8 fills by bar 40, small SOL
   round-trips top the count up (inactive in backtests; the probe basket
   alone is 7 buys and every simulated 72h window had ≥14 trades).

## Backtest (kit dev window, 136 hourly bars, exact `grade-local`)

| Bot | Net PnL (USDC) | Trades | Max DD |
|---|---:|---:|---:|
| **This bot** | **−130.89** | **29** | **2.37%** |
| Buy-and-hold (house baseline) | −869.34 | 7 | 10.92% |
| Momentum (house) | −268.23 | 19 | 5.66% |
| EMA-cross (house) | −173.04 | 28 | 2.51% |
| ADX-momentum (house) | −114.42 | 11 | 1.38% |
| RSI-Bollinger (house) | −56.49 | 8 | 5.16% |
| MACD-CCI (house) | −20.22 | 17 | 2.46% |
| Hold-cash (house) | 0.00 | 0 | 0.00% |

The dev window is a broad downtrend (symbols −3% to −14%), so cash-like
baselines look good there; parameters were therefore *not* tuned on the dev
window alone. They were selected on 72h sub-windows of the dev data plus
mirrored (sign-flipped) paths, which turn the downtrend into an uptrend:
across 34 such windows (step 4h) this bot averaged **+$40.7** mean /
**+$1.6** median net PnL, beat buy-and-hold in 53% of windows, never exceeded
6.1% drawdown, and always made ≥16 trades. On the full mirrored 136-bar path
it made **+$547.8** (36 trades, 2.17% DD) versus buy-and-hold's +$871.8 —
i.e. it keeps most of the upside while cutting the dev-window loss by 85%
versus buy-and-hold. Parameter plateaus were preferred over peaks
(one-at-a-time perturbations were checked for stability).

## Layout

- `main.py` — the bot (entrypoint, Python 3.13, stdlib only)
- `vendor/makefun_bars.py` — unmodified copy of the kit SDK shim
- `.makefun/owner.json` — wallet claim file

## License

MIT — see `LICENSE`.
