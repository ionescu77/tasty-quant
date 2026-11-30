import argparse
import asyncio
import csv
import os
from collections import defaultdict
from rich.console import Console
from rich.table import Table
from tastytrade.instruments import InstrumentType, Option

from utils import (
    RenewableSession,
    gather,
)

"""
    - connect to TastyTrade
    - Query portfolio current positions
    - Retrieve data with Streamer Symbols
    - Write positions to csv file
"""


def _format_strike(strike) -> str:
    val = float(strike)
    return f"{val:g}"


def compute_spread_groups(positions, options_dict: dict[str, Option]) -> dict[str, str]:
    """
    Group equity option positions into human-readable strategy names by
    (underlying_symbol, expiration_date, option_type), e.g. 'EOSE 260116 C 4.5/7.5'.
    """
    buckets: dict[tuple, list[tuple[str, Option]]] = defaultdict(list)
    for pos in positions:
        if pos.instrument_type == InstrumentType.EQUITY_OPTION:
            opt = options_dict.get(pos.symbol)
            if opt:
                key = (opt.underlying_symbol, opt.expiration_date, opt.option_type.value)
                buckets[key].append((pos.symbol, opt))

    group_map: dict[str, str] = {}
    for (underlying, exp, opt_type), items in buckets.items():
        strikes = sorted({_format_strike(opt.strike_price): opt.strike_price for _, opt in items}.items(), key=lambda x: x[1])
        strike_label = "/".join(s for s, _ in strikes)
        label = f"{underlying} {exp.strftime('%y%m%d')}{opt_type} {strike_label}"
        for sym, _ in items:
            group_map[sym] = label
    return group_map


async def main(
    export_csv: bool,
    group_by: str,
    account_number: str | None = None,
    list_accounts: bool = False,
):
    console = Console()
    async with await RenewableSession() as sesh:
        if list_accounts:
            acc_table = Table(header_style="bold", title="Open Tastytrade Accounts")
            acc_table.add_column("#", justify="right")
            acc_table.add_column("Account Number")
            acc_table.add_column("Nickname")
            for idx, acc in enumerate(sesh.accounts, start=1):
                acc_table.add_row(str(idx), acc.account_number, acc.nickname or "")
            console.print(acc_table)
            return

        table = Table(
            header_style="bold",
            title_style="bold",
            title="Positions with Streamer Symbols",
        )
        table.add_column("#", justify="left")
        table.add_column("Group", justify="left")
        table.add_column("Symbol", justify="left")
        table.add_column("Streamer Symbol", justify="left")
        table.add_column("Qty", justify="right")
        table.add_column("Position Type", justify="center")
        table.add_column("Cost", justify="right")

        account = sesh.get_account(account_number)
        positions = await account.get_positions(sesh, include_marks=True)
        positions.sort(key=lambda pos: pos.symbol)

        options_symbols = [
            p.symbol for p in positions if p.instrument_type == InstrumentType.EQUITY_OPTION
        ]
        options = (
            await gather(*[Option.get(sesh, s) for s in options_symbols])
            if options_symbols
            else ()
        )
        options_dict = {o.symbol: o for o in options}
        spread_groups = compute_spread_groups(positions, options_dict)

        csv_data = [] if export_csv else None

        for i, pos in enumerate(positions):
            streamer_symbol = "N/A"
            if pos.instrument_type == InstrumentType.EQUITY_OPTION:
                option = options_dict.get(pos.symbol)
                if option:
                    streamer_symbol = option.streamer_symbol

            open_price = pos.average_open_price
            position_type = "Long" if pos.quantity_direction == "Long" else "Short"
            adjusted_quantity = (
                pos.quantity if pos.quantity_direction == "Long" else -pos.quantity
            )

            if group_by == "spread" and pos.symbol in spread_groups:
                group_name = spread_groups[pos.symbol]
            else:
                group_name = pos.underlying_symbol or pos.symbol.split()[0]

            table.add_row(
                str(i + 1),
                group_name,
                pos.symbol,
                streamer_symbol,
                f"{adjusted_quantity:g}",
                position_type,
                f"{open_price:.2f}",
            )

            if export_csv and streamer_symbol != "N/A":
                csv_data.append(
                    [group_name, streamer_symbol, f"{adjusted_quantity:g}", f"{open_price:.4f}".rstrip("0").rstrip(".")]
                )

        if export_csv:
            csv_path = os.path.join("data", "positions-watchlist.csv")
            os.makedirs("data", exist_ok=True)
            with open(csv_path, mode="w", newline="") as csv_file:
                writer = csv.writer(csv_file)
                writer.writerow(["group_name", "streamer_symbol", "quantity", "open_price"])
                writer.writerows(csv_data)

        console.print(table)

        if export_csv:
            console.print(
                f"Portfolio Position with Symbols saved to {csv_path}", style="green"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Display portfolio positions with streamer symbols."
    )
    parser.add_argument(
        "--export-csv",
        action="store_true",
        help="Export the positions data to data/positions-watchlist.csv",
    )
    parser.add_argument(
        "--group-by",
        choices=["underlying", "spread"],
        default="underlying",
        help="How to assign group_name (default: underlying; use 'spread' to group by expiration/type/strikes).",
    )
    parser.add_argument(
        "--account",
        default=None,
        help="Account number to query (overrides TT_ACCOUNT and ttcli.cfg default-account).",
    )
    parser.add_argument(
        "--list-accounts",
        action="store_true",
        help="List all open Tastytrade subaccounts and exit.",
    )
    args = parser.parse_args()
    asyncio.run(
        main(
            export_csv=args.export_csv,
            group_by=args.group_by,
            account_number=args.account,
            list_accounts=args.list_accounts,
        )
    )
