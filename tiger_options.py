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
from tigeropen.quote.quote_client import QuoteClient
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


def check_working_orders(client, account, keys):
	working = client.get_open_orders(account=account)
	if working is None:
		raise RuntimeError("Tiger did not return the working-order list.")
	for order in working:
		contract = order.contract
		legs = order.contract_legs
		if not legs and (contract is None or order.combo_type or contract.sec_type == "MLEG"):
			raise RuntimeError("A working order could not be identified.")
		for leg in legs or [contract]:
			if leg.sec_type is None or (leg.sec_type == "OPT" and option_key(leg) in keys):
				raise RuntimeError("A working order overlaps a planned close or could not be identified.")


def submit_vertical(client, account, args, keys, deadline):
	check_working_orders(client, account, keys)
	positions = option_positions(client, account)
	if vertical_keys(positions, args.long, args.short, args.quantity, deadline.date()) != keys:
		raise RuntimeError("Spread contracts changed after confirmation.")
	price = args.max_debit if args.max_debit is not None else -args.min_credit
	return place_once(client, vertical_order(account, keys, args.quantity, price), deadline)


def vertical_order(account, keys, quantity, price):
	legs = [
		contract_leg(symbol, "OPT", expiry, str(strike), right, action, ratio=1)
		for (symbol, expiry, right, strike), action in zip(reversed(keys), ("BUY", "SELL"))
	]
	order = combo_order(account, legs, ComboType.VERTICAL.value, "BUY", quantity,
						order_type="LMT", limit_price=price)
	order.time_in_force = "DAY"
	order.outside_rth = False
	return order


def close_all_plan(account, positions, args, day):
	by_id = {}
	snapshot = {}
	by_symbol = {}
	for position in positions:
		identifier = position.contract.identifier
		key = option_key(position.contract)
		quantity = int(position.quantity)
		if not identifier or identifier in by_id or quantity != position.quantity:
			raise ValueError("Close-all requires unique, identified whole-contract positions.")
		if datetime.strptime(key[1], "%Y%m%d").date() < day:
			raise ValueError(f"{identifier!r} expires before the selected trading date.")
		by_id[identifier] = position
		snapshot[identifier] = (key, quantity)
		by_symbol.setdefault(key[0], []).append(identifier)

	plan = []
	paired = set()
	for specs, sign in ((args.credit_spread, -1), (args.debit_spread, 1)):
		for long_id, short_id, premium in specs:
			if long_id in paired or short_id in paired:
				raise ValueError("Each spread leg can be specified only once in close-all.")
			long = position_by_identifier(positions, long_id)
			short = position_by_identifier(positions, short_id)
			quantity = int(long.quantity)
			if quantity <= 0 or short.quantity != -quantity:
				raise ValueError("Close-all spread legs must have equal, opposite quantities.")
			keys = vertical_keys(positions, long_id, short_id, quantity, day)
			try:
				price = positive_price(premium) * sign
			except (ValueError, argparse.ArgumentTypeError) as exc:
				raise ValueError("Use a finite positive spread premium.") from exc
			limit = f"min credit {abs(price):g}" if price < 0 else f"max debit {price:g}"
			plan.append((vertical_order(account, keys, quantity, price),
						 f"{quantity} vertical spread(s), {limit}: BUY {short_id} / SELL {long_id}"))
			paired.update((long_id, short_id))

	for identifiers in by_symbol.values():
		if len(identifiers) != 2 or paired.intersection(identifiers):
			continue
		long_id, short_id = sorted(identifiers, key=lambda identifier: -snapshot[identifier][1])
		long_key, quantity = snapshot[long_id]
		short_key, short_quantity = snapshot[short_id]
		if quantity <= 0 or short_quantity != -quantity or long_key[:3] != short_key[:3]:
			continue
		keys = vertical_keys(positions, long_id, short_id, quantity, day)
		plan.append((vertical_order(account, keys, quantity, None),
					 f"{quantity} detected vertical spread(s), quote-based limit at trigger: "
					 f"BUY {short_id} / SELL {long_id}"))
		paired.update((long_id, short_id))

	for identifier, position in by_id.items():
		if identifier in paired:
			continue
		key, quantity = snapshot[identifier]
		if any((snapshot[other][1] > 0) != (quantity > 0) for other in by_symbol[key[0]]):
			raise ValueError(f"Unpaired leg {identifier!r} on a symbol with both long and short options. "
						 "Specify its vertical or close the strategy separately.")
		action = "BUY" if quantity < 0 else "SELL"
		if quantity > 0 and sell_quantity(position) != quantity:
			raise ValueError(f"Not all contracts for {identifier!r} are sellable.")
		order = market_order(account, position.contract, action, abs(quantity), time_in_force="DAY")
		plan.append((order, f"{action} {abs(quantity)} x {identifier} at market"))
	return snapshot, plan


def uses_quote_limit(order):
	return order.combo_type == ComboType.VERTICAL.value and order.limit_price is None


def price_detected_spreads(plan, snapshot, quote_client):
	detected = [order for order, _ in plan if uses_quote_limit(order)]
	if not detected:
		return
	if quote_client is None:
		raise RuntimeError("Tiger option quotes are required for detected spreads.")
	identifiers = {key: identifier for identifier, (key, _) in snapshot.items()}
	pairs = [tuple(identifiers[option_key(leg)] for leg in order.contract_legs) for order in detected]
	quotes = quote_client.get_option_briefs(list(dict.fromkeys(leg for pair in pairs for leg in pair)),
										   market=Market.US)
	if quotes is None or not {"identifier", "bid_price", "ask_price", "mid_timestamp"} <= set(quotes.columns):
		raise RuntimeError("Tiger did not return usable option quotes.")
	quotes = quotes.assign(identifier=quotes["identifier"].str.replace(r"\s+", "", regex=True))
	now = now_et().timestamp()
	for order, pair in zip(detected, pairs):
		books = []
		for identifier in pair:
			rows = quotes[quotes["identifier"] == "".join(identifier.split())]
			if len(rows) != 1:
				raise RuntimeError(f"Expected one quote for {identifier!r}.")
			row = rows.iloc[0]
			try:
				bid, ask = (Decimal(str(row[field])) for field in ("bid_price", "ask_price"))
				age = now - float(row["mid_timestamp"]) / 1000
			except (ValueError, TypeError, InvalidOperation) as exc:
				raise RuntimeError(f"Invalid option quote for {identifier!r}.") from exc
			if not (-2 <= age <= 30 and bid.is_finite() and ask.is_finite() and 0 < bid <= ask):
				raise RuntimeError(f"Stale or unusable option quote for {identifier!r}.")
			books.append((bid, ask))
		price = books[0][1] - books[1][0]
		buy_leg, sell_leg = order.contract_legs
		buy_strike, sell_strike = Decimal(buy_leg.strike), Decimal(sell_leg.strike)
		width = abs(buy_strike - sell_strike)
		debit = buy_strike < sell_strike if buy_leg.put_call == "CALL" else buy_strike > sell_strike
		if not ((0 < price <= width) if debit else (-width <= price < 0)):
			raise RuntimeError("Quote-based net limit is outside the expected range for a detected vertical.")
		order.limit_price = float(price)


def submit_all(client, account, args, snapshot, deadline, quote_client=None):
	check_working_orders(client, account, {key for key, _ in snapshot.values()})
	positions = option_positions(client, account)
	current, plan = close_all_plan(account, positions, args, deadline.date())
	if current != snapshot:
		raise RuntimeError("Option positions changed after confirmation. No orders were sent.")
	price_detected_spreads(plan, snapshot, quote_client)
	for order, description in plan:
		order_id = place_once(client, order, deadline)
		limit = f"; signed net limit {order.limit_price:g}" if order.limit_price is not None else ""
		print(f"Submitted {description}{limit}; Tiger order ID: {order_id}. Check Tiger for fill status.", flush=True)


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
	close_all = commands.add_parser("close-all", help="preview or arm closes for all active US option positions")
	close_all.add_argument("--credit-spread", nargs=3, action="append", default=[],
						   metavar=("LONG_ID", "SHORT_ID", "MIN_CREDIT"), help="vertical with a minimum net credit")
	close_all.add_argument("--debit-spread", nargs=3, action="append", default=[],
						   metavar=("LONG_ID", "SHORT_ID", "MAX_DEBIT"), help="vertical with a maximum net debit")
	for command in (close, spread, close_all):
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
		if args.command == "close-all":
			snapshot, all_orders = close_all_plan(config.account, positions, args, day)
			if not all_orders:
				print("No active US option positions.")
				return 0
			for _, description in all_orders:
				print(f"{description} (DAY)")
			confirmation = "CLOSE ALL"
		elif args.command == "close-spread":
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
		quote_client = None
		if args.command == "close-all" and any(uses_quote_limit(order) for order, _ in all_orders):
			quote_client = QuoteClient(config)
		if now_et() >= trigger:
			raise ValueError("The trigger passed before confirmation. No orders submitted.")
		print("Armed. Keep this process running and your computer awake. Ctrl+C cancels the wait.",
			  flush=True)
		while (seconds_left := trigger.timestamp() - now_et().timestamp()) > 0:
			time.sleep(min(seconds_left, 60))

		deadline = min(closes, trigger + timedelta(seconds=15))
		if now_et() >= deadline:
			raise RuntimeError("Submission window expired. No orders were sent.")
		if args.command == "close-all":
			submit_all(client, config.account, args, snapshot, deadline, quote_client)
			return 0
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
