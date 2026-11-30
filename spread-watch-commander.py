import argparse
import asyncio
from datetime import datetime
from decimal import Decimal
from typing import Dict

import pandas as pd
from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from tastytrade import DXLinkStreamer
from tastytrade.dxfeed import Quote
from tastytrade.instruments import InstrumentType, Option

from positions_with_streamer_symbols import compute_spread_groups
from utils import RenewableSession, gather

console = Console()
DATA_FILE = "data/positions-watchlist.csv"


async def process_quotes(
    streamer: DXLinkStreamer,
    prices: dict[str, Decimal],
    update_event: asyncio.Event,
) -> None:
    """Listen to live quotes and update current mid prices."""
    async for quote in streamer.listen(Quote):
        if quote and quote.bid_price is not None and quote.ask_price is not None:
            prices[quote.event_symbol] = (quote.bid_price + quote.ask_price) / 2
            update_event.set()


def calculate_strategy_metrics(df: pd.DataFrame) -> pd.DataFrame:
    """
    Calculate current net value, net open price, P&L amount, and P&L percentage
    for each strategy group.
    """
    work = df.copy()
    work["has_quote"] = work["market_price"].notna()
    work["effective_price"] = work["market_price"].fillna(0.0)
    work["net_value"] = work["effective_price"] * work["quantity"]
    work["initial_net"] = work["open_price"] * work["quantity"]

    grouped = (
        work.groupby("group_name", sort=True)
        .agg(
            current_net=("net_value", "sum"),
            net_open_price=("initial_net", "sum"),
            all_quoted=("has_quote", "all"),
        )
        .reset_index()
    )
    grouped["pl_amount"] = grouped["current_net"] - grouped["net_open_price"]
    grouped["pl_percentage"] = grouped.apply(
        lambda row: (row["pl_amount"] / abs(row["net_open_price"])) * 100
        if row["net_open_price"] != 0
        else 0.0,
        axis=1,
    )
    return grouped


async def load_live_positions_df(
    session: RenewableSession, account_number: str | None = None
) -> tuple[pd.DataFrame, str]:
    """Fetch open equity option positions directly from Tastytrade and group by spread."""
    account = session.get_account(account_number)
    positions = await account.get_positions(session, include_marks=True)
    positions.sort(key=lambda pos: pos.symbol)

    options_symbols = [
        p.symbol for p in positions if p.instrument_type == InstrumentType.EQUITY_OPTION
    ]
    options = (
        await gather(*[Option.get(session, s) for s in options_symbols])
        if options_symbols
        else ()
    )
    options_dict = {o.symbol: o for o in options}
    spread_groups = compute_spread_groups(positions, options_dict)

    rows = []
    for pos in positions:
        if pos.instrument_type != InstrumentType.EQUITY_OPTION:
            continue
        opt = options_dict.get(pos.symbol)
        if not opt:
            continue
        qty = float(pos.quantity if pos.quantity_direction == "Long" else -pos.quantity)
        rows.append(
            {
                "group_name": spread_groups.get(pos.symbol, pos.underlying_symbol),
                "streamer_symbol": opt.streamer_symbol,
                "quantity": qty,
                "open_price": float(pos.average_open_price),
            }
        )
    return pd.DataFrame(rows), account.account_number


def build_dashboard(
    df: pd.DataFrame,
    previous_prices: dict[str, float | None],
    source_label: str,
    last_update_time: datetime | None,
    show_strategies: bool,
    show_details: bool,
) -> Group:
    """Build the Rich renderable group for the live terminal dashboard."""
    renderables = []

    header_rule = Table.grid(expand=True)
    header_rule.add_row(Text("Portfolio Strategy Monitor", style="bold underline", justify="center"))
    renderables.append(header_rule)
    renderables.append(Text(f"Data Source: {source_label}", style="bold yellow"))

    strategy_metrics = calculate_strategy_metrics(df)

    if show_strategies:
        table = Table(show_header=True, header_style="bold magenta", box=box.SIMPLE, show_footer=True)
        table.add_column("Group Name", style="bold", footer="TOTAL")
        table.add_column("Net Value", justify="right")
        table.add_column("Net Open", justify="right")
        table.add_column("P&L $", justify="right")
        table.add_column("P&L %", justify="right")

        total_current = 0.0
        total_open = 0.0
        any_quoted = False

        for _, row in strategy_metrics.iterrows():
            open_str = f"{row['net_open_price']:.2f}"
            if not row["all_quoted"]:
                table.add_row(
                    str(row["group_name"]),
                    "[dim]...[/dim]",
                    open_str,
                    "[dim]waiting[/dim]",
                    "[dim]--[/dim]",
                )
                continue

            any_quoted = True
            total_current += float(row["current_net"])
            total_open += float(row["net_open_price"])

            pl_amt = float(row["pl_amount"])
            pl_pct = float(row["pl_percentage"])
            color = "green" if pl_amt > 0 else "red" if pl_amt < 0 else "white"

            table.add_row(
                str(row["group_name"]),
                f"{row['current_net']:.2f}",
                open_str,
                f"[{color}]{pl_amt:+.2f}[/{color}]",
                f"[{color}]{pl_pct:+.2f}%[/{color}]",
            )

        if any_quoted:
            total_pl = total_current - total_open
            total_pct = (total_pl / abs(total_open)) * 100 if total_open != 0 else 0.0
            total_color = "green" if total_pl > 0 else "red" if total_pl < 0 else "white"
            table.columns[1].footer = f"{total_current:.2f}"
            table.columns[2].footer = f"{total_open:.2f}"
            table.columns[3].footer = f"[{total_color}]{total_pl:+.2f}[/{total_color}]"
            table.columns[4].footer = f"[{total_color}]{total_pct:+.2f}%[/{total_color}]"

        renderables.append(table)

    if show_details:
        detail_table = Table(show_header=True, header_style="bold cyan", box=box.SIMPLE)
        detail_table.add_column("Group Name", style="dim")
        detail_table.add_column("Symbol", style="bold")
        detail_table.add_column("Qty", justify="right")
        detail_table.add_column("Open", justify="right")
        detail_table.add_column("Mark", justify="right")

        for _, row in df.iterrows():
            sym = row["streamer_symbol"]
            current_price = row["market_price"]
            if pd.isna(current_price):
                mark_str = "[dim]--[/dim]"
            else:
                current_val = float(current_price)
                prev_price = previous_prices.get(sym)
                if prev_price is not None and current_val > prev_price:
                    color = "green"
                elif prev_price is not None and current_val < prev_price:
                    color = "red"
                else:
                    color = "white"
                mark_str = f"[{color}]{current_val:.2f}[/{color}]"
                previous_prices[sym] = current_val

            qty_val = float(row["quantity"])
            detail_table.add_row(
                str(row["group_name"]),
                str(sym),
                f"{qty_val:g}",
                f"{float(row['open_price']):.2f}",
                mark_str,
            )

        renderables.append(detail_table)

    current_time = datetime.now().strftime("%H:%M:%S")
    if last_update_time is None:
        update_str = "waiting for first quote..."
    else:
        seconds_since = (datetime.now() - last_update_time).seconds
        update_str = f"{seconds_since}s ago"

    renderables.append(Text(f"Current time: {current_time} | Last quote: {update_str}"))
    renderables.append(
        Panel(
            Text("Press Ctrl+C to quit", justify="center", style="bold white on blue"),
            title="Instruction",
        )
    )
    return Group(*renderables)


async def async_main(
    data_file: str,
    use_live: bool,
    account_number: str | None,
    show_strategies: bool,
    show_details: bool,
) -> None:
    """Main asynchronous loop to stream quotes and update the terminal dashboard."""
    async with await RenewableSession() as session:
        if use_live:
            df, active_account = await load_live_positions_df(session, account_number)
            source_label = f"Live Account ({active_account})"
        else:
            df = pd.read_csv(data_file)
            source_label = data_file

        if df.empty:
            console.print("[yellow]No option positions found to monitor.[/yellow]")
            return

        df["market_price"] = pd.NA
        symbol_list = df["streamer_symbol"].dropna().unique().tolist()
        prices: Dict[str, Decimal] = {}
        previous_prices: dict[str, float | None] = {sym: None for sym in symbol_list}
        update_event = asyncio.Event()
        last_update_time: datetime | None = None

        async with DXLinkStreamer(session) as streamer:
            await streamer.subscribe(Quote, symbol_list)
            quote_task = asyncio.create_task(process_quotes(streamer, prices, update_event))

            try:
                with Live(
                    build_dashboard(
                        df,
                        previous_prices,
                        source_label,
                        last_update_time,
                        show_strategies,
                        show_details,
                    ),
                    console=console,
                    refresh_per_second=2,
                    screen=True,
                ) as live:
                    while True:
                        try:
                            await asyncio.wait_for(update_event.wait(), timeout=1.0)
                            update_event.clear()
                            last_update_time = datetime.now()
                        except asyncio.TimeoutError:
                            pass

                        for symbol, price in list(prices.items()):
                            df.loc[df["streamer_symbol"] == symbol, "market_price"] = float(price)

                        live.update(
                            build_dashboard(
                                df,
                                previous_prices,
                                source_label,
                                last_update_time,
                                show_strategies,
                                show_details,
                            )
                        )
            finally:
                quote_task.cancel()
                await asyncio.gather(quote_task, return_exceptions=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Real-time Option Tickers Display")
    parser.add_argument(
        "--strategies",
        action="store_true",
        help="Display the strategy table",
    )
    parser.add_argument(
        "--details",
        action="store_true",
        help="Display the leg details table",
    )
    parser.add_argument(
        "--file",
        default=DATA_FILE,
        help=f"Watchlist CSV file (default: {DATA_FILE})",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Fetch open positions directly from your Tastytrade account (grouped by spread)",
    )
    parser.add_argument(
        "--account",
        default=None,
        help="Account number for --live mode (overrides TT_ACCOUNT and ttcli.cfg default-account).",
    )
    args = parser.parse_args()

    if not args.strategies and not args.details:
        show_strategies = True
        show_details = False
    else:
        show_strategies = args.strategies
        show_details = args.details

    try:
        asyncio.run(async_main(args.file, args.live, args.account, show_strategies, show_details))
    except KeyboardInterrupt:
        console.print("\n[bold red]Exiting...[/bold red]")


if __name__ == "__main__":
    main()
