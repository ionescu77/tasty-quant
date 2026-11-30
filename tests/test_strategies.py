import unittest
from datetime import date

import pandas as pd

from strategies import (
    OptionLeg,
    build_groups_from_df,
    compute_strategy_metrics,
    pair_strategies,
    parse_streamer_symbol,
)


def _leg(
    sym: str,
    qty: float,
    open_price: float,
    market_price: float | None = None,
    bid: float | None = None,
    ask: float | None = None,
) -> OptionLeg:
    parsed = parse_streamer_symbol(sym)
    assert parsed is not None, f"Failed to parse {sym}"
    underlying, exp, opt_type, strike = parsed
    return OptionLeg(
        streamer_symbol=sym,
        underlying=underlying,
        expiration=exp,
        option_type=opt_type,
        strike=strike,
        quantity=qty,
        open_price=open_price,
        market_price=market_price,
        bid_price=bid,
        ask_price=ask,
    )


class TestStrategies(unittest.TestCase):
    def test_parse_streamer_symbol(self):
        self.assertEqual(
            parse_streamer_symbol(".ACHR270115C10"),
            ("ACHR", date(2027, 1, 15), "C", 10.0),
        )
        self.assertEqual(
            parse_streamer_symbol(".EOSE260116C4.5"),
            ("EOSE", date(2026, 1, 16), "C", 4.5),
        )
        self.assertEqual(
            parse_streamer_symbol(".BRK.B260619P420.5"),
            ("BRK.B", date(2026, 6, 19), "P", 420.5),
        )
        self.assertIsNone(parse_streamer_symbol("SPY"))

    def test_pair_call_debit_spread_and_metrics(self):
        legs = [
            _leg(".ACHR270115C10", 1, 4.35, market_price=5.00, bid=4.90, ask=5.10),
            _leg(".ACHR270115C22", -1, 2.20, market_price=2.50, bid=2.45, ask=2.55),
        ]
        groups = pair_strategies(legs)
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g.group_id, "ACHR 270115C 10/22")
        self.assertEqual(g.strategy_type, "Call Debit")
        self.assertEqual(g.width, 12.0)
        self.assertEqual(g.contracts, 1.0)

        m = compute_strategy_metrics(g)
        self.assertTrue(m.all_quoted)
        self.assertAlmostEqual(m.unit_open, 2.15)
        self.assertAlmostEqual(m.unit_mark, 2.50)
        self.assertAlmostEqual(m.total_open_dollars, 215.0)
        self.assertAlmostEqual(m.total_mark_dollars, 250.0)
        self.assertAlmostEqual(m.pl_dollars, 35.0)
        self.assertAlmostEqual(m.pl_pct, (35.0 / 215.0) * 100)
        # Max profit = (12.0 - 2.15) * 100 = 985.0
        self.assertAlmostEqual(m.max_profit_dollars, 985.0)
        self.assertAlmostEqual(m.pct_of_max_profit, (35.0 / 985.0) * 100)
        self.assertFalse(m.cost_anomaly)
        self.assertFalse(m.wide_quote)

    def test_multi_contract_debit_spread(self):
        legs = [
            _leg(".GERN260116C1.5", 2, 0.73, market_price=0.83),
            _leg(".GERN260116C3", -2, 0.28, market_price=0.28),
        ]
        groups = pair_strategies(legs)
        self.assertEqual(len(groups), 1)
        m = compute_strategy_metrics(groups[0])
        self.assertEqual(groups[0].contracts, 2.0)
        self.assertAlmostEqual(m.unit_open, 0.45)
        self.assertAlmostEqual(m.unit_mark, 0.55)
        self.assertAlmostEqual(m.total_open_dollars, 90.0)
        self.assertAlmostEqual(m.total_mark_dollars, 110.0)
        self.assertAlmostEqual(m.pl_dollars, 20.0)
        self.assertAlmostEqual(m.pl_pct, (20.0 / 90.0) * 100)

    def test_put_credit_spread_metrics(self):
        legs = [
            _leg(".SPY260619P580", 1, 1.50, market_price=0.20),
            _leg(".SPY260619P585", -1, 3.00, market_price=0.50),
        ]
        groups = pair_strategies(legs)
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g.strategy_type, "Put Credit")
        self.assertEqual(g.width, 5.0)

        m = compute_strategy_metrics(g)
        self.assertAlmostEqual(m.unit_open, -1.50)
        self.assertAlmostEqual(m.unit_mark, -0.30)
        self.assertAlmostEqual(m.pl_dollars, 120.0)
        # Max risk = (5.0 - 1.50) * 100 = 350; max profit = 150
        self.assertAlmostEqual(m.pl_pct, (120.0 / 350.0) * 100)
        self.assertAlmostEqual(m.pct_of_max_profit, 80.0)

    def test_two_spreads_same_expiry_and_type(self):
        legs = [
            _leg(".XYZ260619C100", 1, 4.0),
            _leg(".XYZ260619C105", -1, 2.0),
            _leg(".XYZ260619C110", 1, 1.5),
            _leg(".XYZ260619C115", -1, 0.5),
        ]
        groups = pair_strategies(legs)
        self.assertEqual([g.group_id for g in groups], [
            "XYZ 260619C 100/105",
            "XYZ 260619C 110/115",
        ])

    def test_partial_quantity_splits_cleanly(self):
        legs = [
            _leg(".XYZ260619C100", 2, 4.0),
            _leg(".XYZ260619C105", -1, 2.0),
        ]
        groups = pair_strategies(legs)
        self.assertEqual(len(groups), 2)
        types = sorted(g.strategy_type for g in groups)
        self.assertEqual(types, ["Call Debit", "Long Call"])
        total_open = sum(compute_strategy_metrics(g).total_open_dollars for g in groups)
        self.assertAlmostEqual(total_open, (2 * 4.0 - 2.0) * 100)

    def test_diagonal_pairing_across_expirations(self):
        legs = [
            _leg(".AAPL270115C200", 1, 30.0),
            _leg(".AAPL260320C220", -1, 5.0),
        ]
        groups = pair_strategies(legs, pair_diagonals=True)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].strategy_type, "Diagonal")
        self.assertEqual(groups[0].group_id, "AAPL 260320/270115C 200/220")

    def test_rolled_cost_anomaly_and_wide_quote_flags(self):
        legs = [
            _leg(".IBIT250718C60", 1, 1.59, market_price=1.00, bid=0.0, ask=2.0),
            _leg(".IBIT250718C65", -1, 2.23, market_price=0.50, bid=0.45, ask=0.55),
        ]
        groups = pair_strategies(legs)
        m = compute_strategy_metrics(groups[0])
        self.assertTrue(m.cost_anomaly)
        self.assertTrue(m.wide_quote)
        self.assertIsNone(m.pl_pct)

    def test_overlapping_parallel_debit_spreads(self):
        # Overlapping spreads on the same expiry (like UUUU 15/20 + 17/25 or BTBT 2/7 + 3/10)
        # should pair monotonically rather than nesting 17/20 inside 15/25.
        legs = [
            _leg(".UUUU280121C15", 1, 8.11),
            _leg(".UUUU280121C17", 1, 4.60),
            _leg(".UUUU280121C20", -1, 7.10),
            _leg(".UUUU280121C25", -1, 3.27),
        ]
        groups = pair_strategies(legs)
        self.assertEqual([g.group_id for g in groups], [
            "UUUU 280121C 15/20",
            "UUUU 280121C 17/25",
        ])
        metrics = [compute_strategy_metrics(g) for g in groups]
        self.assertAlmostEqual(metrics[0].unit_open, 1.01)
        self.assertAlmostEqual(metrics[1].unit_open, 1.33)
        self.assertFalse(any(m.cost_anomaly for m in metrics))

    def test_dataframe_separates_multiple_expirations_and_spreads(self):
        df = pd.DataFrame(
            [
                {"group_name": "EOSE", "streamer_symbol": ".EOSE260116C4.5", "quantity": 1, "open_price": 1.5},
                {"group_name": "EOSE", "streamer_symbol": ".EOSE260116C7.5", "quantity": -1, "open_price": 0.68},
                {"group_name": "EOSE", "streamer_symbol": ".EOSE270115C3", "quantity": 1, "open_price": 2.32},
                {"group_name": "EOSE", "streamer_symbol": ".EOSE270115C10", "quantity": -1, "open_price": 0.97},
                {"group_name": "SPY", "streamer_symbol": ".SPY250718P555", "quantity": -1, "open_price": 16.64},
                {"group_name": "SPY", "streamer_symbol": ".SPY250718P570", "quantity": 1, "open_price": 3.65},
                {"group_name": "SPY", "streamer_symbol": ".SPY251128P580", "quantity": -1, "open_price": 23.24},
                {"group_name": "SPY", "streamer_symbol": ".SPY251128P585", "quantity": 1, "open_price": 24.83},
            ]
        )
        groups = build_groups_from_df(df, auto_pair=True)
        eose_ids = [g.group_id for g in groups if g.underlying == "EOSE"]
        spy_ids = [g.group_id for g in groups if g.underlying == "SPY"]
        self.assertEqual(eose_ids, ["EOSE 260116C 4.5/7.5", "EOSE 270115C 3/10"])
        self.assertEqual(spy_ids, ["SPY 250718P 555/570", "SPY 251128P 580/585"])


if __name__ == "__main__":
    unittest.main()
