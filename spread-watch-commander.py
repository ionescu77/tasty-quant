import argparse
import asyncio
from datetime import datetime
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

from strategies import (
    StrategyGroup,
    build_groups_from_df,
    build_groups_from_positions,
    compute_strategy_metrics,
)
from utils import RenewableSession, gather

console = Console()
DATA_FILE = "data/positions-watchlist.csv"


async def process_quotes(
    streamer: DXLinkStreamer,
    quotes: dict[str, tuple[float, float, float]],
    update_event: asyncio.Event,
) -> None:
    """Listen to live quotes and store (bid, ask, mid) per streamer symbol."""
    async for quote in streamer.listen(Quote):
        if quote and quote.bid_price is not None and quote.ask_price is not None:
            bid = float(quote.bid_price)
            ask = float(quote.ask_price)
            mid = (bid + ask) / 2
            quotes[quote.event_symbol] = (bid, ask, mid)
            update_event.set()


def apply_quotes_to_groups(
    groups: list[StrategyGroup],
    quotes: dict[str, tuple[float, float, float]],
) -> None:
    for grp in groups:
        for leg in grp.legs:
            q = quotes.get(leg.streamer_symbol)
            if q is not None:
                leg.bid_price, leg.ask_price, leg.market_price = q


async def load_live_groups(
    session: RenewableSession, account_number: str | None = None
) -> tuple[list[StrategyGroup], str]:
    """Fetch open equity option positions from Tastytrade and pair into strategies."""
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
    return build_groups_from_positions(positions, options_dict), account.account_number


_SHORT_TYPE = {
    "Call Debit": "C-Deb",
    "Call Credit": "C-Cred",
    "Put Debit": "P-Deb",
    "Put Credit": "P-Cred",
    "Long Call": "L-Call",
    "Short Call": "S-Call",
    "Long Put": "L-Put",
    "Short Put": "S-Put",
}


def build_dashboard(
    groups: list[StrategyGroup],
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

    metrics_list = [compute_strategy_metrics(g) for g in groups]

    if show_strategies:
        table = Table(
            show_header=True,
            header_style="bold magenta",
            box=box.SIMPLE,
            show_footer=True,
            padding=(0, 1),
        )
        table.add_column("Strategy", style="bold", footer="TOTAL", no_wrap=True)
        table.add_column("Type", no_wrap=True)
        table.add_column("DTE", justify="right", no_wrap=True)
        table.add_column("Qty", justify="right", no_wrap=True)
        table.add_column("Open", justify="right", no_wrap=True)
        table.add_column("Mark", justify="right", no_wrap=True)
        table.add_column("W", justify="right", no_wrap=True)
        table.add_column("P&L $", justify="right", no_wrap=True)
        table.add_column("P&L %", justify="right", no_wrap=True)
        table.add_column("Max%", justify="right", no_wrap=True)

        total_open_dollars = 0.0
        total_mark_dollars = 0.0
        any_quoted = False
        has_anomaly = False
        has_wide = False

        for m in metrics_list:
            g = m.group
            dte_val = g.dte()
            dte_str = str(dte_val) if dte_val is not None else "--"
            width_str = f"{g.width:g}" if g.width is not None else "--"
            open_str = f"{m.unit_open:.2f}{'*' if m.cost_anomaly else ''}"
            if m.cost_anomaly:
                has_anomaly = True

            short_type = _SHORT_TYPE.get(g.strategy_type, g.strategy_type)
            if not m.all_quoted or m.unit_mark is None or m.pl_dollars is None:
                table.add_row(
                    g.group_id,
                    short_type,
                    dte_str,
                    f"{g.contracts:g}",
                    open_str,
                    "[dim]...[/dim]",
                    width_str,
                    "[dim]waiting[/dim]",
                    "[dim]--[/dim]",
                    "[dim]--[/dim]",
                )
                continue

            any_quoted = True
            total_open_dollars += m.total_open_dollars
            if m.total_mark_dollars is not None:
                total_mark_dollars += m.total_mark_dollars

            if m.wide_quote:
                has_wide = True
            mark_str = f"{m.unit_mark:.2f}{'~' if m.wide_quote else ''}"

            pl_val = m.pl_dollars
            color = "green" if pl_val > 0 else "red" if pl_val < 0 else "white"
            pl_str = f"[{color}]{pl_val:+,.2f}[/{color}]"
            pct_str = f"[{color}]{m.pl_pct:+.1f}%[/{color}]" if m.pl_pct is not None else "[dim]--[/dim]"
            maxp_str = (
                f"[{color}]{m.pct_of_max_profit:+.1f}%[/{color}]"
                if m.pct_of_max_profit is not None
                else "[dim]--[/dim]"
            )

            table.add_row(
                g.group_id,
                short_type,
                dte_str,
                f"{g.contracts:g}",
                open_str,
                mark_str,
                width_str,
                pl_str,
                pct_str,
                maxp_str,
            )

        if any_quoted:
            total_pl = total_mark_dollars - total_open_dollars
            total_pct = (
                (total_pl / abs(total_open_dollars)) * 100
                if abs(total_open_dollars) > 1e-6
                else 0.0
            )
            t_color = "green" if total_pl > 0 else "red" if total_pl < 0 else "white"
            table.columns[4].footer = f"${total_open_dollars:,.2f}"
            table.columns[5].footer = f"${total_mark_dollars:,.2f}"
            table.columns[7].footer = f"[{t_color}]{total_pl:+,.2f}[/{t_color}]"
            table.columns[8].footer = f"[{t_color}]{total_pct:+.1f}%[/{t_color}]"

        renderables.append(table)
        notes = []
        if has_anomaly:
            notes.append("* rolled/adjusted cost basis")
        if has_wide:
            notes.append("~ wide bid-ask quote")
        if notes:
            renderables.append(Text("Note: " + " | ".join(notes), style="dim yellow"))

    if show_details:
        detail_table = Table(show_header=True, header_style="bold cyan", box=box.SIMPLE)
        detail_table.add_column("Strategy", style="dim")
        detail_table.add_column("Symbol", style="bold")
        detail_table.add_column("Qty", justify="right")
        detail_table.add_column("Open", justify="right")
        detail_table.add_column("Bid", justify="right")
        detail_table.add_column("Ask", justify="right")
        detail_table.add_column("Mark", justify="right")

        for grp in groups:
            for leg in grp.legs:
                sym = leg.streamer_symbol
                if leg.market_price is None:
                    bid_str = "[dim]--[/dim]"
                    ask_str = "[dim]--[/dim]"
                    mark_str = "[dim]--[/dim]"
                else:
                    bid_str = f"{leg.bid_price:.2f}" if leg.bid_price is not None else "--"
                    ask_str = f"{leg.ask_price:.2f}" if leg.ask_price is not None else "--"
                    prev = previous_prices.get(sym)
                    if prev is not None and leg.market_price > prev:
                        color = "green"
                    elif prev is not None and leg.market_price < prev:
                        color = "red"
                    else:
                        color = "white"
                    mark_str = f"[{color}]{leg.market_price:.2f}[/{color}]"
                    previous_prices[sym] = leg.market_price

                detail_table.add_row(
                    grp.group_id,
                    sym,
                    f"{leg.quantity:g}",
                    f"{leg.open_price:.2f}",
                    bid_str,
                    ask_str,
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
    auto_pair: bool,
    show_strategies: bool,
    show_details: bool,
) -> None:
    """Main asynchronous loop to stream quotes and update the terminal dashboard."""
    async with await RenewableSession() as session:
        if use_live:
            groups, active_account = await load_live_groups(session, account_number)
            source_label = f"Live Account ({active_account})"
        else:
            df = pd.read_csv(data_file)
            groups = build_groups_from_df(df, auto_pair=auto_pair)
            source_label = data_file

        if not groups:
            console.print("[yellow]No option positions found to monitor.[/yellow]")
            return

        symbol_list = sorted(
            {leg.streamer_symbol for grp in groups for leg in grp.legs}
        )
        quotes: Dict[str, tuple[float, float, float]] = {}
        previous_prices: dict[str, float | None] = {sym: None for sym in symbol_list}
        update_event = asyncio.Event()
        last_update_time: datetime | None = None

        async with DXLinkStreamer(session) as streamer:
            await streamer.subscribe(Quote, symbol_list)
            quote_task = asyncio.create_task(process_quotes(streamer, quotes, update_event))

            try:
                with Live(
                    build_dashboard(
                        groups,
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

                        apply_quotes_to_groups(groups, quotes)
                        live.update(
                            build_dashboard(
                                groups,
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
        help="Fetch open positions directly from your Tastytrade account (paired by strategy)",
    )
    parser.add_argument(
        "--account",
        default=None,
        help="Account number for --live mode (overrides TT_ACCOUNT and ttcli.cfg default-account).",
    )
    parser.add_argument(
        "--no-auto-pair",
        action="store_true",
        help="When reading a CSV, preserve its existing group_name column instead of auto-pairing spreads.",
    )
    args = parser.parse_args()

    if not args.strategies and not args.details:
        show_strategies = True
        show_details = False
    else:
        show_strategies = args.strategies
        show_details = args.details

    try:
        asyncio.run(
            async_main(
                args.file,
                args.live,
                args.account,
                not args.no_auto_pair,
                show_strategies,
                show_details,
            )
        )
    except KeyboardInterrupt:
        console.print("\n[bold red]Exiting...[/bold red]")


if __name__ == "__main__":
    main()
