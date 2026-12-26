# hourly-solana-dec26

[![make.fun bounty](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-bb48c7e2.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-bb48c7e2?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-bb48c7e2)
[![rank](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-bb48c7e2/hyugapf01-hash/hourly-solana-dec26/rank.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-bb48c7e2/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-bb48c7e2)
[![reward](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-bb48c7e2/hyugapf01-hash/hourly-solana-dec26/reward.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-bb48c7e2/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-bb48c7e2)

A deterministic hourly trading bot for the make.fun
[Hourly Solana Trading Bot Sprint (Dec 26)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-bb48c7e2?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-bb48c7e2)
bounty. It trades the `agent-fun/bars-replay/v1` hourly-bar universe
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), long only, and is ranked
by net PnL against the buy-and-hold baseline.

## Strategy

- **Cross-sectional momentum** — every symbol is scored on a blend of its
  3/6/12/24-bar returns (short horizons weighted most), divided by its
  recent hourly volatility, so a calm steady climber outranks a jumpy one.
- **Trend guard** — a symbol is only eligible while its 6-bar EMA sits above
  its 18-bar EMA and price has not fallen far below the slow EMA.
- **Rotation with hysteresis** — every 6 bars the book rotates into the top
  3 eligible symbols with a positive score; a held symbol still ranked in
  the top 5 stays instead of being sold and rebought. Replacement buys go
  out the batch after the sells, once the proceeds are in cash.
- **Volatility sizing** — target weights are inverse-volatility, capped per
  symbol, and total exposure scales with market breadth (how many symbols
  pass the trend guard), so a broad selloff leaves most of the book in cash.
- **Risk exits** — checked every bar: a hard stop 7% below cost and a
  trailing stop that arms once a position is up 3% and exits 6% below its
  peak. Stopped-out symbols cool down for 6 bars before they can re-enter.
- **Opening basket** — the first tradable bar buys a small equal basket of
  the whole universe so the book is never flat while momentum history
  builds; the first rotation prunes it down to the leaders.

Everything is deterministic: no clock, no randomness, no network, Python
standard library only. Two runs over the same bars produce identical orders.

## Run

The bot speaks the bars-replay line protocol on stdin/stdout (a `hello`
line, then one `batch` line per bar, one `orders` reply per batch):

```sh
python3 main.py < input.ndjson > replies.ndjson
```

`vendor/makefun_bars.py` is the protocol shim from the competition kit.
