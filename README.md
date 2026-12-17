# Tiger option closes

Run `uv sync` to install dependencies. The script uses Tiger's CLI configuration
(`~/.tigeropen/tiger_openapi_config.properties` by default). To use another file
or directory, set `TIGER_CONFIG_PATH` or pass `--config PATH` before the command.

For signature authentication, use [the Tiger config template](tiger_openapi_config.properties.example)
to create a local `tiger_openapi_config.properties`. Enter your Tiger developer
ID, the trading account number you intend to use, and the single-line Base64
body of your PKCS#8 private key (no PEM headers or file path). The filled-in
file is ignored by Git. Keep it outside shared or synced folders where possible.

```powershell
.\.venv\Scripts\python.exe tiger_options.py --config "$HOME\.tigeropen\tiger_openapi_config.properties" list
```

```powershell
uv run python tiger_options.py list
uv run python tiger_options.py close "CONTRACT_IDENTIFIER" --minutes-before-close 1
uv run python tiger_options.py close "CONTRACT_IDENTIFIER" --minutes-before-close 1 --live
```

Use the exact identifier from `list`. Separate multiple quoted identifiers with
spaces to arm them together. `--quantity 2` caps each sell at two contracts;
without it, the script previews all sellable contracts in each selected long
position. Short positions are listed but cannot be closed with a sell.

Without `--live`, `close` prints a preview and exits. With `--live`, type `SELL`
to arm the script. Both close commands default to today in US Eastern time;
pass `--date YYYY-MM-DD` to select a future trading date. Keep the process
running and the computer awake until the trigger; this is a local timer, not
a broker-held scheduled order, and it does not survive process exit or reboot.
Ctrl+C stops the local timer but cannot cancel orders already submitted.

The default is the Cboe regular US equity-options session, including holidays
and early closes. For contracts with different hours (including some ETF and
index options), verify the contract's close for that date and pass
`--close-time HH:MM` in Eastern time. Run contracts with different close times
separately.

At the trigger, the script rechecks positions and working orders, caps each
sell at the confirmed quantity, and stops on the first error or if the
15-second submission window expires. A Tiger order ID confirms submission,
not execution. Market orders can slip, be rejected, or go unfilled. Check
Tiger before retrying an order with an uncertain outcome.

## Close a vertical spread

Use the exact long and short identifiers from `list`, including spaces:

```powershell
uv run python tiger_options.py close-spread --long "LONG_ID" --short "SHORT_ID" --quantity 1 --max-debit 0.35
```

This previews one native Tiger combo limit order: buy back the short leg and
sell the long leg, 1:1. Use `--max-debit` for the maximum net premium to pay or
`--min-credit` for the minimum net premium to receive. Enter either as a
positive quoted premium per share, not the total dollar amount. Tiger's
documented combo examples use limit orders; `close-spread` does not offer market
orders. A limit order may not fill before the close.

Add `--live` and type `CLOSE` to arm the order. The default trigger is one minute
before the regular equity-options close; use `--date` to arm in advance.
Only standard 1:1 US verticals are supported (same underlying, expiry, and
call/put type, different strikes). The script does not infer which positions
belong together. Verify the pairing in Tiger, especially when legs are shared
with other positions. Do not use the single-leg `close` to close a spread.

At the trigger, changed or insufficient positions and overlapping working
orders block submission. The script never falls back to separate leg orders.

## Close all US options

`close-all` previews the full set of open US option positions. It sells
standalone longs and buys back standalone shorts at market. If a symbol has
exactly two option positions forming a standard 1:1 vertical, the script pairs
them automatically and submits one combo. Preview shows the detected legs;
at the trigger, it sets the net limit from the short leg's ask minus the long
leg's bid. This requires usable Tiger option quotes with a midpoint timestamp
no older than 30 seconds; missing or unusable quotes block the batch.

For a fixed limit or to resolve ambiguous pairs, use
`--credit-spread LONG_ID SHORT_ID MIN_CREDIT` or
`--debit-spread LONG_ID SHORT_ID MAX_DEBIT`. Repeat these flags for multiple
spreads. Each pair must cover the full quantity of both legs. Unpaired mixed
positions or unsupported strategies block the batch rather than trade legs
separately. Review the detected legs before arming.

```powershell
uv run python tiger_options.py --config tiger_openapi_config.properties close-all
uv run python tiger_options.py --config tiger_openapi_config.properties close-all --date 2026-12-18
```

Add `--live` and type `CLOSE ALL` to arm. The same timing options apply; the
entire batch uses one session close. At the trigger, changed positions and
overlapping working orders block submission. Orders are sent sequentially,
so an error or the end of the submission window can leave only part of the
batch submitted. Check Tiger for fills and remaining positions before retrying.
