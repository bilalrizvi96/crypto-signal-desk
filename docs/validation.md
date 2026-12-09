# Strategy validation (2026-12-09)

Every entry rule in `strategy.entry_checklist` stays only where this test
showed that it helps.

## How it was tested

- **Data:** real Binance bars for the 46 coins the desk scans. 1000 bars per
  timeframe: about 5½ months of 4h bars, 2¾ years of daily bars, and 3½ days
  of 5m bars.
- **Replay:** at every bar, `build_signal` sees only the data up to that bar.
  Each fired setup plays out with the paper broker's exits: half off at
  target 1, then the stop moves to entry, then target 2, a timeout, or the
  stop. Stop-first is assumed whenever a bar touches both.
- **Costs:** 0.05% taker fee plus 0.02% slippage on each side.
- **One trade at a time per coin.**
- **Walk-forward:** setups are split by time. The first 67% are "early" and
  the last 33% are "late". Nothing is tuned per coin, so "late" behaves as an
  out-of-sample period. Walk-forward efficiency = late avg R ÷ early avg R.
- **Parameter stability:** the score threshold was swept from 40 to 70. Swing
  and long-term stay positive across the whole band. Scalp stays negative
  across the whole band.
- **Reproduce it:** run the replay scripts (collect.py, analyze.py) again on
  fresh data before trusting these numbers months from now.

## What each rule did (avg R a trade, after costs)

| Rule | Swing 4h | Long-term 1d | Scalp 5m |
|---|---|---|---|
| none (old rules) | +0.129 | +0.188 | −0.302 |
| higher-timeframe trend must agree | **+0.157**, holds early and late | +0.198, but −0.06 late | −0.243 |
| RSI not overbought (long < 70) | +0.072, worse | +0.217 | −0.260 |
| RSI momentum (long ≥ 50) | +0.130 | +0.188 | −0.303 |
| RSI zone (long 40–70) + right side of the 200 EMA | +0.077, worse | **+0.236**, same early and late | −0.255 |
| volume ≥ 20-bar average | +0.123 | +0.196 | −0.279 |
| EMA 9/21/50 stack lined up | +0.127 | +0.193 | −0.309 |
| price near the 21 EMA (pullback) | +0.070 | +0.007 | −0.282 |

The EMA 9/21/50 stack is already the largest vote in the score, so making it
a hard rule as well added nothing.

## Rules kept

| Mode | Hard rules |
|---|---|
| swing | daily trend must agree; RSI ≥ 50 for longs, ≤ 50 for shorts |
| long-term | weekly trend not against the trade; longs above the 200 EMA, shorts below; RSI 40–70 for longs, 30–60 for shorts |
| scalp | weekly trend not against the trade; 200 EMA side; RSI zone. **Watch only**: no exchange orders |

Volume and the EMA stack appear on every card as information, but they don't
block a trade.

## Result with the kept rules

| | Before | After | Early → late | Efficiency |
|---|---|---|---|---|
| swing | +0.129R (834) | **+0.159R** (722) | +0.175 → +0.115 | 0.66 |
| swing longs | +0.257R | +0.267R | | |
| swing shorts | +0.004R | +0.052R | | |
| long-term | +0.188R (297) | **+0.254R** (189) | +0.242 → +0.275 | 1.13 |
| long-term longs | +0.216R | +0.290R | +0.412 → +0.091 | 0.22 (weak lately) |
| long-term shorts | +0.153R | +0.213R | | |
| scalp | −0.302R (1350) | −0.220R (751) | still negative | fails |

Scalp shorts were the worst of everything tested: −0.36R a trade before the
new rules and −0.25R after.

## Not backtested

These checks are risk rules, not edges. They can only skip trades, never add
any:

- spread, depth and 24h-volume checks
- the second-price-source check
- funding-rate crowding
- Fear & Greed
- the losing-streak pause
- the slippage alarm

## Intraday mode (1h entries), added 2026-12-09

Entry 1h, confirm 4h, bias 1d; daily trend must agree and RSI must sit on the
trend's side of 50. About 6 weeks of 1h bars, 36 big coins:

| score | trades | avg R | early → late |
|---|---|---|---|
| >= 50 | 641 | +0.101 | +0.072 → +0.152 |
| **>= 60** | 578 | **+0.151** | +0.129 → +0.189 |
| >= 70 | 511 | +0.140 | +0.126 → +0.165 |

That window was a falling market, so 95% of these trades were shorts. Spot
can't place shorts, and the 29 longs are too few to judge. Intraday is
practice-only until its own record holds up in another kind of market.

## Whole-account simulation (swing + long-term, $100 start, 131 days)

Rules: one trade per coin, risk as a % of current equity, and total money in
open trades no more than equity × leverage.

| coins / sides | at once | risk | leverage | trades a month | per month | worst drop |
|---|---|---|---|---|---|---|
| big coins, longs only (spot) | 3 | 2% | 1× | 20 | +10.6% | 7.6% |
| big coins, longs only | 5 | 2% | 1× | 24 | +9.1% | 10.0% |
| big coins, longs only | 5 | 2% | 3× | 29 | +16.2% | 10.8% |
| big coins, longs only | 8 | 2% | 3× | 38 | +18.8% | 13.6% |
| all coins, both sides | 8 | 2% | 3× | 68 | +29.0% | 19.1% |

Caveats: the simulation has no coin-history gate and covers one 4½-month
stretch. It also assumes the desk runs every hour of every day. Expect live
results to be lower.
