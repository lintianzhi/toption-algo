# Topion Algo - Automated Options Trading Strategy

An automated trading bot for implementing a Short Put options strategy on a configurable underlying (default: QQQ), utilizing IBKR (Interactive Brokers) via `ib_insync`.

## Features

- **Short Put Strategy**: Automatically sells Put options based on volatility levels (e.g. QQQ/VXN).
- **Configurable Symbol**: Easily switch underlying asset and volatility index in `config.yaml`.
- **Assignment Protection**: Automatically detects and sells assigned stock positions (Long Stock) immediately.
- **Dynamic Sizing**: Adjusts position size (contracts) based on Volatility tiers.
- **Risk Management**:
  - **Take Profit**: Closes position at 90% profit (and low residual value).
  - **Stop Loss**: Monitors Delta; forces exit if Delta > 0.85 (deep ITM).
  - **Capital Protection**: Configurable max cash usage.
- **Automated Rolling**:
  - Detects ITM positions (Price drops > 1% below Strike).
  - Searches for optimal Roll candidates up to 30 days out.
  - Prioritizes Net Credit (no debit rolls).
- **Smart Execution**:
  - **Market Hours Aware**: Syncs with IBKR liquid hours to handle holidays/early closes.
  - **Time Windows**: Restricts new entries to specific windows (e.g., 10:00-15:30) while maintaining full-day risk monitoring.

## Prerequisites

1. **Python 3.10+**
2. **Interactive Brokers Account** (Paper or Live)
3. **TWS (Trader Workstation) or IB Gateway** installed and running.
   - Enable API: `File -> Global Configuration -> API -> Settings`
   - Check "Enable ActiveX and Socket Clients"
   - Uncheck "Read-Only API"
   - Note the **Socket Port** (Default: 7497 for Paper, 7496 for Live).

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
account:
  id: "U1234567"       # Your IBKR Account ID
  max_cash_usage: 0.8  # Max 80% capital deployment

symbol:
  underlying: "QQQ"    # Underlying Asset (e.g. SPY, IWM)
  volatility_index: "VXN" # Corresponding Volatility Index (e.g. VIX, RVX)
  exchange: "SMART"
  currency: "USD"

strategy:
  timezone: "America/New_York"
  schedule:
    entry_window: 
      start: "10:00"   # Start looking for new trades
      end: "15:30"     # Stop opening new trades
  entry:
    dte: 4             # Target Days to Expiration
    tiers:             # Volatility-based sizing
      - { vxn_min: 0, vxn_max: 20.37, qty: 2, otm_pct: 0.00 }
      - { vxn_min: 20.37, vxn_max: 22.7, qty: 2, otm_pct: -0.01 }
      # ...
  roll:
    trigger_itm_pct: 0.01 # Roll if price drops > 1% below strike
    max_days_out: 30      # Look up to 30 days out for a roll
    target_credit: 0.0    # Must receive credit (Net Premium >= 0)
```

## Running the Bot

1. Ensure TWS/Gateway is running and logged in.
2. Start the bot:
   ```bash
   python main.py
   ```

The bot will:
1. Connect to IBKR.
2. Fetch market hours for the day.
3. Enter a loop to monitor Underlying price, Volatility Index, and your positions.
4. Execute trades automatically based on signals.

## Project Structure

- `src/strategy/signal.py`: Core logic for Entry/Exit signals.
- `src/strategy/roll_finder.py`: Logic to find the best contract to roll into.
- `src/utils/time_utils.py`: Handles market hours, timezones, and holidays.
- `src/execution/order_executor.py`: Wrapper for placing orders.

## Safety & Risk

- **Paper Trading First**: ALWAYS test on a Paper Trading account (Port 7497) before going live.
- **Monitor Logs**: Check console output or logs for warnings.
- **Manual Intervention**: You can always manage orders/positions manually in TWS; the bot syncs state on every cycle.

## License

Private / Proprietary.
