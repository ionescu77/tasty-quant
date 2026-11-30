# tasty-quant
Tools and helpers for tracking Tastytrade equity option positions and debit/credit spreads using the `tastytrade` Python SDK (`>= 13.2`) and `tastytrade-cli` (`tt`).

Thanks to:
| * | URL |
| --- | --- |
| SDK & CLI | https://github.com/tastyware/tastytrade-cli |
| Initial spread-watch inspiration | https://gist.github.com/dboonstra/f081e3d439bf3559af6e2ede22b3481f |

<img width="852" alt="spread-watch-commander" src="https://github.com/user-attachments/assets/998abf8c-3b24-449e-b41d-870e26132eee" />

---

## Authentication (OAuth2)

Tastytrade replaced legacy username/password logins with **OAuth2** (`client_secret` + `refresh_token`).

1. Log in at `my.tastytrade.com` → **Manage** → **My Profile** → **API** → **OAuth Applications** → **+ New OAuth client**.
   - **Redirect URI**: `http://localhost` (placeholder required by the form).
   - **Scopes**: `read`, `openid` (and `trade` if you want to place/manage orders via `tt`).
   - Save the **Client Secret** (shown once), then click **Create Grant** to mint and save your **Refresh Token**.

2. Provide credentials in one of three ways (checked in this order by [utils.py](utils.py)):
   - **Environment variables**:
     ```bash
     export TT_SECRET="your-client-secret"
     export TT_REFRESH="your-refresh-token"
     # Optional: select a specific subaccount (useful if you have multiple accounts)
     export TT_ACCOUNT="5WX01234"
     ```
   - **Config file** (`~/.config/ttcli/ttcli.cfg`, shared with `tt` CLI):
     ```ini
     [general]
     client_secret = your-client-secret
     refresh_token = your-refresh-token
     # default-account = 5WX01234
     ```
   - **Interactive prompt**: if neither is set, running any script in a terminal prompts for both values and offers to save them to `~/.config/ttcli/ttcli.cfg` (`chmod 600`).

**Subaccount selection order** (in [utils.py](utils.py)): `--account` CLI flag → `TT_ACCOUNT` env var → `default-account` in `~/.config/ttcli/ttcli.cfg` → interactive prompt (when multiple open accounts exist).

---

## Tools Overview

### 1. `positions_with_streamer_symbols.py`

Queries your open Tastytrade positions, resolves each option's DXLink streamer symbol, and optionally exports `data/positions-watchlist.csv`.

```bash
# List all open Tastytrade subaccounts
python positions_with_streamer_symbols.py --list-accounts

# Display positions grouped by underlying ticker
python positions_with_streamer_symbols.py

# Export to data/positions-watchlist.csv grouped by underlying ticker
python positions_with_streamer_symbols.py --export-csv

# Export grouped by individual spread (underlying + expiration + C/P + strikes)
python positions_with_streamer_symbols.py --group-by spread --export-csv

# Override the selected subaccount
python positions_with_streamer_symbols.py --account 5WX01234 --group-by spread --export-csv
```

> **Tip:** Use `--group-by spread` if you hold multiple spreads on the same underlying (different expirations or strikes) so they are tracked separately instead of being combined.

---

### 2. `spread-watch-commander.py`

A flicker-free terminal dashboard (built with `rich.live.Live`) that streams real-time DXLink quotes and displays strategy mark-to-market value and P&L.

- **From `data/positions-watchlist.csv` (default):**
  ```bash
  # Strategy summary table only (default)
  python spread-watch-commander.py

  # Leg details table only
  python spread-watch-commander.py --details

  # Both strategy summary and leg details
  python spread-watch-commander.py --strategies --details

  # Custom watchlist CSV (or keep raw CSV group_name with --no-auto-pair)
  python spread-watch-commander.py --file data/sample-watchlist.csv.txt --strategies --details
  python spread-watch-commander.py --no-auto-pair --strategies
  ```

- **Directly from your live Tastytrade account (auto-grouped by spread, no CSV needed):**
  ```bash
  python spread-watch-commander.py --live --strategies --details
  python spread-watch-commander.py --live --account 5WX01234 --strategies --details
  ```

Press `Ctrl+C` to exit cleanly.

---

### 3. `tasty-quote-streamer.py`

Background quote logger configured via [tasty-quote-streamer.yaml](tasty-quote-streamer.yaml) that subscribes to symbols in `data/positions-watchlist.csv` and appends snapshots every 60 seconds to:
- `data/strategy-mtm-YYYYMMDD.csv`
- `data/positions-quotes-YYYYMMDD.csv`

```bash
# Start using data/positions-watchlist.csv (or use start_script.sh / generate_crontab.py)
python tasty-quote-streamer.py

# Or stream directly from your live Tastytrade account (paired by spread)
python tasty-quote-streamer.py --live --account 5WX01234

# Graceful stop using PID file (tmp/tasty-quote-streamer.pid)
python shutdown_script.py
```

---

### 4. `tasty-dashboard.py`

Streamlit + Plotly dashboard for exploring recorded quote CSVs in `data/`. Automatically pairs historical and live option legs into separate debit/credit spreads, displays KPI metrics, **Spread Price / Total P&L ($) / Return on Risk (%)** charts, individual leg mid prices (with optional Bid–Ask bands), and an overview table of all recorded spreads.

```bash
streamlit run tasty-dashboard.py
```

---

### 5. Tests & Other CLI Helpers

- `python -m unittest discover -s tests -v`: Run unit tests for spread pairing and P&L calculations (`strategies.py`).
- `tt`: Official `tastytrade-cli` command installed in the virtualenv (e.g., `tt pf balance`, `tt option chain SPY`, `tt --help`).
- `display_strategies.py` / `display_positions.py`: Focused Rich terminal views reading `data/positions-watchlist.csv`.
- `spread-watch.py`: Minimal 60-second console quote printer reading `data/positions-watchlist.csv`.

A sample watchlist format is available in [data/sample-watchlist.csv.txt](data/sample-watchlist.csv.txt).

---

## Installation

```bash
git clone git@github.com:ionescu77/tasty-quant.git
cd tasty-quant
python3 -m venv .
source bin/activate
pip install -r requirements.txt

# Optional: for Streamlit dashboard
pip install -r tasty-dashboard.req
```

---

## To-Do
- [x] Improve debit spread grouping for multi-spread same-expiration positions and show DTE / max profit % (`strategies.py`)
- [x] Upgrade `tasty-dashboard.py` charts for cleaner spread-level visualization and `pandas` 3 / Streamlit compatibility
- [x] Support daily file rollover and spread-paired CSV recording in `tasty-quote-streamer.py`
- [ ] Upgrade `spread-watch-commander.py` to a scrollable `textual` TUI (with strategy selection + leg drill-down)
- [ ] Auto-refresh active portfolio positions periodically during multi-day `tasty-quote-streamer.py --live` runs
