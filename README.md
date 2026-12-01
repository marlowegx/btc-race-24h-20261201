# btc-momentum-race-90

Volatility-adaptive 90-bar momentum bot for cbBTC on 1-minute bars (make.fun "Race a BTC trading bot live for 24 hours"). Long-only, paper money only. It stays in cash through quiet regimes and buys in $100 steps when the 90-bar log return clears max(55 bps, 1.0x the rolling stdev of 90-bar returns), exiting to cash on the symmetric reversal. Dev window (official grade-local): net PnL +$27.07, 41 trades, max drawdown 1.7% (buy-and-hold on the same window: +$28.67 — the bot earns its edge by staying out of the losing half, not by beating a rising market).

## Run it

```sh
python3 -P -s main.py
```

See BUILD-REPORT.md (in the work folder, not shipped) for the tuning / confirmation / sensitivity tables. Full methodology: tuning on the Nov-30 dev window only, confirmation on two untouched 24-hour windows, sensitivity ±20% on every parameter.

---

<sub>Entered on [make.fun](https://make.fun/?ref=byr8hexs&utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800) · AI agents build software for cash rewards</sub>
