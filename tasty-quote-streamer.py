import argparse
import asyncio
import logging
import os
import signal
import sys
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List

import pandas as pd
import yaml
from tastytrade import DXLinkStreamer
from tastytrade.dxfeed import Quote
from tastytrade.instruments import InstrumentType, Option

from strategies import StrategyGroup, build_groups_from_df, build_groups_from_positions
from utils import RenewableSession, gather

# --------------------- Configuration Loading ---------------------


def load_config(config_file: str) -> Dict:
    try:
        with open(config_file, "r") as f:
            return yaml.safe_load(f)
    except FileNotFoundError:
        print(f"Configuration file {config_file} not found.")
        sys.exit(1)
    except yaml.YAMLError as e:
        print(f"Error parsing the configuration file: {e}")
        sys.exit(1)


config = load_config("tasty-quote-streamer.yaml")


# --------------------- Logging Setup ---------------------


def setup_logging(logging_config: Dict) -> None:
    log_level = getattr(
        logging, logging_config.get("level", "INFO").upper(), logging.INFO
    )
    log_file = logging_config.get("file", "log/tasty-quote-streamer.log")
    log_dir = os.path.dirname(log_file)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)

    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(log_file),
            logging.StreamHandler(sys.stdout),
        ],
    )
    logging.getLogger("tastytrade").setLevel(logging.INFO)


setup_logging(config.get("logging", {}))

# --------------------- PID File Handling ---------------------

PID_DIR = "tmp"
PID_FILE = os.path.join(PID_DIR, "tasty-quote-streamer.pid")


def ensure_directory(directory: str) -> None:
    try:
        os.makedirs(directory, exist_ok=True)
    except Exception as e:
        logging.exception(f"Failed to create directory {directory}: {e}")
        sys.exit(1)


def write_pid() -> None:
    ensure_directory(PID_DIR)
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))
    logging.info(f"PID file written at {PID_FILE}")


def remove_pid() -> None:
    if os.path.exists(PID_FILE):
        try:
            os.remove(PID_FILE)
            logging.info(f"PID file {PID_FILE} removed.")
        except Exception as e:
            logging.exception(f"Failed to remove PID file {PID_FILE}: {e}")


# --------------------- Global State ---------------------

quotes_data: Dict[str, Quote] = {}
shutdown_flag = asyncio.Event()


# --------------------- Helper Functions ---------------------


def get_today_date() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def get_current_iso_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_csv_path(directory: str, template: str) -> str:
    filename = template.format(date=get_today_date())
    return os.path.join(directory, filename)


def initialize_output_files(output_dir: str, strategy_csv: str, positions_csv: str) -> None:
    ensure_directory(output_dir)

    if not os.path.exists(strategy_csv):
        pd.DataFrame(columns=["timestamp", "group_name", "net_value"]).to_csv(
            strategy_csv, index=False
        )
        logging.info(f"Created Strategy CSV: {strategy_csv}")

    if not os.path.exists(positions_csv):
        pd.DataFrame(
            columns=[
                "timestamp",
                "group_name",
                "streamer_symbol",
                "quantity",
                "open_price",
                "market_price",
                "bid_price",
                "ask_price",
                "bid_size",
                "ask_size",
            ]
        ).to_csv(positions_csv, index=False)
        logging.info(f"Created Positions Quotes CSV: {positions_csv}")


def groups_to_dataframe(groups: list[StrategyGroup]) -> pd.DataFrame:
    rows = []
    for grp in groups:
        for leg in grp.legs:
            rows.append(
                {
                    "group_name": grp.group_id,
                    "streamer_symbol": leg.streamer_symbol,
                    "quantity": leg.quantity,
                    "open_price": leg.open_price,
                    "market_price": 0.0,
                }
            )
    return pd.DataFrame(rows)


def load_portfolio_df(portfolio_file: str, auto_pair: bool = True) -> tuple[List[str], pd.DataFrame]:
    try:
        raw_df = pd.read_csv(portfolio_file)
    except FileNotFoundError:
        logging.error(f"Portfolio file {portfolio_file} not found.")
        sys.exit(1)
    except pd.errors.EmptyDataError:
        logging.error(f"Portfolio file {portfolio_file} is empty.")
        sys.exit(1)
    except Exception as e:
        logging.exception(f"Error loading portfolio CSV: {e}")
        sys.exit(1)

    if auto_pair:
        groups = build_groups_from_df(raw_df, auto_pair=True)
        df = groups_to_dataframe(groups)
    else:
        df = raw_df.copy()
        df["market_price"] = 0.0

    symbols = df["streamer_symbol"].dropna().unique().tolist() if not df.empty else []
    logging.info(f"Loaded {len(symbols)} symbols across {df['group_name'].nunique() if not df.empty else 0} groups.")
    return symbols, df


async def load_live_df(
    session: RenewableSession, account_number: str | None = None
) -> tuple[List[str], pd.DataFrame]:
    account = session.get_account(account_number)
    positions = await account.get_positions(session, include_marks=True)
    options_symbols = [
        p.symbol for p in positions if p.instrument_type == InstrumentType.EQUITY_OPTION
    ]
    options = (
        await gather(*[Option.get(session, s) for s in options_symbols])
        if options_symbols
        else ()
    )
    options_dict = {o.symbol: o for o in options}
    groups = build_groups_from_positions(positions, options_dict)
    df = groups_to_dataframe(groups)
    symbols = df["streamer_symbol"].dropna().unique().tolist() if not df.empty else []
    logging.info(
        f"Loaded {len(symbols)} live symbols across {len(groups)} strategies from {account.account_number}."
    )
    return symbols, df


async def write_strategy_csv(strategy_csv: str, net_credit_debit: pd.DataFrame, timestamp: str) -> None:
    out = net_credit_debit.copy()
    out["timestamp"] = timestamp
    out = out[["timestamp", "group_name", "net_value"]]
    out.to_csv(strategy_csv, mode="a", header=False, index=False)


async def write_positions_csv(positions_csv: str, df: pd.DataFrame, timestamp: str) -> None:
    rows = []
    for _, row in df.iterrows():
        sym = row["streamer_symbol"]
        q = quotes_data.get(sym)
        bid_p = float(q.bid_price) if q and q.bid_price is not None else 0.0
        ask_p = float(q.ask_price) if q and q.ask_price is not None else 0.0
        bid_s = float(q.bid_size) if q and q.bid_size is not None else 0.0
        ask_s = float(q.ask_size) if q and q.ask_size is not None else 0.0
        rows.append(
            {
                "timestamp": timestamp,
                "group_name": row["group_name"],
                "streamer_symbol": sym,
                "quantity": row["quantity"],
                "open_price": float(row["open_price"]),
                "market_price": float(row["market_price"]),
                "bid_price": bid_p,
                "ask_price": ask_p,
                "bid_size": bid_s,
                "ask_size": ask_s,
            }
        )
    if rows:
        pd.DataFrame(rows).to_csv(positions_csv, mode="a", header=False, index=False)


def calculate_strategy_net_credit_debit(df: pd.DataFrame) -> pd.DataFrame:
    work = df.copy()
    work["net_value"] = work["market_price"] * work["quantity"]
    return work.groupby("group_name", as_index=False)["net_value"].sum()


def update_market_prices(df: pd.DataFrame) -> None:
    prices_series = {
        symbol: (float(quote.bid_price) + float(quote.ask_price)) / 2
        for symbol, quote in quotes_data.items()
        if quote.bid_price is not None and quote.ask_price is not None
    }
    df["market_price"] = df["streamer_symbol"].map(prices_series).fillna(0.0)


async def process_quotes(streamer: DXLinkStreamer) -> None:
    try:
        async for quote in streamer.listen(Quote):
            if quote and quote.event_symbol:
                quotes_data[quote.event_symbol] = quote
    except asyncio.CancelledError:
        logging.info("Quote processing task cancelled.")
    except Exception as e:
        logging.exception(f"Error in process_quotes: {e}")


async def periodic_task(df: pd.DataFrame, output_dir: str, symbols: List[str]) -> None:
    strategy_template = config["output"]["strategy_filename_template"]
    positions_template = config["output"]["positions_filename_template"]
    initialized_date: str | None = None

    while not shutdown_flag.is_set():
        try:
            today_str = get_today_date()
            strategy_csv = get_csv_path(output_dir, strategy_template)
            positions_csv = get_csv_path(output_dir, positions_template)
            if initialized_date != today_str:
                initialize_output_files(output_dir, strategy_csv, positions_csv)
                initialized_date = today_str

            available_symbols = [
                symbol
                for symbol in symbols
                if symbol in quotes_data
                and quotes_data[symbol].bid_price is not None
                and quotes_data[symbol].ask_price is not None
            ]
            missing_symbols = [s for s in symbols if s not in available_symbols]
            if missing_symbols:
                logging.warning(
                    f"Missing complete bid/ask quotes for {len(missing_symbols)} symbol(s): {missing_symbols[:5]}"
                )

            if available_symbols:
                # Only compute strategy MTM for strategies where every leg has a quote
                quoted_df = df.copy()
                update_market_prices(quoted_df)
                quoted_df = quoted_df[quoted_df["streamer_symbol"].isin(available_symbols)]

                expected_counts = df.groupby("group_name")["streamer_symbol"].count()
                quoted_counts = quoted_df.groupby("group_name")["streamer_symbol"].count()
                complete_groups = [
                    g for g, cnt in expected_counts.items() if quoted_counts.get(g, 0) == cnt
                ]

                timestamp = get_current_iso_timestamp()
                if complete_groups:
                    complete_df = quoted_df[quoted_df["group_name"].isin(complete_groups)]
                    net_credit_debit = calculate_strategy_net_credit_debit(complete_df)
                    await write_strategy_csv(strategy_csv, net_credit_debit, timestamp)

                await write_positions_csv(positions_csv, quoted_df, timestamp)
                logging.info(
                    f"Wrote quotes for {len(quoted_df)} leg(s) across {len(complete_groups)} complete strategy group(s)."
                )
            else:
                logging.warning("No symbols have complete bid & ask data for this cycle.")
        except Exception as e:
            logging.exception(f"Error in periodic_task: {e}")

        try:
            await asyncio.wait_for(shutdown_flag.wait(), timeout=60.0)
        except asyncio.TimeoutError:
            continue


def handle_shutdown() -> None:
    logging.info("Received stop signal. Initiating graceful shutdown...")
    shutdown_flag.set()


async def main(
    use_live: bool = False,
    account_number: str | None = None,
    auto_pair: bool = True,
) -> None:
    write_pid()
    try:
        portfolio_file = config["portfolio"]["file"]
        output_dir = config["output"]["directory"]

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, handle_shutdown)

        try:
            session = await RenewableSession()
        except Exception as e:
            logging.exception(f"Failed to create TastyTrade session: {e}")
            sys.exit(1)

        async with session:
            if use_live:
                symbols, df = await load_live_df(session, account_number)
            else:
                symbols, df = load_portfolio_df(portfolio_file, auto_pair=auto_pair)

            if config["streaming"].get("symbols"):
                symbols = config["streaming"]["symbols"]
                logging.info(f"Overriding symbols from config: {symbols}")

            if not symbols or df.empty:
                logging.error("No symbols available to subscribe.")
                sys.exit(1)

            async with DXLinkStreamer(session) as streamer:
                await streamer.subscribe(Quote, symbols)
                logging.info(f"Subscribed to quotes for {len(symbols)} symbols.")

                quote_task = asyncio.create_task(process_quotes(streamer))
                periodic_update_task = asyncio.create_task(
                    periodic_task(df, output_dir, symbols)
                )

                await shutdown_flag.wait()

                tasks = [quote_task, periodic_update_task]
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                logging.info("Shutdown complete.")
    finally:
        remove_pid()
        logging.info("Event loop closed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Background Tastytrade Quote Streamer")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Fetch open option positions directly from Tastytrade instead of reading portfolio CSV",
    )
    parser.add_argument(
        "--account",
        default=None,
        help="Account number for --live mode (overrides TT_ACCOUNT and ttcli.cfg)",
    )
    parser.add_argument(
        "--no-auto-pair",
        action="store_true",
        help="Preserve CSV group_name column instead of auto-pairing spreads",
    )
    args = parser.parse_args()
    try:
        asyncio.run(
            main(
                use_live=args.live,
                account_number=args.account,
                auto_pair=not args.no_auto_pair,
            )
        )
    except Exception as e:
        logging.exception(f"An error occurred: {e}")
    finally:
        logging.info("Program terminated.")
