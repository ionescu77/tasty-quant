from __future__ import annotations

import os
from datetime import datetime, time, timedelta
from typing import Dict

import pandas as pd
import plotly.graph_objs as go
import streamlit as st

from strategies import (
    OptionLeg,
    StrategyGroup,
    compute_strategy_metrics,
    pair_strategies,
    parse_streamer_symbol,
)

st.set_page_config(
    page_title="Tastytrade Spread Dashboard",
    layout="wide",
)

DATA_DIR = "data"
WATCHLIST_PATH = os.path.join(DATA_DIR, "positions-watchlist.csv")


@st.cache_data
def load_watchlist(filepath: str) -> pd.DataFrame:
    if not os.path.exists(filepath):
        return pd.DataFrame(columns=["group_name", "streamer_symbol", "quantity", "open_price"])
    try:
        return pd.read_csv(filepath)
    except Exception as e:
        st.error(f"Error loading watchlist: {e}")
        return pd.DataFrame(columns=["group_name", "streamer_symbol", "quantity", "open_price"])


@st.cache_data
def build_strategy_catalog(
    data_dir: str, watchlist_df: pd.DataFrame
) -> tuple[list[StrategyGroup], dict[str, tuple[datetime.date, datetime.date]], set[str]]:
    """
    Scan recorded positions-quotes-*.csv files and pair recorded option legs
    into distinct StrategyGroups (e.g. Call/Put Debit Spreads), even for older
    CSVs where group_name was only the underlying ticker.
    """
    if not os.path.isdir(data_dir):
        return [], {}, set()

    watchlist_lookup: dict[str, tuple[float, float]] = {}
    active_symbols: set[str] = set()
    if not watchlist_df.empty and "streamer_symbol" in watchlist_df.columns:
        for _, row in watchlist_df.iterrows():
            sym = str(row["streamer_symbol"])
            active_symbols.add(sym)
            watchlist_lookup[sym] = (float(row["quantity"]), float(row["open_price"]))

    symbol_info: dict[str, dict] = {}
    quote_files = sorted(
        f
        for f in os.listdir(data_dir)
        if f.startswith("positions-quotes-") and f.endswith(".csv")
    )

    for filename in quote_files:
        date_str = filename.replace("positions-quotes-", "").replace(".csv", "")
        try:
            file_date = datetime.strptime(date_str, "%Y%m%d").date()
        except ValueError:
            continue

        file_path = os.path.join(data_dir, filename)
        try:
            df = pd.read_csv(file_path, usecols=["streamer_symbol", "quantity", "open_price"])
        except Exception:
            continue

        dedup = df.drop_duplicates(subset=["streamer_symbol"], keep="last")
        for _, row in dedup.iterrows():
            sym = str(row["streamer_symbol"])
            qty = pd.to_numeric(row["quantity"], errors="coerce")
            open_p = pd.to_numeric(row["open_price"], errors="coerce")
            if pd.isna(qty):
                continue
            open_val = float(open_p) if pd.notna(open_p) else 0.0

            entry = symbol_info.get(sym)
            if entry is None:
                symbol_info[sym] = {
                    "qty": float(qty),
                    "open_price": open_val,
                    "min_date": file_date,
                    "max_date": file_date,
                }
            else:
                entry["qty"] = float(qty)
                if open_val > 0 or entry["open_price"] == 0:
                    entry["open_price"] = open_val
                entry["min_date"] = min(entry["min_date"], file_date)
                entry["max_date"] = max(entry["max_date"], file_date)

    legs: list[OptionLeg] = []
    symbol_dates: dict[str, tuple[datetime.date, datetime.date]] = {}
    for sym, info in symbol_info.items():
        parsed = parse_streamer_symbol(sym)
        if parsed is None:
            continue
        underlying, exp, opt_type, strike = parsed
        qty = info["qty"]
        open_price = info["open_price"]
        if sym in watchlist_lookup:
            w_qty, w_open = watchlist_lookup[sym]
            if open_price == 0:
                open_price = w_open
            qty = w_qty
        legs.append(
            OptionLeg(
                streamer_symbol=sym,
                underlying=underlying,
                expiration=exp,
                option_type=opt_type,
                strike=strike,
                quantity=qty,
                open_price=open_price,
            )
        )
        symbol_dates[sym] = (info["min_date"], info["max_date"])

    groups = pair_strategies(legs)
    group_dates: dict[str, tuple[datetime.date, datetime.date]] = {}
    active_group_ids: set[str] = set()
    for grp in groups:
        dates = [symbol_dates[l.streamer_symbol] for l in grp.legs if l.streamer_symbol in symbol_dates]
        if dates:
            group_dates[grp.group_id] = (min(d[0] for d in dates), max(d[1] for d in dates))
        if all(l.streamer_symbol in active_symbols for l in grp.legs):
            active_group_ids.add(grp.group_id)

    return groups, group_dates, active_group_ids


@st.cache_data
def load_quotes_for_symbols(
    data_dir: str,
    symbols: tuple[str, ...],
    start_date: datetime.date,
    end_date: datetime.date,
) -> pd.DataFrame:
    """Load positions-quotes CSV rows matching the given streamer symbols in date range."""
    if not symbols or not os.path.isdir(data_dir):
        return pd.DataFrame()

    symbol_set = set(symbols)
    frames = []
    for filename in sorted(os.listdir(data_dir)):
        if not (filename.startswith("positions-quotes-") and filename.endswith(".csv")):
            continue
        date_str = filename.replace("positions-quotes-", "").replace(".csv", "")
        try:
            file_date = datetime.strptime(date_str, "%Y%m%d").date()
        except ValueError:
            continue
        if not (start_date <= file_date <= end_date):
            continue

        file_path = os.path.join(data_dir, filename)
        try:
            df = pd.read_csv(file_path)
            df = df[df["streamer_symbol"].isin(symbol_set)]
            if not df.empty:
                frames.append(df)
        except Exception:
            continue

    if not frames:
        return pd.DataFrame()

    combined = pd.concat(frames, ignore_index=True)
    combined["timestamp"] = pd.to_datetime(combined["timestamp"], format="ISO8601", utc=True, errors="coerce")
    combined = combined.dropna(subset=["timestamp"])
    for col in ("quantity", "open_price", "market_price", "bid_price", "ask_price", "bid_size", "ask_size"):
        if col in combined.columns:
            combined[col] = pd.to_numeric(combined[col], errors="coerce")

    if "bid_price" in combined.columns and "ask_price" in combined.columns:
        valid_ba = combined["bid_price"].notna() & combined["ask_price"].notna()
        computed_mid = (combined["bid_price"] + combined["ask_price"]) / 2
        if "market_price" not in combined.columns:
            combined["market_price"] = computed_mid
        else:
            combined.loc[valid_ba & combined["market_price"].isna(), "market_price"] = computed_mid[
                valid_ba & combined["market_price"].isna()
            ]
    return combined.sort_values("timestamp")


def compute_spread_timeseries(
    quotes_df: pd.DataFrame,
    group: StrategyGroup,
    resample_rule: str,
    market_hours_only: bool,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Resample leg quotes into a clean per-leg table and a spread-level
    Net Mark / Dollar P&L / P&L % time series.
    """
    if quotes_df.empty:
        return pd.DataFrame(), pd.DataFrame()

    work = quotes_df.copy()
    work["ts_et"] = work["timestamp"].dt.tz_convert("America/New_York")
    if market_hours_only:
        t = work["ts_et"].dt.time
        work = work[(t >= time(9, 30)) & (t <= time(16, 0))]
    if work.empty:
        return pd.DataFrame(), pd.DataFrame()

    work["ts_plot"] = work["ts_et"].dt.tz_localize(None)

    leg_frames = []
    for leg in group.legs:
        sub = work[work["streamer_symbol"] == leg.streamer_symbol]
        if sub.empty:
            continue
        agg = (
            sub.set_index("ts_plot")[["market_price", "bid_price", "ask_price"]]
            .resample(resample_rule)
            .mean()
            .dropna(subset=["market_price"])
            .reset_index()
        )
        agg["streamer_symbol"] = leg.streamer_symbol
        agg["leg_label"] = (
            f"{'Long' if leg.quantity > 0 else 'Short'} {leg.strike:g}{leg.option_type} ({leg.quantity:g})"
        )
        agg["leg_qty"] = leg.quantity
        agg["bid_ask_width"] = agg["ask_price"] - agg["bid_price"]
        leg_frames.append(agg)

    if not leg_frames:
        return pd.DataFrame(), pd.DataFrame()

    legs_ts = pd.concat(leg_frames, ignore_index=True)

    # Pivot mid prices across legs by timestamp so spread mark is computed only when all legs exist
    pivoted = legs_ts.pivot_table(
        index="ts_plot", columns="streamer_symbol", values="market_price", aggfunc="mean"
    )
    expected_syms = [leg.streamer_symbol for leg in group.legs]
    if not all(sym in pivoted.columns for sym in expected_syms):
        return pd.DataFrame(), legs_ts

    pivoted = pivoted[expected_syms].dropna()
    if pivoted.empty:
        return pd.DataFrame(), legs_ts

    metrics = compute_strategy_metrics(group)
    contracts = group.contracts if group.contracts > 0 else 1.0
    mult = group.legs[0].multiplier if group.legs else 100.0

    spread_mark = sum(pivoted[leg.streamer_symbol] * leg.quantity for leg in group.legs) / contracts
    spread_ts = pd.DataFrame({"timestamp": pivoted.index, "spread_mark": spread_mark.values})
    spread_ts["spread_open"] = metrics.unit_open
    spread_ts["pl_dollars"] = (spread_ts["spread_mark"] - metrics.unit_open) * contracts * mult

    if metrics.group.strategy_type in ("Call Credit", "Put Credit") and group.width is not None and not metrics.cost_anomaly:
        risk_dollars = (group.width - (-metrics.unit_open)) * contracts * mult
    else:
        risk_dollars = abs(metrics.total_open_dollars)

    if risk_dollars > 1e-6 and not metrics.cost_anomaly:
        spread_ts["pl_pct"] = (spread_ts["pl_dollars"] / risk_dollars) * 100
    else:
        spread_ts["pl_pct"] = pd.NA

    return spread_ts, legs_ts


def main() -> None:
    st.title("Tastytrade Spread Dashboard")

    watchlist_df = load_watchlist(WATCHLIST_PATH)
    groups, group_dates, active_group_ids = build_strategy_catalog(DATA_DIR, watchlist_df)

    if not groups:
        st.error(f"No option quote CSV files found in `{DATA_DIR}/`.")
        return

    group_by_id: Dict[str, StrategyGroup] = {g.group_id: g for g in groups}

    # Sidebar filters
    st.sidebar.header("Strategy Selection")
    show_active_only = st.sidebar.checkbox(
        "Show Active Watchlist Only",
        value=bool(active_group_ids),
    )

    candidate_groups = [
        g for g in groups if (not show_active_only or g.group_id in active_group_ids)
    ]
    if not candidate_groups:
        st.sidebar.warning("No recorded quotes match your current watchlist yet; showing all historical spreads.")
        candidate_groups = groups

    underlyings = sorted({g.underlying for g in candidate_groups})
    selected_underlying = st.sidebar.selectbox("Underlying", ["All"] + underlyings)
    if selected_underlying != "All":
        filtered_groups = [g for g in candidate_groups if g.underlying == selected_underlying]
    else:
        filtered_groups = candidate_groups

    def _format_option(gid: str) -> str:
        g = group_by_id[gid]
        star = "* " if gid in active_group_ids else ""
        return f"{star}{gid} ({g.strategy_type})"

    selected_gid = st.sidebar.selectbox(
        "Spread / Strategy",
        [g.group_id for g in filtered_groups],
        format_func=_format_option,
    )
    selected_group = group_by_id[selected_gid]

    # Date range & interval
    st.sidebar.header("Timeframe & Resampling")
    min_avail, max_avail = group_dates.get(
        selected_gid, (datetime.now().date() - timedelta(days=30), datetime.now().date())
    )
    range_mode = st.sidebar.radio("Date Range", ["All Available", "Custom"], horizontal=True)
    if range_mode == "All Available" or min_avail == max_avail:
        start_date, end_date = min_avail, max_avail
    else:
        start_date = st.sidebar.date_input("Start Date", value=min_avail, min_value=min_avail, max_value=max_avail)
        end_date = st.sidebar.date_input("End Date", value=max_avail, min_value=min_avail, max_value=max_avail)

    resample_mapping = {
        "1 Minute": "1min",
        "5 Minutes": "5min",
        "15 Minutes": "15min",
        "30 Minutes": "30min",
        "1 Hour": "1h",
        "Daily": "1D",
    }
    interval_label = st.sidebar.selectbox("Interval", list(resample_mapping.keys()), index=2)
    resample_rule = resample_mapping[interval_label]
    market_hours_only = st.sidebar.checkbox("US Market Hours Only (09:30–16:00 ET)", value=True)
    metric_mode = st.sidebar.radio(
        "Primary Chart Metric",
        ["Spread Price ($/sh)", "Total P&L ($)", "Return on Risk (%)"],
    )
    show_bid_ask_band = st.sidebar.checkbox("Show Leg Bid/Ask Band", value=False)

    tab_spread, tab_overview = st.tabs(["Spread Analysis", "Recorded Strategies Overview"])

    with tab_spread:
        if start_date > end_date:
            st.error("Start Date must be on or before End Date.")
            return

        symbols_tuple = tuple(leg.streamer_symbol for leg in selected_group.legs)
        quotes_df = load_quotes_for_symbols(DATA_DIR, symbols_tuple, start_date, end_date)
        spread_ts, legs_ts = compute_spread_timeseries(
            quotes_df, selected_group, resample_rule, market_hours_only
        )

        if spread_ts.empty:
            st.warning(
                "No synchronized quotes found for all legs of this spread in the selected range. "
                "Try widening the date range or unchecking 'US Market Hours Only'."
            )
            return

        base_metrics = compute_strategy_metrics(selected_group)
        latest = spread_ts.iloc[-1]
        latest_mark = float(latest["spread_mark"])
        latest_pl = float(latest["pl_dollars"])
        latest_pct = latest["pl_pct"]
        hi_mark = float(spread_ts["spread_mark"].max())
        lo_mark = float(spread_ts["spread_mark"].min())

        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric(
            "Strategy",
            selected_group.strategy_type,
            f"Width: ${selected_group.width:g}" if selected_group.width else "Single / Diag",
        )
        c2.metric(
            "Cost Basis (Open)",
            f"${base_metrics.unit_open:.2f}",
            f"Total: ${base_metrics.total_open_dollars:,.2f}",
        )
        c3.metric(
            "Latest Spread Mark",
            f"${latest_mark:.2f}",
            f"Qty: {selected_group.contracts:g}",
        )
        c4.metric(
            "Latest P&L",
            f"${latest_pl:+,.2f}",
            f"{float(latest_pct):+.1f}%" if pd.notna(latest_pct) else "Rolled/Anom.",
        )
        c5.metric(
            "Range (Low / High)",
            f"${lo_mark:.2f} – ${hi_mark:.2f}",
            f"{start_date} → {end_date}",
        )

        # Chart 1: Primary Spread Value / P&L Chart
        fig_spread = go.Figure()
        if metric_mode == "Spread Price ($/sh)":
            y_vals = spread_ts["spread_mark"]
            y_title = "Spread Price ($/share)"
            ref_val = base_metrics.unit_open
            ref_label = f"Cost Basis (${ref_val:.2f})"
            line_color = "#1f77b4"
        elif metric_mode == "Total P&L ($)":
            y_vals = spread_ts["pl_dollars"]
            y_title = "Total P&L ($)"
            ref_val = 0.0
            ref_label = "Breakeven ($0)"
            line_color = "#2ca02c" if latest_pl >= 0 else "#d62728"
        else:
            y_vals = spread_ts["pl_pct"]
            y_title = "Return on Risk (%)"
            ref_val = 0.0
            ref_label = "Breakeven (0%)"
            line_color = "#2ca02c" if latest_pl >= 0 else "#d62728"

        fig_spread.add_trace(
            go.Scatter(
                x=spread_ts["timestamp"],
                y=y_vals,
                mode="lines",
                name=selected_group.group_id,
                line=dict(color=line_color, width=2.5),
            )
        )
        fig_spread.add_hline(
            y=ref_val,
            line_dash="dash",
            line_color="orange",
            annotation_text=ref_label,
            annotation_position="top left",
        )
        if (
            metric_mode == "Spread Price ($/sh)"
            and selected_group.width is not None
            and selected_group.strategy_type in ("Call Debit", "Put Debit")
        ):
            fig_spread.add_hline(
                y=selected_group.width,
                line_dash="dot",
                line_color="green",
                annotation_text=f"Max Value (${selected_group.width:g})",
                annotation_position="bottom left",
            )

        fig_spread.update_layout(
            title=f"{selected_group.group_id} — {metric_mode}",
            height=420,
            hovermode="x unified",
            xaxis_title="Time (ET)",
            yaxis_title=y_title,
            margin=dict(l=20, r=20, t=50, b=20),
        )
        fig_spread.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"])])
        st.plotly_chart(fig_spread, width="stretch")

        # Chart 2: Individual Option Legs
        fig_legs = go.Figure()
        palette = ["#1f77b4", "#ff7f0e", "#2ca02c", "#9467bd"]
        for idx, leg in enumerate(selected_group.legs):
            sub = legs_ts[legs_ts["streamer_symbol"] == leg.streamer_symbol]
            if sub.empty:
                continue
            color = palette[idx % len(palette)]
            label = sub["leg_label"].iloc[0]
            fig_legs.add_trace(
                go.Scatter(
                    x=sub["ts_plot"],
                    y=sub["market_price"],
                    mode="lines",
                    name=f"{label} Mid",
                    line=dict(color=color, width=2),
                )
            )
            if show_bid_ask_band:
                fig_legs.add_trace(
                    go.Scatter(
                        x=sub["ts_plot"],
                        y=sub["ask_price"],
                        mode="lines",
                        line=dict(width=0),
                        showlegend=False,
                        hoverinfo="skip",
                    )
                )
                fig_legs.add_trace(
                    go.Scatter(
                        x=sub["ts_plot"],
                        y=sub["bid_price"],
                        mode="lines",
                        fill="tonexty",
                        line=dict(width=0),
                        name=f"{label} Bid-Ask",
                        opacity=0.2,
                    )
                )

        fig_legs.update_layout(
            title=f"{selected_group.group_id} — Individual Leg Mid Prices",
            height=340,
            hovermode="x unified",
            xaxis_title="Time (ET)",
            yaxis_title="Option Price ($/share)",
            margin=dict(l=20, r=20, t=50, b=20),
        )
        fig_legs.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"])])
        st.plotly_chart(fig_legs, width="stretch")

        with st.expander("Liquidity (Bid-Ask Width) & Data Tables"):
            fig_liq = go.Figure()
            for idx, leg in enumerate(selected_group.legs):
                sub = legs_ts[legs_ts["streamer_symbol"] == leg.streamer_symbol]
                if sub.empty:
                    continue
                fig_liq.add_trace(
                    go.Scatter(
                        x=sub["ts_plot"],
                        y=sub["bid_ask_width"],
                        mode="lines",
                        name=sub["leg_label"].iloc[0],
                    )
                )
            fig_liq.update_layout(
                title="Bid-Ask Spread Width ($)",
                height=260,
                hovermode="x unified",
                margin=dict(l=20, r=20, t=40, b=20),
            )
            st.plotly_chart(fig_liq, width="stretch")
            st.subheader("Resampled Spread Series")
            st.dataframe(spread_ts, width="stretch")
            st.subheader("Raw Recorded Quotes")
            st.dataframe(quotes_df, width="stretch")

    with tab_overview:
        overview_rows = []
        for g in candidate_groups:
            m = compute_strategy_metrics(g)
            d0, d1 = group_dates.get(g.group_id, (None, None))
            overview_rows.append(
                {
                    "Active": "Yes" if g.group_id in active_group_ids else "No",
                    "Strategy": g.group_id,
                    "Type": g.strategy_type,
                    "Qty": g.contracts,
                    "Width": g.width,
                    "Open ($/sh)": round(m.unit_open, 2),
                    "Total Cost ($)": round(m.total_open_dollars, 2),
                    "First Seen": d0,
                    "Last Seen": d1,
                }
            )
        st.dataframe(pd.DataFrame(overview_rows), width="stretch", hide_index=True)


if __name__ == "__main__":
    main()
