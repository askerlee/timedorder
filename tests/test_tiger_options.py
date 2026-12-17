import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd
from tigeropen.trade.domain.contract import Contract

import tiger_options as app


def position(strike, quantity):
	contract = Contract(symbol="AAPL", sec_type="OPT", currency="USD", expiry="20301220",
						strike=strike, put_call="CALL", multiplier=100,
						identifier=f"AAPL  301220C{strike * 1000:08d}")
	return SimpleNamespace(contract=contract, quantity=quantity, salable_qty=max(0, quantity))


class VerticalCloseTests(unittest.TestCase):
	def setUp(self):
		self.long = position(200, 2)
		self.short = position(210, -2)
		self.positions = [self.long, self.short]
		self.args = SimpleNamespace(long=self.long.contract.identifier, short=self.short.contract.identifier,
									quantity=2, max_debit=None, min_credit=0.35)
		self.trigger = datetime(2030, 12, 20, 15, 59, tzinfo=app.EASTERN)
		self.deadline = self.trigger + timedelta(seconds=15)
		self.keys = app.vertical_keys(self.positions, self.args.long, self.args.short, 2, self.trigger.date())
		self.client = Mock()
		self.client.get_open_orders.return_value = []
		self.client.get_positions.return_value = self.positions
		self.client.place_order.return_value = 42

	def submit(self):
		with patch.object(app, "now_et", return_value=self.trigger):
			return app.submit_vertical(self.client, "paper", self.args, self.keys, self.deadline)

	def test_native_order_encodes_both_legs_and_signed_limit(self):
		for debit, credit, price in ((None, 0.35, -0.35), (0.50, None, 0.50)):
			with self.subTest(price=price):
				self.client.place_order.reset_mock()
				self.args.max_debit, self.args.min_credit = debit, credit
				self.assertEqual(self.submit(), 42)
				self.client.place_order.assert_called_once()
				order = self.client.place_order.call_args.args[0]
				self.assertEqual((order.combo_type, order.action, order.order_type, order.quantity,
								  order.limit_price, order.time_in_force, order.outside_rth),
								 ("VERTICAL", "BUY", "LMT", 2, price, "DAY", False))
				self.assertEqual([(leg.action, leg.strike, leg.ratio) for leg in order.contract_legs],
								 [("BUY", "210", 1), ("SELL", "200", 1)])

	def test_overlapping_single_or_combo_order_blocks_submission(self):
		leg = app.contract_leg("AAPL", "OPT", "20301220", "210.00", "CALL", "BUY")
		orders = (
			SimpleNamespace(contract=self.long.contract, contract_legs=None, combo_type=None),
			SimpleNamespace(contract=None, contract_legs=[leg], combo_type="VERTICAL"),
		)
		for order in orders:
			with self.subTest(combo=order.combo_type):
				self.client.get_open_orders.return_value = [order]
				with self.assertRaisesRegex(RuntimeError, "overlaps"):
					self.submit()
				self.client.place_order.assert_not_called()

	def test_changed_short_position_blocks_submission(self):
		self.short.quantity = -1
		with self.assertRaisesRegex(ValueError, "Not enough contracts"):
			self.submit()
		self.client.place_order.assert_not_called()

	def test_expired_submission_window_blocks_submission(self):
		self.deadline = self.trigger
		with self.assertRaisesRegex(RuntimeError, "Submission window expired"):
			self.submit()
		self.client.place_order.assert_not_called()

	def run_scheduled(self, day, wake_at=None):
		argv = ["tiger_options.py", "close-spread", "--long", self.args.long, "--short", self.args.short,
				"--quantity", "2", "--min-credit", "0.35", "--date", day]
		if wake_at is not None:
			argv.append("--live")
		clock = Mock(return_value=self.trigger - timedelta(days=2))
		output = StringIO()
		with (patch("sys.argv", argv), patch.object(app, "build_config", return_value=SimpleNamespace(account="paper")),
			  patch.object(app, "TradeClient", return_value=self.client), patch.object(app, "now_et", clock),
			  patch("builtins.input", return_value="CLOSE"),
			  patch.object(app.time, "sleep", side_effect=lambda seconds: setattr(clock, "return_value", wake_at)),
			  redirect_stdout(output), redirect_stderr(output)):
			result = app.main()
		return result, output.getvalue()

	def test_future_preview_uses_selected_session_without_submitting(self):
		result, output = self.run_scheduled("2030-12-20")
		self.assertEqual(result, 0, output)
		self.assertIn("2030-12-20 15:59:00 EST", output)
		self.client.place_order.assert_not_called()

	def test_future_live_submits_once_at_trigger(self):
		result, output = self.run_scheduled("2030-12-20", wake_at=self.trigger)
		self.assertEqual(result, 0, output)
		self.client.place_order.assert_called_once()

	def test_future_live_skips_missed_window(self):
		result, output = self.run_scheduled("2030-12-20", wake_at=self.deadline)
		self.assertEqual(result, 1)
		self.assertIn("Submission window expired", output)
		self.client.get_open_orders.assert_not_called()
		self.client.place_order.assert_not_called()

	def test_future_spread_rejects_session_after_expiry(self):
		result, output = self.run_scheduled("2030-12-23")
		self.assertEqual(result, 1)
		self.assertIn("The spread has expired", output)
		self.client.place_order.assert_not_called()


class CloseAllTests(unittest.TestCase):
	def setUp(self):
		self.long = position(200, 2)
		self.short = position(210, -2)
		self.standalone = position(220, -1)
		self.standalone.contract.symbol = "MSFT"
		self.standalone.contract.identifier = "MSFT  301220C00220000"
		self.positions = [self.long, self.short, self.standalone]
		self.deadline = datetime(2030, 12, 20, 15, 59, 15, tzinfo=app.EASTERN)
		self.args = SimpleNamespace(credit_spread=[(self.long.contract.identifier,
									self.short.contract.identifier, "0.35")], debit_spread=[])
		self.client = Mock()
		self.client.get_positions.return_value = self.positions
		self.client.get_open_orders.return_value = []
		self.client.place_order.side_effect = [41, 42]

	def plan(self):
		return app.close_all_plan("paper", self.positions, self.args, self.deadline.date())

	def submit(self, snapshot, quote_client=None):
		with patch.object(app, "now_et", return_value=self.deadline - timedelta(seconds=1)), redirect_stdout(StringIO()):
			app.submit_all(self.client, "paper", self.args, snapshot, self.deadline, quote_client)

	def option_quotes(self, age):
		timestamp = int((self.deadline - timedelta(seconds=1 + age)).timestamp() * 1000)
		client = Mock()
		client.get_option_briefs.return_value = pd.DataFrame([
			{"identifier": self.short.contract.identifier, "bid_price": 1.0, "ask_price": 1.2,
			 "mid_timestamp": timestamp},
			{"identifier": self.long.contract.identifier, "bid_price": 2.0, "ask_price": 2.2,
			 "mid_timestamp": timestamp},
		])
		return client

	def test_detected_vertical_uses_fresh_quotes_to_price_one_combo(self):
		self.args.credit_spread.clear()
		snapshot, plan = self.plan()
		self.assertIn("detected vertical", plan[0][1])
		self.assertIsNone(plan[0][0].limit_price)
		quotes = self.option_quotes(age=1)
		self.submit(snapshot, quotes)
		quotes.get_option_briefs.assert_called_once()
		combo, standalone = [call.args[0] for call in self.client.place_order.call_args_list]
		self.assertEqual((combo.combo_type, combo.limit_price), ("VERTICAL", -0.8))
		self.assertEqual([leg.action for leg in combo.contract_legs], ["BUY", "SELL"])
		self.assertEqual(standalone.action, "BUY")

	def test_stale_detected_spread_quote_blocks_entire_batch(self):
		self.args.credit_spread.clear()
		snapshot, _ = self.plan()
		with self.assertRaisesRegex(RuntimeError, "Stale or unusable"):
			self.submit(snapshot, self.option_quotes(age=31))
		self.client.place_order.assert_not_called()

	def test_explicit_vertical_and_standalone_short(self):
		snapshot, _ = self.plan()
		self.submit(snapshot)
		combo, standalone = [call.args[0] for call in self.client.place_order.call_args_list]
		self.assertEqual((combo.combo_type, combo.quantity, combo.limit_price), ("VERTICAL", 2, -0.35))
		self.assertEqual((standalone.action, standalone.quantity, standalone.order_type), ("BUY", 1, "MKT"))

	def test_unpaired_mixed_positions_are_rejected(self):
		self.args.credit_spread.clear()
		self.positions.append(position(225, -2))
		with self.assertRaisesRegex(ValueError, "Unpaired leg"):
			self.plan()

	def test_changed_portfolio_blocks_entire_batch(self):
		snapshot, _ = self.plan()
		self.standalone.quantity = -2
		with self.assertRaisesRegex(RuntimeError, "positions changed"):
			self.submit(snapshot)
		self.client.place_order.assert_not_called()

	def test_working_order_blocks_entire_batch(self):
		snapshot, _ = self.plan()
		self.client.get_open_orders.return_value = [SimpleNamespace(
			contract=self.standalone.contract, contract_legs=None, combo_type=None)]
		with self.assertRaisesRegex(RuntimeError, "overlaps"):
			self.submit(snapshot)
		self.client.place_order.assert_not_called()