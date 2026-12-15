import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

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