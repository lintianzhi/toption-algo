# Topion Algo - Automated Options Trading Strategy

An automated trading bot for implementing a Short Put options strategy on a configurable underlying (default: QQQ), utilizing IBKR (Interactive Brokers) via `ib_insync`.

## Features

### Market data lifecycle

### Extended-hours take profit

`strategy.close.take_profit.outside_rth: true` enables a separate close-only
path outside the underlying's regular market hours. It does not require spot
or VXN quotes. Only existing strategy short puts are eligible; protective long
puts are left unchanged. Each option must be inside its IBKR `tradingHours`
session, and its fresh ask must satisfy BOTH the configured minimum profit
percentage and the strict maximum buyback price. A DAY limit BUY is submitted
at that ask with `outsideRth=True`, without chasing. Pending orders/combos and
fresh holdings are checked before submission to avoid duplicate closing orders.

The outside-hours branch never runs entries, rolls, stop losses, time exits or
automatic stock sales. Manual commands are unchanged. `/stop` also pauses this
branch. Broker permissions, routing and actual extended-hours liquidity still
determine acceptance/fills; enabling the flag cannot make an unsupported option
tradable. Unknown sessions or missing quotes cause a skip. Submitted orders may
remain pending until filled, cancelled or expired; a submission log is not proof
of a fill. Validate in paper trading before deployment.

### Subscription management

During a roll episode, attempts are tracked per account and held contract.
Pending cancellation blocks another roll or forced close. A broker-confirmed
cancelled candidate is skipped in subsequent scans, even when the cancellation
arrives after the chasing timeout. After partial fills the bot also waits for
the old short position to reflect the fill before recalculating quantity. An
unresolved broker status means wait, not assume cancellation. Retry state is
in memory across strategy cycles/sessions, not across process restarts.

If an exhausted roll search triggers a forced close, the bot remembers the
account, contract and quantity to buy back across strategy cycles. A cancelled
attempt does not send those contracts back into roll selection. Each retry
checks the previous order's terminal status, fills, broker open orders and
fresh short holdings. It will not pay above the first valid ask of this forced
close; an out-of-range or unavailable quote leaves the intent waiting. Regular
session/cutoff guards still apply. Incomplete roll data alone does not trigger
this mode. Intents survive session reconnects in the same process, not a full
bot restart; reconcile outstanding orders/positions before restarting.

Assignment stock sales reuse the QQQ ISLAND quote subscription while submitting
the order through SMART. `strategy.execution.stock_quote_timeout_seconds`
(default 10) bounds the wait for a fresh last/bid price after subscription.
Missing quotes leave the stock unsold and are logged as NOT SUBMITTED, not as
a zero-price sale. Submitted-order audit records do not imply a fill.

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

### Unified SP capacity

Ordinary and dip entries now use one target:
`max(0, min(VXN base + dip increment - rise reduction, tier.max_sp_qty))`.
Available new contracts subtract held short puts, remaining pending put sells,
and assigned long stock shares / 100, rounded down to whole option contracts.
Protective long puts do not consume SP capacity. Pending combos defer all entries.

`entry.dip_increase.rules` holds `{drop_pct, increase_qty}` thresholds.
The initial drops 0.3/0.4/0.5/0.6/0.7/1/2/3% grant 1/1/2/2/3/3/4/4 extra
slots. Only the highest reached threshold applies; increments never accumulate.
`entry.dip_increase.enabled` controls this feature. Existing rise reduction remains
0.5/1/1.5/2% → minus 1/2/3/4 slots. Both use current change versus previous close.

Remove the entire old `dip_sell_put` block and rename tier
`max_dip_sell_qty` to `max_sp_qty`. Both ordinary and dip entries use
`entry.dte`. Deploy the updated configuration together with the code.

There is a single opening path per loop. One order fills the entire available
capacity; there is no per-order quantity limit or daily per-tier trigger state.
Partially filled orders still reserve their remaining quantity, so later loops
cannot submit that reserved quantity again. Falling targets do not
force liquidation; rising targets can restore capacity. Fresh positions, orders,
market data, execution mode and DTE are checked again before submission.
Ordinary entry retains its entry window; dip entry retains the position-management
window. Strike OTM, protection, close and roll policies are unchanged.
Missing daily-change data prevents entries when either adjustment is enabled.

Config Bot exposes a 下跌增加额度 menu (switch and thresholds), plus the
VXN tier's final total cap.

`strategy.assignment.hold_instead_of_roll_itm_pct` (default `0.02`) exempts
deep ITM short puts within `always_roll_within_dte` from forced rolling, up to
the remaining assignment capacity (`max_held_stock_lots` minus held stock lots).
ITM is `(strike - spot) / strike`; equality qualifies. Earlier expirations get
capacity first, shared with distant positions. Excess quantities still roll.
This exemption only affects forced rolls: 0DTE exits and independently enabled
stop-loss/take-profit rules remain active. It does not automatically sell calls.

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
