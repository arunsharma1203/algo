# Iron Condor Sniffer — Isolated Dual-Sleeve Paper Experiment (A+ Structural Upgrade)

This is a NIFTY paper-only strategy module, strictly isolated from Option Sniffer V1,
Advance V1, Advance V2, and equity Consensus. The parameters in `protocol.json`
(`NIFTY_IRON_CONDOR_PAPER_V2_APLUS`) remain **unvalidated forward paper defaults** until
40–60 clean forward paper sessions prove positive net expectancy at 2x Upstox friction.

## Structural Upgrades & Dual-Sleeve Policy

1. **Causal Volatility Risk Premium (VRP) Entry Gate**
   - Computes deterministic causal realized volatility (`causal_ref_rv_ann_pct`: 50/50 blend of
     completed prior 20-day 375-bar RV and current-session morning RV, falling back cleanly to
     morning RV if < 20 prior sessions).
   - Requires observed ATM IV on the target expiry to pass `IV / RV >= 1.05` AND `IV - RV >= +1.0`
     vol points. The frozen HAR volatility forecast remains strictly **advisory only**.
2. **India VIX Regime & Intraday Spike Gate**
   - Blocks entries when live India VIX exceeds `22.0` or spikes more than `+8.0%` from open.
     When VIX is unquoted (archive replay), marks the gate as an explicit advisory skip.
   - Tracks `pcr_oi`, `chain_net_gex_cr` (`gex_regime_advisory`), and read-only
     `v2_short_vol_open_count` overlap telemetry without creating cross-strategy coupling.
3. **Sleeve A — `INTRADAY_0DTE_EXPIRY` (0-DTE Expiry Intraday)**
   - Enters on observed same-day expiries (`cal_dte == 0`, `10:00–13:15 IST`), targeting `40%`
     net target (`>= ₹300`), close-only breakeven ratchet (`+₹50` lock after `+22%` / `>= ₹200`),
     **short-strike gamma/delta breach cut (`|Δ| >= 0.55`)**, net stop, or `15:15 IST` squareoff.
4. **Sleeve B — `MULTIDAY_THETA_HOLD` (Multi-Day Theta Hold, Mon–Fri)**
   - Enters Monday–Friday (`10:15–14:30 IST`, `1–7 DTE`, max 1 per expiry) using `daily_1d_sigma_pts`.
   - Enforces **weekend gap protection on Fridays** (`>= 150pt` short distance, `>= 300pt` tent width,
     `|Δ| <= 0.28`) and **far-DTE (`>= 5 DTE`) buffers** (`>= 125pt`, `>= 250pt` tent width, `|Δ| <= 0.32`).
   - Exits on `35%` net target (`>= ₹400`), close-only breakeven ratchet (`+₹50` lock after `+22%` / `>= ₹300`),
     `-₹2,500` net stop, or `14:45 IST` on `expiry`. Overnight/weekend gaps can exceed `-₹2,500`
     up to `₹5,500` structural wing loss.

## Isolation, Pinning & Post-Expiry Settlement

- Same strict isolation: own `backend/data/iron_condor_paper.db` (`ic_test_*` in temp dir),
  no live order paths, bounded `"IRON_CONDOR"` open-leg owner pins (`<= 8` keys), NIFTY-only
  thread-safe shallow snapshot copy under `OptionStreamManager._lock`, entry/exit spread decoupling,
  causal pre-cycle capital conservation, and `CASH_SETTLED_EXPIRY_CLOSE_PROXY` post-expiry cleanup.

## Verification

- `backend/venv/bin/python -B -m unittest -v backend/tests/test_iron_condor_isolation_and_execution.py backend/tests/test_iron_condor_api.py`
- `/usr/bin/python3 -B -m unittest discover -v -s backend/tests/golden -p "test_*.py"`
- `cd frontend && npm run build -- --outDir /private/tmp/ic_aplus_dist`
