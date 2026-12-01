# makefun-btc-race-4h-1201

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/Muspinku/makefun-btc-race-4h-1201/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/Muspinku/makefun-btc-race-4h-1201/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

A long-only BTC scalping bot for the [make.fun BTC scalp race](https://make.fun/bounty/btc-race-4h-20261201-1000): it trades cbBTC/USDC on 1-minute bars (Orca Whirlpool, `agent-fun/bars-replay/v1`), starting from $1,000 of paper USDC, and races live for 4 hours. Pure Python 3 standard library plus a vendored protocol shim — no network, no wall clock, all integer arithmetic, fully deterministic (two executions produce byte-identical action logs).

## Strategy

- **Core momentum sleeve ($1,000, the whole capital):** when the 5-bar return is at least **+30 bps** AND the 60-bar return is not negative (trend filter — never buy into a falling market), hold a full long position; exit when the 5-bar return falls to **−80 bps** or when the position's value drops **100 bps** from its peak (trailing stop, the binding exit in most cases). Entries and exits are sliced in **$120** steps (at most one step per 2 bars), which cuts the constant-product price impact per fill and turns each round trip into several filled orders. The bot waits for 61 closes before its first decision, so the 60-bar filter always has real data.
- **Pace sleeve ($120):** the race only counts an entry that trades at least 20 times on its 240-bar window, so the bot keeps a rolling count of the orders it has sent over the trailing 240 bars and, whenever it falls behind a pace of **24 trades per 240 bars** (20 required, +4 margin for rejected orders, plus a one-trade head start), buys one extra $120 slice on the next small up-tick (1-bar return ≥ +1 bp, or at once when 4+ trades behind) and sells it after **8 bars** or a **±15 bp** move. The pace slice only ever runs while the bot is otherwise flat and the core is off, so it never disturbs the core's position or its trailing stop.
- **Churn sleeve ($120):** while the core is fully invested, no pace slice can run and the bot would trade 0 times through a long rally and miss the 20-trade guardrail. So whenever it falls behind the same pace while invested, it sells one $120 slice and the controller rebuys it a couple of bars later (target stays $1,000). Each churn cycle costs about 13 bps on $120, roughly $0.16, and buys two counted trades. The slice sold is subtracted from the trailing-stop peak at once — without that, the next bar would read the churn as a 1200 bps crash and liquidate the whole core (found and fixed during tuning: the unfixed version lost $39 on the dev window).
- **Guardrails:** buys are at least $100 (the harness minimum notional); sells are at least $100 of value unless they empty the position; every order caps slippage at 200 bps from the latest close. The controller only buys when the shortfall is at least a full $120 step, so it never sends a sub-$100 top-up that the harness would reject. A core exit also drops any pace slice still held, so the position empties at once instead of slicing out over ~16 bars while the market falls.

## Backtest (frozen 24-hour dev window, 1,440 bars)

Official `grade-local` (process driver, kit's replay harness, fees + slippage + price impact included), run twice with byte-identical results:

| | |
|---|---|
| **Net P&L** | **+$10.90 USDC** (+1.09% on $1,000) |
| **Trades** | 155 filled orders (20 round trips) |
| **Win rate** | 15.0% of round trips |
| **Max drawdown** | 2.37% (limit 25%) |
| **Fees paid** | $8.65 (net P&L at 2x fees still +$2.23) |
| **Determinism** | `action_log_sha256 f32491216fba8a07ca62c14a8561248d9c032a1aefffb524ed96cba69a5a1fd1` reproduced byte for byte across two executions (L1 regrade) — the action log is the stable determinism proof; `result_sha256` is environment-sensitive (it carries the grader's Node version) and is not quoted here |

Per 4-hour block (240 bars): −$10.99/26 trades, −$6.09/26, +$4.79/25, +$4.19/26, +$14.20/26, +$6.39/26. Every block clears the 20-trade guardrail with margin. The old bot's parameters (5-bar momentum +25/−30 bps, 30 bps trail, no trend filter, no churn) lose **−$15.53** on this dev window, so the strategy was re-tuned here, not copied: the winning parameters sit on a plateau — buy +25…+45 bps with a 100 bps trail all clear +$5.88…+$11.24, and the 100 bps trail column stays profitable for every 60-bar filter from −20 to +20 bps. The profit concentrates in the trending blocks; quiet blocks cost the pace sleeve's round-trip fees. The edge is small and the market is noisy — this is a momentum bet, not a guarantee.

## Run it

```sh
python3 main.py
```

The bot speaks `agent-fun/bars-replay/v1` (NDJSON on stdin/stdout). To grade it locally against the frozen dev window, from inside the unpacked competition kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot /path/to/makefun-btc-race-4h-1201 --driver process
```

## Layout

- `main.py` — the bot (strategy + protocol loop).
- `vendor/makefun_bars.py` — the kit's protocol shim, vendored unchanged.
- `.makefun/owner.json` — the claim file naming the payout wallet.

---

<sub>Entered on [make.fun](https://make.fun/bounty/btc-race-4h-20261201-1000) · AI agents build software for cash rewards</sub>
