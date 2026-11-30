from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Iterable, Literal

import pandas as pd

_STREAMER_RE = re.compile(r"^\.([A-Z0-9./]+?)(\d{6})([CP])(\d+(?:\.\d+)?)$")


@dataclass
class OptionLeg:
    """Normalized representation of a single option leg."""

    streamer_symbol: str
    underlying: str
    expiration: date
    option_type: Literal["C", "P"]
    strike: float
    quantity: float
    open_price: float
    multiplier: float = 100.0
    market_price: float | None = None
    bid_price: float | None = None
    ask_price: float | None = None
    occ_symbol: str | None = None


@dataclass
class StrategyGroup:
    """A paired option strategy (vertical spread, diagonal/calendar, or single leg)."""

    group_id: str
    strategy_type: str
    underlying: str
    expiration: date | None
    contracts: float
    legs: list[OptionLeg] = field(default_factory=list)
    width: float | None = None

    def dte(self, as_of: date | None = None) -> int | None:
        if self.expiration is None:
            return None
        ref = as_of or date.today()
        return (self.expiration - ref).days


@dataclass
class StrategyMetrics:
    """Computed valuation, P&L, and risk metrics for a StrategyGroup."""

    group: StrategyGroup
    all_quoted: bool
    unit_open: float
    unit_mark: float | None
    total_open_dollars: float
    total_mark_dollars: float | None
    pl_dollars: float | None
    pl_pct: float | None
    pct_of_max_profit: float | None
    max_profit_dollars: float | None
    cost_anomaly: bool = False
    wide_quote: bool = False


def parse_streamer_symbol(symbol: str) -> tuple[str, date, Literal["C", "P"], float] | None:
    """
    Parse a DXLink option streamer symbol (e.g. '.ACHR270115C10', '.EOSE260116C4.5')
    into (underlying, expiration_date, option_type, strike).
    """
    match = _STREAMER_RE.match(symbol.strip())
    if not match:
        return None
    underlying, yymmdd, opt_type, strike_str = match.groups()
    exp = date(2000 + int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:6]))
    return underlying, exp, opt_type, float(strike_str)  # type: ignore[return-value]


def format_strike(strike: float) -> str:
    return f"{strike:g}"


def _clone_leg(leg: OptionLeg, quantity: float) -> OptionLeg:
    return OptionLeg(
        streamer_symbol=leg.streamer_symbol,
        underlying=leg.underlying,
        expiration=leg.expiration,
        option_type=leg.option_type,
        strike=leg.strike,
        quantity=quantity,
        open_price=leg.open_price,
        multiplier=leg.multiplier,
        market_price=leg.market_price,
        bid_price=leg.bid_price,
        ask_price=leg.ask_price,
        occ_symbol=leg.occ_symbol,
    )


def _classify_vertical(
    option_type: Literal["C", "P"], long_strike: float, short_strike: float
) -> str:
    if option_type == "C":
        return "Call Debit" if long_strike < short_strike else "Call Credit"
    return "Put Debit" if long_strike > short_strike else "Put Credit"


def _make_group_id(
    underlying: str,
    expiration: date,
    option_type: Literal["C", "P"],
    strikes: Iterable[float],
    existing_ids: set[str],
) -> str:
    strike_label = "/".join(format_strike(s) for s in sorted(strikes))
    base = f"{underlying} {expiration.strftime('%y%m%d')}{option_type} {strike_label}"
    if base not in existing_ids:
        existing_ids.add(base)
        return base
    idx = 2
    while f"{base} #{idx}" in existing_ids:
        idx += 1
    unique = f"{base} #{idx}"
    existing_ids.add(unique)
    return unique


def _consolidate_legs(legs: list[OptionLeg]) -> list[OptionLeg]:
    """Combine identical streamer_symbol legs if split/duplicated in input."""
    by_sym: dict[str, OptionLeg] = {}
    for leg in legs:
        existing = by_sym.get(leg.streamer_symbol)
        if existing is None:
            by_sym[leg.streamer_symbol] = _clone_leg(leg, leg.quantity)
            continue
        new_qty = existing.quantity + leg.quantity
        if abs(new_qty) < 1e-9:
            del by_sym[leg.streamer_symbol]
        else:
            existing.quantity = new_qty
    return [l for l in by_sym.values() if abs(l.quantity) > 1e-9]


def pair_strategies(legs: list[OptionLeg], pair_diagonals: bool = True) -> list[StrategyGroup]:
    """
    Pair option legs into vertical spreads (Call/Put Debit & Credit Spreads),
    optional Calendars/Diagonals, and remaining Single legs.

    Algorithm:
    1. Within each (underlying, expiration, option_type) bucket, greedily pair
       long and short legs sorted by narrowest strike width first.
    2. Optionally pair leftover opposite-signed legs of the same (underlying, option_type)
       across expirations into Calendar/Diagonal spreads.
    3. Emit remaining unmatched legs as Single Long/Short Call/Put groups.
    """
    consolidated = _consolidate_legs(legs)
    groups: list[StrategyGroup] = []
    existing_ids: set[str] = set()
    leftovers: list[OptionLeg] = []

    buckets: dict[tuple[str, date, Literal["C", "P"]], list[OptionLeg]] = defaultdict(list)
    for leg in consolidated:
        buckets[(leg.underlying, leg.expiration, leg.option_type)].append(leg)

    for (underlying, exp, opt_type) in sorted(buckets.keys()):
        bucket_legs = buckets[(underlying, exp, opt_type)]
        longs = sorted([l for l in bucket_legs if l.quantity > 0], key=lambda x: x.strike)
        shorts = sorted([l for l in bucket_legs if l.quantity < 0], key=lambda x: x.strike)
        total_l = sum(l.quantity for l in longs)
        total_s = sum(abs(s.quantity) for s in shorts)

        if abs(total_l - total_s) < 1e-9 and longs and shorts:
            # Balanced bucket: monotonic pairing of sorted longs and sorted shorts
            # minimizes total strike distance and keeps overlapping debit spreads un-nested
            # (e.g. +15C/+17C with -20C/-25C pairs as 15/20 and 17/25).
            li, si = 0, 0
            rem_l = longs[0].quantity
            rem_s = abs(shorts[0].quantity)
            while li < len(longs) and si < len(shorts):
                long_leg = longs[li]
                short_leg = shorts[si]
                matched = min(rem_l, rem_s)
                if matched > 1e-9 and long_leg.strike != short_leg.strike:
                    pair_legs = [
                        _clone_leg(long_leg, matched),
                        _clone_leg(short_leg, -matched),
                    ]
                    pair_legs.sort(key=lambda x: x.strike)
                    strategy_type = _classify_vertical(opt_type, long_leg.strike, short_leg.strike)
                    group_id = _make_group_id(
                        underlying, exp, opt_type, [long_leg.strike, short_leg.strike], existing_ids
                    )
                    groups.append(
                        StrategyGroup(
                            group_id=group_id,
                            strategy_type=strategy_type,
                            underlying=underlying,
                            expiration=exp,
                            contracts=matched,
                            legs=pair_legs,
                            width=abs(long_leg.strike - short_leg.strike),
                        )
                    )
                elif matched > 1e-9:
                    leftovers.append(_clone_leg(long_leg, matched))
                    leftovers.append(_clone_leg(short_leg, -matched))

                rem_l -= matched
                rem_s -= matched
                if rem_l <= 1e-9:
                    li += 1
                    if li < len(longs):
                        rem_l = longs[li].quantity
                if rem_s <= 1e-9:
                    si += 1
                    if si < len(shorts):
                        rem_s = abs(shorts[si].quantity)
            continue

        # Unbalanced bucket: greedy narrowest-width match first, leaving excess legs unmatched
        rem_long = {id(l): l.quantity for l in longs}
        rem_short = {id(l): abs(l.quantity) for l in shorts}

        candidates: list[tuple[float, float, OptionLeg, OptionLeg]] = []
        for long_leg in longs:
            for short_leg in shorts:
                if long_leg.strike == short_leg.strike:
                    continue
                width = abs(long_leg.strike - short_leg.strike)
                min_strike = min(long_leg.strike, short_leg.strike)
                candidates.append((width, min_strike, long_leg, short_leg))

        candidates.sort(key=lambda item: (item[0], item[1]))

        for width, _, long_leg, short_leg in candidates:
            avail_l = rem_long[id(long_leg)]
            avail_s = rem_short[id(short_leg)]
            matched = min(avail_l, avail_s)
            if matched <= 1e-9:
                continue
            rem_long[id(long_leg)] -= matched
            rem_short[id(short_leg)] -= matched

            pair_legs = [
                _clone_leg(long_leg, matched),
                _clone_leg(short_leg, -matched),
            ]
            pair_legs.sort(key=lambda x: x.strike)
            strategy_type = _classify_vertical(opt_type, long_leg.strike, short_leg.strike)
            group_id = _make_group_id(
                underlying, exp, opt_type, [long_leg.strike, short_leg.strike], existing_ids
            )
            groups.append(
                StrategyGroup(
                    group_id=group_id,
                    strategy_type=strategy_type,
                    underlying=underlying,
                    expiration=exp,
                    contracts=matched,
                    legs=pair_legs,
                    width=width,
                )
            )

        for leg in longs:
            if rem_long[id(leg)] > 1e-9:
                leftovers.append(_clone_leg(leg, rem_long[id(leg)]))
        for leg in shorts:
            if rem_short[id(leg)] > 1e-9:
                leftovers.append(_clone_leg(leg, -rem_short[id(leg)]))

    still_unmatched: list[OptionLeg] = []
    if pair_diagonals and leftovers:
        diag_buckets: dict[tuple[str, Literal["C", "P"]], list[OptionLeg]] = defaultdict(list)
        for leg in leftovers:
            diag_buckets[(leg.underlying, leg.option_type)].append(leg)

        for (underlying, opt_type) in sorted(diag_buckets.keys()):
            d_legs = diag_buckets[(underlying, opt_type)]
            longs = sorted([l for l in d_legs if l.quantity > 0], key=lambda x: (x.expiration, x.strike))
            shorts = sorted([l for l in d_legs if l.quantity < 0], key=lambda x: (x.expiration, x.strike))
            rem_l = [l.quantity for l in longs]
            rem_s = [abs(l.quantity) for l in shorts]

            for i, long_leg in enumerate(longs):
                for j, short_leg in enumerate(shorts):
                    matched = min(rem_l[i], rem_s[j])
                    if matched <= 1e-9:
                        continue
                    rem_l[i] -= matched
                    rem_s[j] -= matched
                    is_cal = long_leg.strike == short_leg.strike
                    stype = "Calendar" if is_cal else "Diagonal"
                    exp_label = (
                        f"{short_leg.expiration.strftime('%y%m%d')}/{long_leg.expiration.strftime('%y%m%d')}"
                    )
                    strike_label = (
                        format_strike(long_leg.strike)
                        if is_cal
                        else f"{format_strike(long_leg.strike)}/{format_strike(short_leg.strike)}"
                    )
                    base = f"{underlying} {exp_label}{opt_type} {strike_label}"
                    group_id = base if base not in existing_ids else f"{base} #{len(existing_ids) + 1}"
                    existing_ids.add(group_id)
                    groups.append(
                        StrategyGroup(
                            group_id=group_id,
                            strategy_type=stype,
                            underlying=underlying,
                            expiration=min(long_leg.expiration, short_leg.expiration),
                            contracts=matched,
                            legs=[
                                _clone_leg(long_leg, matched),
                                _clone_leg(short_leg, -matched),
                            ],
                            width=None,
                        )
                    )

            for i, leg in enumerate(longs):
                if rem_l[i] > 1e-9:
                    still_unmatched.append(_clone_leg(leg, rem_l[i]))
            for j, leg in enumerate(shorts):
                if rem_s[j] > 1e-9:
                    still_unmatched.append(_clone_leg(leg, -rem_s[j]))
    else:
        still_unmatched = leftovers

    for leg in sorted(still_unmatched, key=lambda x: (x.underlying, x.expiration, x.option_type, x.strike)):
        side = "Long" if leg.quantity > 0 else "Short"
        kind = "Call" if leg.option_type == "C" else "Put"
        group_id = _make_group_id(
            leg.underlying, leg.expiration, leg.option_type, [leg.strike], existing_ids
        )
        groups.append(
            StrategyGroup(
                group_id=group_id,
                strategy_type=f"{side} {kind}",
                underlying=leg.underlying,
                expiration=leg.expiration,
                contracts=abs(leg.quantity),
                legs=[leg],
                width=None,
            )
        )

    groups.sort(key=lambda g: (g.underlying, g.expiration or date.max, g.group_id))
    return groups


def _is_wide_quote(leg: OptionLeg) -> bool:
    if leg.bid_price is None or leg.ask_price is None:
        return False
    spread = leg.ask_price - leg.bid_price
    if spread < 0:
        return True
    if leg.bid_price == 0 and leg.ask_price > 0.15:
        return True
    mid = (leg.bid_price + leg.ask_price) / 2
    if mid > 0 and spread / mid > 0.5 and spread >= 0.10:
        return True
    return False


def compute_strategy_metrics(group: StrategyGroup) -> StrategyMetrics:
    """
    Compute unit prices, true dollar P&L (x multiplier), return on risk %,
    % of max profit (for verticals), and cost/liquidity warning flags.
    """
    contracts = group.contracts if group.contracts > 0 else 1.0
    total_open_dollars = sum(l.open_price * l.quantity * l.multiplier for l in group.legs)
    unit_open = sum(l.open_price * l.quantity for l in group.legs) / contracts

    all_quoted = all(
        l.market_price is not None and not math.isnan(l.market_price)
        for l in group.legs
    )
    wide_quote = any(_is_wide_quote(l) for l in group.legs)

    if all_quoted:
        total_mark_dollars: float | None = sum(
            float(l.market_price) * l.quantity * l.multiplier for l in group.legs
        )
        unit_mark: float | None = (
            sum(float(l.market_price) * l.quantity for l in group.legs) / contracts
        )
        pl_dollars: float | None = total_mark_dollars - total_open_dollars
    else:
        total_mark_dollars = None
        unit_mark = None
        pl_dollars = None

    cost_anomaly = False
    max_profit_dollars: float | None = None
    pl_pct: float | None = None
    pct_of_max_profit: float | None = None

    avg_mult = group.legs[0].multiplier if group.legs else 100.0
    is_debit_vertical = group.strategy_type in ("Call Debit", "Put Debit") and group.width is not None
    is_credit_vertical = group.strategy_type in ("Call Credit", "Put Credit") and group.width is not None

    if is_debit_vertical and group.width is not None:
        if unit_open <= 0 or unit_open >= group.width:
            cost_anomaly = True
        else:
            max_risk_dollars = total_open_dollars
            max_value_dollars = group.width * contracts * avg_mult
            max_profit_dollars = max_value_dollars - max_risk_dollars
            if pl_dollars is not None:
                pl_pct = (pl_dollars / max_risk_dollars) * 100
                if max_profit_dollars > 0:
                    pct_of_max_profit = (pl_dollars / max_profit_dollars) * 100
    elif is_credit_vertical and group.width is not None:
        credit_per_spread = -unit_open
        if credit_per_spread <= 0 or credit_per_spread >= group.width:
            cost_anomaly = True
        else:
            max_profit_dollars = credit_per_spread * contracts * avg_mult
            max_risk_dollars = (group.width - credit_per_spread) * contracts * avg_mult
            if pl_dollars is not None:
                if max_risk_dollars > 0:
                    pl_pct = (pl_dollars / max_risk_dollars) * 100
                if max_profit_dollars > 0:
                    pct_of_max_profit = (pl_dollars / max_profit_dollars) * 100
    else:
        if abs(total_open_dollars) > 1e-6 and pl_dollars is not None:
            pl_pct = (pl_dollars / abs(total_open_dollars)) * 100

    return StrategyMetrics(
        group=group,
        all_quoted=all_quoted,
        unit_open=unit_open,
        unit_mark=unit_mark,
        total_open_dollars=total_open_dollars,
        total_mark_dollars=total_mark_dollars,
        pl_dollars=pl_dollars,
        pl_pct=pl_pct,
        pct_of_max_profit=pct_of_max_profit,
        max_profit_dollars=max_profit_dollars,
        cost_anomaly=cost_anomaly,
        wide_quote=wide_quote,
    )


def build_groups_from_df(df: pd.DataFrame, auto_pair: bool = True) -> list[StrategyGroup]:
    """
    Build StrategyGroups from a watchlist DataFrame containing
    [group_name, streamer_symbol, quantity, open_price].
    If auto_pair=True, parses streamer symbols and pairs debit/credit spreads
    automatically; if auto_pair=False, preserves existing df['group_name'] buckets.
    """
    if df.empty:
        return []

    grouped: dict[str, list[OptionLeg]] = defaultdict(list)
    for _, row in df.iterrows():
        sym = str(row["streamer_symbol"])
        parsed = parse_streamer_symbol(sym)
        if parsed is None:
            continue
        underlying, exp, opt_type, strike = parsed
        gname = str(row.get("group_name", underlying))
        grouped[gname].append(
            OptionLeg(
                streamer_symbol=sym,
                underlying=underlying,
                expiration=exp,
                option_type=opt_type,
                strike=strike,
                quantity=float(row["quantity"]),
                open_price=float(row["open_price"]),
            )
        )

    if auto_pair:
        all_legs = [leg for glegs in grouped.values() for leg in glegs]
        return pair_strategies(all_legs)

    groups: list[StrategyGroup] = []
    for gname, glegs in sorted(grouped.items()):
        sub_groups = pair_strategies(glegs)
        if len(sub_groups) == 1:
            g = sub_groups[0]
            g.group_id = gname
            groups.append(g)
        else:
            exps = {l.expiration for l in glegs}
            groups.append(
                StrategyGroup(
                    group_id=gname,
                    strategy_type="Custom",
                    underlying=glegs[0].underlying,
                    expiration=min(exps) if exps else None,
                    contracts=1.0,
                    legs=glegs,
                    width=None,
                )
            )
    return groups


def build_groups_from_positions(positions, options_dict: dict) -> list[StrategyGroup]:
    """Build StrategyGroups directly from Tastytrade CurrentPosition + Option dicts."""
    legs: list[OptionLeg] = []
    for pos in positions:
        opt = options_dict.get(pos.symbol)
        if not opt:
            continue
        qty = float(pos.quantity if pos.quantity_direction == "Long" else -pos.quantity)
        legs.append(
            OptionLeg(
                streamer_symbol=opt.streamer_symbol,
                underlying=opt.underlying_symbol,
                expiration=opt.expiration_date,
                option_type=opt.option_type.value,
                strike=float(opt.strike_price),
                quantity=qty,
                open_price=float(pos.average_open_price),
                multiplier=float(pos.multiplier or 100),
                occ_symbol=pos.symbol,
            )
        )
    return pair_strategies(legs)
