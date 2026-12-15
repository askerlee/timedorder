"""List US Tiger option positions and schedule one-time closes."""

import argparse
import os
import sys
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from tigeropen.cli.client_factory import build_config
from tigeropen.common.consts import ComboType, Market, SecurityType
from tigeropen.common.util.order_utils import combo_order, contract_leg, market_order
from tigeropen.trade.trade_client import TradeClient


EASTERN = ZoneInfo("America/New_York")


def now_et():
	return datetime.now(EASTERN)


def option_positions(client, account):
	positions = client.get_positions(account=account, sec_type=SecurityType.OPT, market=Market.US)
	if positions is None:
		raise RuntimeError("Tiger did not return a position list.")
	return [position for position in positions if position.quantity != 0]


def matching_contract(left, right):
	if left.identifier and right.identifier:
		return left.identifier == right.identifier
	if left.contract_id and right.contract_id:
		return left.contract_id == right.contract_id
	return None


def sell_quantity(position, maximum=None):
	if position.quantity <= 0:
		raise ValueError("Only long positions can be closed with a sell order.")
	if position.salable_qty is None:
		raise ValueError("Tiger did not report the sellable quantity.")
	available = int(min(position.quantity, position.salable_qty))
	quantity = available if maximum is None else min(available, maximum)
	if quantity <= 0:
		raise ValueError("No whole contracts are available to sell.")
	return quantity


def session_times(day, minutes_before, close_override=None):
	import pandas_market_calendars as calendars

	calendar = calendars.get_calendar("CBOE_Equity_Options")
	schedule = calendar.schedule(start_date=day, end_date=day)
	if schedule.empty:
		raise ValueError(f"{day} is not a US equity-options trading day.")

	session = schedule.iloc[0]
	opens = session["market_open"].to_pydatetime().astimezone(EASTERN)
	closes = session["market_close"].to_pydatetime().astimezone(EASTERN)
	if close_override is not None:
		closes = datetime.combine(day, close_override, EASTERN)
	trigger = closes - timedelta(minutes=minutes_before)
	if not opens <= trigger < closes:
		raise ValueError("The trigger must be within the regular equity-options session.")
	return trigger, closes


def submit_close(client, account, contract, maximum, deadline):
	positions = [
		position for position in option_positions(client, account)
		if matching_contract(contract, position.contract)
	]
	if len(positions) != 1:
		raise RuntimeError("Expected one matching position at submission time.")

	working = client.get_open_orders(account=account, sec_type=SecurityType.OPT, market=Market.US)
	if working is None:
		raise RuntimeError("Tiger did not return the working-order list.")
	if any(order.contract is None or matching_contract(contract, order.contract) is not False
		   for order in working):
		raise RuntimeError("An existing option order matches this contract or could not be identified.")

	position = positions[0]
	quantity = sell_quantity(position, maximum)
	order = market_order(account, position.contract, "SELL", quantity, time_in_force="DAY")
	return quantity, place_once(client, order, deadline)


def place_once(client, order, deadline):
	if now_et() >= deadline:
		raise RuntimeError("Submission window expired during broker checks.")

	try:
		order_id = client.place_order(order)
	except Exception as exc:
		raise RuntimeError("Submission outcome unknown. Check Tiger before trying again.") from exc
	if order_id is None:
		raise RuntimeError("Tiger returned no order ID. Check Tiger before trying again.")
	return order_id


def position_by_identifier(positions, identifier):
	matches = [position for position in positions if position.contract.identifier == identifier]
	if len(matches) != 1:
		raise ValueError(f"Expected one active position for {identifier!r}.")
	return matches[0]


def option_key(contract):
	symbol = contract.symbol
	expiry = str(contract.expiry).replace("-", "")
	right = contract.put_call
	if not symbol or len(expiry) != 8 or right not in ("PUT", "CALL"):
		raise ValueError("Incomplete option contract details from Tiger.")
	datetime.strptime(expiry, "%Y%m%d")
	try:
		strike = Decimal(str(contract.strike))
	except InvalidOperation as exc:
		raise ValueError("Invalid option strike from Tiger.") from exc
	if not strike.is_finite() or strike <= 0:
		raise ValueError("Invalid option strike from Tiger.")
	return symbol, expiry, right, strike


def vertical_keys(positions, long_id, short_id, quantity, day):
	long = position_by_identifier(positions, long_id)
	short = position_by_identifier(positions, short_id)
	if sell_quantity(long, quantity) != quantity or short.quantity > -quantity:
		raise ValueError("Not enough contracts on both sides for the requested spread quantity.")
	long_key, short_key = option_key(long.contract), option_key(short.contract)
	if long_key[:3] != short_key[:3] or long_key[3] == short_key[3]:
		raise ValueError("A vertical requires the same symbol, expiry and option type, and different strikes.")
	for position, key in ((long, long_key), (short, short_key)):
		symbol, expiry, right, strike = key
		occ_strike = strike * 1000
		identifier = f"{symbol:<6}{expiry[2:]}{right[0]}{int(occ_strike):08d}"
		if (occ_strike != int(occ_strike) or position.contract.identifier != identifier
				or position.contract.multiplier not in (100, "100", "100.0")):
			raise ValueError("Spread closes require standard 100-share OCC contracts.")
	if datetime.strptime(long_key[1], "%Y%m%d").date() < day:
		raise ValueError("The spread has expired.")
	return long_key, short_key


def submit_vertical(client, account, args, keys, deadline):
	working = client.get_open_orders(account=account)
	if working is None:
		raise RuntimeError("Tiger did not return the working-order list.")
	for order in working:
		contract = order.contract
		legs = order.contract_legs
		if not legs and (contract is None or order.combo_type or contract.sec_type == "MLEG"):
			raise RuntimeError("A working order could not be identified. No spread order sent.")
		for leg in legs or [contract]:
			if leg.sec_type is None or (leg.sec_type == "OPT" and option_key(leg) in keys):
				raise RuntimeError("A working order overlaps this spread or could not be identified.")

	positions = option_positions(client, account)
	if vertical_keys(positions, args.long, args.short, args.quantity, deadline.date()) != keys:
		raise RuntimeError("Spread contracts changed after confirmation.")
	legs = [
		contract_leg(symbol, "OPT", expiry, str(strike), right, action, ratio=1)
		for (symbol, expiry, right, strike), action in zip(reversed(keys), ("BUY", "SELL"))
	]
	price = args.max_debit if args.max_debit is not None else -args.min_credit
	order = combo_order(account, legs, ComboType.VERTICAL.value, "BUY", args.quantity,
						order_type="LMT", limit_price=price)
	order.time_in_force = "DAY"
	order.outside_rth = False
	return place_once(client, order, deadline)


def positive_int(value):
	number = int(value)
	if number <= 0:
		raise argparse.ArgumentTypeError("must be a positive integer")
	return number


def positive_price(value):
	from math import isfinite

	price = float(value)
	if not isfinite(price) or price <= 0:
		raise argparse.ArgumentTypeError("use a finite positive net price")
	return price


def parse_close(value):
	try:
		return datetime.strptime(value, "%H:%M").time()
	except ValueError as exc:
		raise argparse.ArgumentTypeError("use HH:MM in US Eastern time") from exc


def parse_session_date(value):
	try:
		day = datetime.strptime(value, "%Y-%m-%d").date()
		if day.isoformat() != value:
			raise ValueError(value)
		return day
	except ValueError as exc:
		raise argparse.ArgumentTypeError("use YYYY-MM-DD in US Eastern time") from exc


def main():
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--config", default=os.environ.get("TIGER_CONFIG_PATH"),
						help="Tiger properties file or its directory (or TIGER_CONFIG_PATH)")
	commands = parser.add_subparsers(dest="command", required=True)
	commands.add_parser("list", help="show active US option positions")
	close = commands.add_parser("close", help="preview or arm timed market sells")
	close.add_argument("identifier", nargs="+", help="exact contract identifiers from list")
	close.add_argument("--quantity", type=positive_int, help="maximum contracts per position")
	spread = commands.add_parser("close-spread", help="preview or arm a 1:1 US vertical limit close")
	spread.add_argument("--long", required=True, help="exact identifier of the long leg from list")
	spread.add_argument("--short", required=True, help="exact identifier of the short leg from list")
	spread.add_argument("--quantity", type=positive_int, required=True, help="number of spreads to close")
	pricing = spread.add_mutually_exclusive_group(required=True)
	pricing.add_argument("--max-debit", type=positive_price, help="maximum net premium to pay")
	pricing.add_argument("--min-credit", type=positive_price, help="minimum net premium to receive")
	for command in (close, spread):
		command.add_argument("--date", type=parse_session_date, help="trading date, YYYY-MM-DD ET (default: today)")
		command.add_argument("--minutes-before-close", type=positive_int, default=1)
		command.add_argument("--close-time", type=parse_close, help="override session close, HH:MM ET")
		command.add_argument("--live", action="store_true", help="submit real orders after confirmation")
	args = parser.parse_args()

	try:
		config = build_config({"config_path": args.config})
		if not config.account:
			raise RuntimeError("No account found in Tiger configuration. Set it or pass --config.")
		client = TradeClient(config)
		positions = option_positions(client, config.account)
		if args.command == "list":
			for position in positions:
				contract = position.contract
				print(f"{contract.identifier or '(no identifier)'}  "
					  f"position={position.quantity}  sellable={position.salable_qty}")
			if not positions:
				print("No active US option positions.")
			return 0

		today = now_et().date()
		day = args.date or today
		if day < today:
			raise ValueError("The selected trading date is in the past in US Eastern time.")
		trigger, closes = session_times(day, args.minutes_before_close, args.close_time)
		print(f"Trigger: {trigger:%Y-%m-%d %H:%M:%S %Z}; session close: {closes:%H:%M %Z}.")
		planned = []
		keys = None
		confirmation = "SELL"
		if args.command == "close-spread":
			keys = vertical_keys(positions, args.long, args.short, args.quantity, trigger.date())
			limit = (f"max debit {args.max_debit}" if args.max_debit is not None
					 else f"min credit {args.min_credit}")
			print(f"Close {args.quantity} vertical spread(s), limit {limit} (DAY): "
				  f"BUY {args.short} / SELL {args.long}")
			confirmation = "CLOSE"
		else:
			for identifier in dict.fromkeys(args.identifier):
				position = position_by_identifier(positions, identifier)
				if day > today:
					expiry = option_key(position.contract)[1]
					if datetime.strptime(expiry, "%Y%m%d").date() < day:
						raise ValueError(f"{identifier!r} expires before the selected trading date.")
				quantity = sell_quantity(position, args.quantity)
				planned.append((position.contract, quantity))
				print(f"SELL up to {quantity} x {identifier} at market (DAY)")
		if now_et() >= trigger:
			raise ValueError("The selected trigger has already passed in US Eastern time.")
		if not args.live:
			print("Preview only. No orders submitted.")
			return 0

		if input(f"Type {confirmation} to arm the planned order(s): ") != confirmation:
			print("Not armed.")
			return 1
		if now_et() >= trigger:
			raise ValueError("The trigger passed before confirmation. No orders submitted.")
		print("Armed. Keep this process running and your computer awake. Ctrl+C cancels the wait.",
			  flush=True)
		while (seconds_left := trigger.timestamp() - now_et().timestamp()) > 0:
			time.sleep(min(seconds_left, 60))

		deadline = min(closes, trigger + timedelta(seconds=15))
		if now_et() >= deadline:
			raise RuntimeError("Submission window expired. No orders were sent.")
		if keys is not None:
			order_id = submit_vertical(client, config.account, args, keys, deadline)
			print(f"Submitted vertical close; Tiger order ID: {order_id}. Check Tiger for fill status.",
				  flush=True)
			return 0
		for contract, maximum in planned:
			if now_et() >= deadline:
				raise RuntimeError("Submission window expired. Remaining orders were not sent.")
			quantity, order_id = submit_close(client, config.account, contract, maximum, deadline)
			print(f"Submitted SELL {quantity} x {contract.identifier}; Tiger order ID: {order_id}. "
				  "Check Tiger for fill status.", flush=True)
		return 0
	except KeyboardInterrupt:
		print("Stopped. Check Tiger for any orders already sent.", file=sys.stderr)
		return 130
	except Exception as exc:
		print(f"Error: {exc}", file=sys.stderr)
		return 1


if __name__ == "__main__":
	raise SystemExit(main())
