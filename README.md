# pmbtc-quant

**Research framework for Polymarket's 15-minute Bitcoin Up/Down markets: live data collection, probabilistic forecasting, and strategy backtests designed to catch their own mistakes.**

[![License: MIT](https://img.shields.io/badge/License-MIT-brightgreen.svg)](LICENSE)
[![Node.js](https://img.shields.io/badge/Node.js-22%2B-green.svg)](https://nodejs.org/)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![Whitepaper](https://img.shields.io/badge/Whitepaper-EN%20%7C%20ES-purple.svg)](./research_paper_en.pdf)

> Versión en español: [README.es.md](./README.es.md)

---

## What it is

Polymarket lists binary markets that ask whether BTC/USD will close a 15-minute candle above (`Up`) or below (`Down`) its opening reference price. Each contract pays $1 or $0, so its price reads as an implied probability.

This repository:

1. **Collects** BTC/USD from two independent feeds (Chainlink oracle and Binance spot) plus the Polymarket order book and trades, into SQLite (WAL).
2. **Forecasts** the Up/Down probability with an analytical model (geometric Brownian motion), a microstructure signal (Chainlink–Binance basis reversion) and a calibrated statistical model.
3. **Backtests** directional and market-making strategies under rules fixed before looking at results.
4. **Audits itself**: the research history includes finding and replacing a simulator that could not lose money.

---

## Key findings

| Question | Result |
| :--- | :--- |
| Does the directional (taker) signal have an edge? | **No, not one distinguishable from chance.** Candle-level AUC 0.69 (N = 407), but after a Bonferroni correction over 10 thresholds every threshold's 99.5% CI crosses break-even. |
| Where does predictive power come from? | Mostly from proximity to expiry: AUC rises from 0.53 (750–900 s left) to 0.94 (0–150 s left), where the outcome is nearly determined. An aggregate AUC overstates what is usable at decision time. |
| Is the Chainlink–Binance basis predictable? | Yes: ≈ 47% of a deviation reverts within 5–30 s, stable across horizons (regression on ~35,000 samples). |
| Can a market maker profit? | **Open question.** The first simulator filled orders with `Math.random()` and computed profit as `spread × size`, a formula that cannot go negative. It was replaced by replays against the recorded order book and trade flow (see below), which report upper bounds, not expected PnL. The earlier simulated PnL figures are superseded. |

---

## Architecture

```mermaid
flowchart LR
    CL["Chainlink oracle"] --> C["collect.js"]
    BN["Binance spot"] --> C
    PM["Polymarket book and trades"] --> C
    C --> DB[("SQLite WAL")]
    DB --> S["server.js - read-only API and dashboard"]
    DB --> BT["Backtests and audits"]
    DB --> ML["train_xgboost.py"]
    ML --> M["src/ml_model.json"]
    M --> S
```

| Component | Role |
| :--- | :--- |
| `collect.js`, `src/feed.js`, `src/gamma.js`, `src/trades.js` | Continuous ingestion of both price feeds, the order book and trades; 15-minute candle definition |
| `src/model.js` | GBM probability: `P(Up) = Φ(ln(S/K) / (σ√Δt))`, with σ from a 6-hour rolling window of Chainlink log-returns |
| `src/strategy.js` | Basis-reversion decision rule as a **pure function**, shared by the backtest and the live dashboard so both measure the same logic |
| `src/risk_engine.js` | Quarter-Kelly sizing with a hard 5% cap and risk-regime gates near expiry and in high volatility |
| `server.js`, `public/index.html` | Read-only API and live dashboard (never places orders) |
| `supervise.js`, `monitor_maker.js` | Process supervision and fill / PnL alerts for dry runs |
| `polymarket_bot/` | Python / FastAPI execution bot with dry-run (paper trading) mode, trade journal and EIP-712 order signing |

---

## Methodology

The backtests are built to avoid three common failures of published trading results:

- **Pseudo-replication**: at most one entry per candle, so N counts candles, not ticks.
- **Look-ahead**: σ uses only data before the candle; entries execute at the ask, not the mid; the last 60 s of each candle are excluded.
- **Multiple comparisons**: threshold sweeps are reported with Bonferroni-corrected confidence intervals.

Strategy parameters (`reversion = 0.47`, minimum edge, time window) come from measurement or cost, not from tuning against PnL.

### Market making: from simulation to replay

| Script | What it measures |
| :--- | :--- |
| `maker_backtest_honest.js` | Two-sided maker replayed against the recorded book; risk measured as the Up/Down imbalance, since a matched pair always pays $1 |
| `pair_maker.js` | Whether real trade flow could fill both legs of an Up+Down pair within a time window, with PnL by direct cash flow |
| `maker_inside_spread.js` | Whether quoting inside the spread buys queue priority worth the margin given up |
| `adverse_selection.js` | Price moves after fills, to detect being picked off |

All of them report **upper bounds**: the data shows that flow existed to fill an order, not where a given maker would sit in the queue.

### Model reported vs model deployed

`train_xgboost.py` trains a calibrated XGBoost model (out-of-sample AUC 0.879 on a chronological split) and, separately, a logistic regression. The dashboard runs the **logistic regression** (`src/ml_model.js`), so the XGBoost metrics stored in `ml_model.json` do not describe the deployed model. Recomputing metrics on the deployed model is on the roadmap.

---

## Quickstart

```bash
git clone https://github.com/mario89torres/pmbtc-quant.git
cd pmbtc-quant
npm install

npm run collect          # continuous data collection into pmbtc.db
npm start                # read-only dashboard on http://localhost:8787
npm run backtest         # deterministic backtest of src/strategy.js
node maker_backtest_honest.js --sides both --unwind 60   # maker replay on the recorded book
```

Docker: `docker compose up` runs the collector and the dashboard as separate services on a shared volume.

Python bot (dry run): see [`polymarket_bot/README.md`](./polymarket_bot/README.md) and the pre-registered validation criteria in [`polymarket_bot/pre_registro_validacion.md`](./polymarket_bot/pre_registro_validacion.md).

---

## Limitations and roadmap

- [ ] Recompute AUC / Brier on the deployed logistic model, not the XGBoost reference.
- [ ] Model queue position and latency in the maker replays.
- [ ] Confirm Polymarket / Polygon fee schedule in all PnL calculations.
- [ ] Extend the sample beyond ~4 days of candles before drawing stronger conclusions.
- [ ] Validate the 0.65 / 0.35 ensemble weights by cross-validation.
- [ ] Complete the 4-week pre-registered dry run of the Python maker before any live capital.

---

## Disclaimer

Research code, not financial advice. Backtests and replays approximate real execution; they do not guarantee results.

**Author:** Mario Alberto Torres Cruz · [LinkedIn](https://www.linkedin.com/in/mario-torres-toiram) · [GitHub](https://github.com/mario89torres)
