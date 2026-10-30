# Topion Algo - Automated Options Trading Strategy

An automated trading bot for implementing a Short Put options strategy on a configurable underlying (default: QQQ), utilizing IBKR (Interactive Brokers) via `ib_insync`.

## Features

### Market data lifecycle

All streaming quotes share a connection-scoped subscription manager. The underlying
and volatility index stay subscribed; position monitoring retains held options.
Telegram queries, executions and roll searches borrow subscriptions and release
them on completion or exceptions. Roll scanning retains only the closing leg and
one candidate at a time. The default active-subscription limit is 80.

This caches subscriptions, **not daily prices or daily percentage changes**.
Bid, ask, last and model Greeks expire independently after 60 seconds without a
corresponding update. Previous close is accepted only when received on the current
New York calendar date. A later request renews expired/day-old subscriptions;
disconnects and TWS connectivity-loss events invalidate old quotes.

Missing quotes skip automated price-dependent actions: stock sales no longer use
previous close, and rolls no longer submit static fallback prices. Incomplete roll
quotes leave the old position unchanged instead of forcing a close. Missing quotes
can therefore delay protective actions as well as entries. Explicit manual flatten
remains a market-order command. Paper-account delayed data remains supported;
the 60-second limit measures receipt freshness, not exchange-time latency.

### Strategy and controls

- **Short Put Strategy**: Automatically sells Put options based on volatility levels (e.g. QQQ/VXN).
- **Configurable Symbol**: Easily switch underlying asset and volatility index in `config.yaml`.
- **Assignment Protection**:
  - Automatically detects assigned stock positions (Long Stock).
  - Executes immediate auto-sell logic, supporting **Pre-Market & Post-Market** execution.
- **Dynamic Sizing**: Adjusts position size (contracts) based on Volatility tiers.
- **Telegram Integration**:
  - **Notifications**: Real-time position updates, connection alerts, and daily summaries.
  - **Alerts**: Urgent notifications for Assignment, Risk Triggers, or Disconnections.
  - **Remote Control**:
    - `/health`: Check system & connection status.
    - `/positions`: View live positions.
    - `/stop` / `/resume`: Emergency kill-switch for trading logic.
- **Risk Management**:
  - **Take Profit**: Closes position at 90% profit.
  - **Stop Loss**: Monitors Delta; forces exit if Delta > 0.85 (deep ITM).
  - **Time Exit**: Forces close for 0DTE options 15 mins before market close (robust against disconnects).
- **Automated Rolling**:
  - Detects ITM positions (Price drops > 1% below Strike).
  - Searches for optimal Roll candidates up to 30 days out (Net Credit prioritized).
- **Smart Execution**:
  - **Passive-to-Aggressive Chasing**: Starts at mid-price and walks towards limit to ensure fills.
  - **Market Hours Aware**: Syncs with IBKR liquid hours; handles holidays/early closes dynamically.

## Prerequisites

1. **Python 3.10+**
2. **Interactive Brokers Account** (Paper or Live)
3. **TWS (Trader Workstation) or IB Gateway** installed and running.
   - Enable API: `File -> Global Configuration -> API -> Settings`
   - Check "Enable ActiveX and Socket Clients"
   - Uncheck "Read-Only API"
   - Note the **Socket Port** (Default: 7497 for Paper, 7496 for Live).
4. **Telegram Bot Token** (Optional but recommended). Keep tokens in
   environment variables, never in tracked YAML files.

## Installation

1. Clone the repository:
   ```bash
   git clone <repo_url>
   cd topion-algo
   ```

2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

## Configuration

Edit `config/config.yaml` to match your trading preferences.

### Key Settings

```yaml
# Strategy Settings
strategy:
  timezone: "America/New_York"
  schedule:
    entry_window: 
      start_offset_minutes: 30 # Start 30 mins after Open
      end_offset_minutes: 30   # Stop 30 mins before Close
  entry:
    dte: 3             # Target Days to Expiration
    tiers:             # Volatility-based sizing
      - { vxn_min: 0, vxn_max: 20.37, qty: 2, otm_pct: 0.00 }
      # ...
```

For direct Python execution, provide Telegram credentials and authorized user
IDs through environment variables:

```bash
export TOPTION_TELEGRAM_TOKEN="YOUR_MAIN_BOT_TOKEN"
export TOPTION_CONFIG_BOT_TOKEN="YOUR_CONFIG_BOT_TOKEN"
export TOPTION_TELEGRAM_ALLOWED_USERS="12345678,87654321"
export TOPTION_ACCOUNT_ID=""  # Empty is allowed for paper/test environments
export TOPTION_IBKR_PORT="7497"  # Paper: 7497/4002; live: 7496/4001
```

When using `manage.sh`, store these environment-specific variables in the private local file
`.tokens.env`. The script loads and exports this file automatically before
starting either bot. This file is ignored by Git and should be readable only by
the local user.

## Running the Bot

Market-price reads default to `allow_previous_close=False`, including the
underlying and VXN. If no usable quote arrives before timeout, the read returns
0 and the strategy skips that cycle. This disables previous-close fallback;
it does not add quote-age validation or disable delayed data.

Ordinary entry supports `strategy.entry.rise_reduction.enabled` and a `rules`
list of `{rise_pct, reduce_qty}`. Thresholds are percentage points relative to
the previous close (0.5 means +0.5%). The highest reached threshold applies:
+0.5/+1/+1.5/+2% reduce the VXN target by 1/2/3/4 contracts respectively.
The available quantity is `max(0, VXN target - reduction - stock lots - short puts
- pending put sells)`. Falling back below a threshold restores capacity
immediately; there is no daily high-water mark or forced liquidation.
Missing current price/previous close skips ordinary entry while enabled.
Dip Sell rules are unaffected. Pending combo orders temporarily defer ordinary
entry to avoid counting incomplete rolls incorrectly. Config Bot has an
上涨扣减 Entry menu; legacy configs omit/disable this feature until enabled.

`strategy.assignment.hold_instead_of_roll_itm_pct` (default `0.02`) exempts
deep ITM short puts within `always_roll_within_dte` from forced rolling, up to
the remaining assignment capacity (`max_held_stock_lots` minus held stock lots).
ITM is `(strike - spot) / strike`; equality qualifies. Earlier expirations get
capacity first, shared with distant positions. Excess quantities still roll.
This exemption only affects forced rolls: 0DTE exits and independently enabled
stop-loss/take-profit rules remain active. It does not automatically sell calls.

Dip-sell entries use the current volatility tier's `entry.tiers[].otm_pct`
for the short-put strike; dip rules only set the drop trigger, quantity,
`max_pos`, and DTE. Protective long puts retain their separate protection OTM.
The effective dip position cap is
`max(0, min(rule.max_pos, tier.max_dip_sell_qty) - held_stock_lots)`.
Existing short puts and pending sells count toward that cap. This is a total
position limit for dip entries, not an additional order quantity or the normal
entry target `qty`. The initial tier caps are 16; customize them per tier in
Config Bot. Older configs without this field retain their rule limits.

1. Ensure TWS/Gateway is running and logged in.
2. Start the bot:
   ```bash
   python main.py
   ```

The bot will:
1. Connect to IBKR.
2. Initialize the Telegram Bot (if configured).
3. Fetch market hours for the day.
4. Enter a loop to monitor Underlying price, Volatility Index, and your positions.
5. Execute trades automatically based on signals.

## Project Structure

- `main.py`: Main entry point and supervisor loop.
- `strategy/signal.py`: Core logic for Entry/Exit signals.
- `strategy/roll_finder.py`: Logic to find the best contract to roll into.
- `execution/order_executor.py`: Smart order placement with chasing logic.
- `utils/telegram_bot.py`: Telegram interaction handler.
- `utils/time_utils.py`: Market hours and timezone management.

## Safety & Risk

- **Paper Trading First**: ALWAYS test on a Paper Trading account (Port 7497) before going live.
- **Monitor Logs**: Check console output or logs for warnings.
- **Manual Intervention**: You can always manage orders/positions manually in TWS; the bot syncs state on every cycle.

## License

Private / Proprietary.
