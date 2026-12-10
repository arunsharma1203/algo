# Iron Condor Sniffer — Isolated Dual-Sleeve Paper Experiment

This is a NIFTY paper-only strategy module, strictly isolated from Option Sniffer V1,
Advance V1, Advance V2, and equity Consensus. The frozen research defaults in
`protocol.json` (`N=3` / `N=10` across 17 observed sessions) are **unvalidated forward paper
parameters**, not certified probabilities or proof of profitability.

## Dual-Sleeve Entry & Expiry Policy

1. **Sleeve A — `INTRADAY_0DTE_EXPIRY` (0-DTE Expiry Intraday)**
   - Enters only on observed expiry days (`cal_dte == 0`, typically Tuesday or holiday-shifted Monday),
     in IST `10:00–13:15`.
   - Targets intraday squareoff at `15:15 IST`, net-of-fees `40%` target (`>= ₹300`), or
     `min(₹2,500, 0.75 * credit + est_friction)` net stop.
2. **Sleeve B — `MULTIDAY_THETA_HOLD` (Multi-Day Theta Hold)**
   - Enters Monday–Friday (`10:15–14:30 IST`) on nearest observed expiry `1–7 DTE`, max 1 per expiry.
   - Uses full-session 1-day RV sigma (`daily_1d_sigma_pts`) with `>= 100pt` short distance and
     `>= 200pt` short-tent floor so sigma never collapses late in the session.
   - Holds across sessions until net-of-fees `35%` target (`>= ₹400`), `-₹2,500` net stop, or
     `14:45 IST` on `expiry`. Overnight/weekend gaps can exceed `-₹2,500` up to `₹5,500` structural wing loss.
3. **Portfolio Limits & Causality**
   - `1` lot per package, max `1` open package per sleeve (`max_open_packages_total = 2`), max `1`
     entry per day per sleeve, `₹3,500` daily realized loss halt.
   - Pre-cycle capital/reserve snapshots strictly prevent same-cycle slot/capital reuse from exits.

## Selection, Data & Bounded Open-Leg Pinning

- `CondorDataGateway` copies only `NIFTY` references (plus `INDIAVIX` and `NIFTY` futures) inside
  `OptionStreamManager._lock` (`depth_levels` list copied safely, zero full-universe `deepcopy` contention).
- For **active, non-expired open packages only**, `sync_open_leg_pins` acquires bounded owner pins
  (`owner="IRON_CONDOR"`, `max_owner_pins=8`, `v1_headroom=100`, `ws_soft_cap=1400`) on `OptionStreamManager`
  so open Multi-Day legs continue receiving L5 updates if spot drifts outside V1's `ATM ± 5` window.
  Closed and expired pins are released immediately without touching V1 or V2 pins.
- Completed current-session index bars and historical versions are read from `market_data.db` via
  URI `mode=ro` + `PRAGMA query_only=ON`, enforcing `available_at <= now` and `ts + 1m <= now`.
- Frozen HAR volatility weights are read with SHA-256 verification and remain strictly **advisory only**.

## Accounting, Exit Spread Decoupling & Post-Expiry Settlement

- All 4 signed legs, ₹0.05 tick rounding, effective-dated 8-order fees, buy-first wing exposure
  (`<= ₹12k` intraday / `<= ₹18k` multi-day), and post-expiry settlement use
  `app.analytics.common.options_accounting`.
- `depth_fill(..., for_exit=True)` decouples closing marks from entry spread tightness so decaying
  wings (`₹0.35–₹1.70`) and volatile gaps never fail to close on `SPREAD_TOO_WIDE`.
- If an open package passes `15:30 IST` on `expiry` without live closing quotes, `service.py` checks
  for the verified `15:25–15:29` NIFTY close in `market_data.db`; if present it closes as
  `CASH_SETTLED_EXPIRY_CLOSE_PROXY`, otherwise marks `EXPIRED_SETTLEMENT_REQUIRED` and releases dead pins.
- Immediate honest liquidation marking runs at entry (`last_mark_at = stamp`); outside NSE hours,
  open Multi-Day packages display `MARKET_CLOSED_LAST_MARK` rather than a false live-outage alert.

## Storage & Verification

- Writable ledger: `backend/data/iron_condor_paper.db` (`ic_test_*` in temp dir for tests). Supports
  atomic `BEGIN IMMEDIATE` schema migration from V1 to V2 (`ic_packages` keyed per `(entry_day, sleeve_id)`).
- Verification commands:
  - `backend/venv/bin/python -B -m unittest -v backend/tests/test_iron_condor_isolation_and_execution.py backend/tests/test_iron_condor_api.py`
  - `backend/venv/bin/python -B -m unittest discover -v -s backend/tests -p "test_option_sniffer_v2*.py"`
  - `/usr/bin/python3 -B -m unittest discover -v -s backend/tests/golden -p "test_*.py"`
  - `cd frontend && npm run build -- --outDir /private/tmp/ic_audit_dist`
