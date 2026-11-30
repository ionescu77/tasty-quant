import argparse
import asyncio
import csv
import os
from rich.console import Console
from rich.table import Table
from tastytrade.instruments import InstrumentType, Option

from strategies import build_groups_from_positions
from utils import RenewableSession, gather

"""
    - connect to TastyTrade
    - Query portfolio current positions
    - Retrieve data with Streamer Symbols
    - Write positions to csv file
"""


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

        table = Table(
            header_style="bold",
            title_style="bold",
            title=f"Positions with Streamer Symbols ({account.account_number})",
        )
        table.add_column("#", justify="left")
        table.add_column("Group", justify="left")
        if group_by == "spread":
            table.add_column("Strategy", justify="left")
        table.add_column("Symbol", justify="left")
        table.add_column("Streamer Symbol", justify="left")
        table.add_column("Qty", justify="right")
        table.add_column("Position Type", justify="center")
        table.add_column("Cost", justify="right")

        csv_data: list[list[str]] = []

        if group_by == "spread":
            groups = build_groups_from_positions(positions, options_dict)
            row_idx = 0
            for grp in groups:
                for leg in grp.legs:
                    row_idx += 1
                    pos_type = "Long" if leg.quantity > 0 else "Short"
                    table.add_row(
                        str(row_idx),
                        grp.group_id,
                        grp.strategy_type,
                        leg.occ_symbol or leg.streamer_symbol,
                        leg.streamer_symbol,
                        f"{leg.quantity:g}",
                        pos_type,
                        f"{leg.open_price:.2f}",
                    )
                    if export_csv:
                        csv_data.append(
                            [
                                grp.group_id,
                                leg.streamer_symbol,
                                f"{leg.quantity:g}",
                                f"{leg.open_price:.4f}".rstrip("0").rstrip("."),
                            ]
                        )
        else:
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
                        [
                            group_name,
                            streamer_symbol,
                            f"{adjusted_quantity:g}",
                            f"{open_price:.4f}".rstrip("0").rstrip("."),
                        ]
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
        help="How to assign group_name (default: underlying; use 'spread' to pair debit/credit spreads).",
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
