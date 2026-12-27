# Meridian Carry

A volatility-targeted carry sleeve for major forex pairs on
predicted.gg paper markets. Nine pairs (EUR-USD, GBP-USD, AUD-USD,
USD-CAD, USD-CHF, USD-JPY, EUR-JPY, EUR-GBP and USD-MXN, all on the
Massive FX list) are weighted by inverse 20-day realised volatility.
Each pair's signal is 0.8 times its carry score (the approximate
annualised overnight rate differential earned long the base currency,
clipped at 3%/yr) plus 0.1 times a volatility-scaled 20-day momentum
score and 0.1 times a mean-reversion score that fades a 20-day
z-score. Gross exposure is capped at 2.4x equity and any single pair
at 0.65x equity, with a drawdown brake that scales exposure to 55%
past a 1.2% drawdown from the equity peak and to 30% past 2.5%. The
bot checks every five minutes, trades only drifts larger than 0.4% of
equity, and sends each order in chunks of at most 15% of equity,
topping positions up over several cycles. It sends no orders while
the forex session is closed.

The design came from an offline backtest over 1,355 rolling
five-trading-day windows (six years of daily closes for the nine
pairs), scored with the manipulation-proof performance measure at
gamma=10 and charged 3bp per unit of turnover plus approximate
overnight financing:

| strategy | median MPPM | mean MPPM | P(MPPM>0) | median 5d return |
|---|---|---|---|---|
| cash | 0.000 | 0.000 | — | 0.00% |
| long EUR/GBP/AUD, 45% gross | −0.032 | −0.025 | 0.449 | −0.05% |
| trend only (EMA 12/48), 1.8x gross | −0.054 | −0.050 | 0.449 | −0.08% |
| momentum / mean-reversion / carry, 1.8x gross | +0.039 | +0.002 | 0.542 | +0.11% |
| this sleeve (carry-led blend), 2.4x gross | +0.118 | +0.043 | 0.572 | +0.29% |

Over a five-day horizon the carry leg did the work: pure trend and
pure mean-reversion legs both lost money after costs, while the
carry-led blend kept a positive median and mean score in both halves
of the sample and stayed positive with financing accrual removed.
Forex volatility is low enough that 2.4x gross still targets only
about 0.6% daily equity volatility, which is what gamma=10 rewards:
steady accrual rather than large swings.

## Run

```sh
python3 bot.py --selftest          # deterministic offline checks
CT_API_KEY=... RACE_COMMIT8=0123abcd python3 bot.py
```

Market data comes from Yahoo Finance's public chart API; orders go to
the predicted.gg HTTP API as market orders (`asset_class: fx`,
`time_in_force: gtc`) on `<BASE>-<QUOTE>.MASSIVE_FX` symbols only. The
API key is read from the environment only and is never committed.
Python 3 standard library only.

`main.py` is the sandbox entrypoint: it validates `PREDICTED.json`
(the signed bind receipt for the trading agent) and copies it to the
output directory.
