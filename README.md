# Polar Night — SOL Hourly Sprint bot

![competition](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242.svg)
![rank](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/Anuelss/makefun-polar-night-sol-20261216/rank.svg)
![reward](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/Anuelss/makefun-polar-night-sol-20261216/reward.svg)

Entry for the [make.fun](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)
"Polar Night SOL Hourly Sprint" bounty: a paper-trading bot for the
agent-fun/bars-replay/v1 hourly Solana bars harness, ranked by paper Net PnL
against a buy-and-hold baseline. Nothing trades for real.

`main.py` is pure Python standard library, single file, deterministic.
It ranks the seven symbols by 6/12/24-bar momentum penalised by hourly
volatility, lets market breadth and the median 12-bar return set total
exposure (small probe in a falling tape, near-full in a broad uptrend),
holds at most four names with cluster caps (never SOL + JITOSOL together,
at most two memecoins), changes targets only every six bars through wide
hysteresis bands to avoid fee churn, and exits on trend break, stop loss,
or trailing drawdown.

## License

MIT — see [LICENSE](LICENSE).
