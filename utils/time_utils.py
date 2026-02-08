import pytz
from datetime import datetime, time, timedelta
import logging

class MarketClock:
    def __init__(self, config):
        self.config = config
        self.logger = logging.getLogger(__name__)
        # Default to US/Eastern for US Markets
        self.timezone_str = config.get('strategy', {}).get('timezone', 'America/New_York')
        self.tz = pytz.timezone(self.timezone_str)
        self.market_close_time = None # Will be updated dynamically from IBKR
        self.market_open_time = None
        
        # Parse schedule from config
        schedule = config.get('strategy', {}).get('schedule', {})
        self.entry_start = self._parse_time(schedule.get('entry_window', {}).get('start', '10:00'))
        self.entry_end = self._parse_time(schedule.get('entry_window', {}).get('end', '15:30'))
        self.close_start = self._parse_time(schedule.get('close_window', {}).get('start', '09:30'))
        self.close_end = self._parse_time(schedule.get('close_window', {}).get('end', '15:55'))

    def _parse_time(self, time_str):
        """Parse HH:MM string to time object."""
        try:
            return datetime.strptime(time_str, "%H:%M").time()
        except ValueError:
            self.logger.error(f"Invalid time format in config: {time_str}. Using default.")
            return time(10, 0)

    def get_current_time(self):
        """Returns current time in market timezone."""
        return datetime.now(self.tz)

    async def update_market_hours(self, connector, contract):
        """
        Fetch today's trading hours from IBKR contract details.
        This handles holidays and early closes (e.g., Christmas Eve).
        """
        try:
            details = await connector.ib.reqContractDetailsAsync(contract)
            if not details:
                self.logger.warning("Could not fetch contract details for market hours.")
                return

            # liquidHours format example: '20231225:CLOSED;20231226:0930-1600'
            liquid_hours = details[0].liquidHours
            today_str = self.get_current_time().strftime('%Y%m%d')
            
            # Find today's segment
            today_segment = None
            for segment in liquid_hours.split(';'):
                if segment.startswith(today_str):
                    today_segment = segment
                    break
            
            if not today_segment:
                self.logger.warning(f"No trading hours found for today ({today_str}). Market likely closed.")
                self.market_open_time = None
                self.market_close_time = None
                return

            if 'CLOSED' in today_segment:
                self.logger.info(f"Market is CLOSED today ({today_str}).")
                self.market_open_time = None
                self.market_close_time = None
                return

            # Parse 'YYYYMMDD:HHMM-HHMM' -> '0930-1600'
            times = today_segment.split(':')[1]
            start_str, end_str = times.split('-')
            
            # Convert to time objects
            self.market_open_time = datetime.strptime(start_str, "%H%M").time()
            self.market_close_time = datetime.strptime(end_str, "%H%M").time()
            
            self.logger.info(f"Market Hours for {today_str}: Open {self.market_open_time}, Close {self.market_close_time} ({self.timezone_str})")

        except Exception as e:
            self.logger.error(f"Error fetching market hours: {e}")

    def is_market_open(self):
        """Check if market is currently open based on IBKR hours."""
        if not self.market_open_time or not self.market_close_time:
            return False
        
        now = self.get_current_time().time()
        return self.market_open_time <= now <= self.market_close_time

    def can_trade_entry(self):
        """Check if we are within the configured entry window."""
        if not self.is_market_open():
            return False
            
        now = self.get_current_time().time()
        # Handle early close logic: 
        # If market closes early (e.g. 13:00), we should stop entry earlier too.
        # But config entry_end might be 15:30. We take the min.
        
        effective_end = self.entry_end
        if self.market_close_time and self.market_close_time < self.entry_end:
            # Shift back entry end by same margin? Or just stop at close?
            # Safer to stop 30 mins before actual close.
            # Convert to datetime for math
            today = datetime.now().date()
            dt_close = datetime.combine(today, self.market_close_time)
            dt_effective = dt_close - timedelta(minutes=30)
            effective_end = dt_effective.time()
            
        return self.entry_start <= now <= effective_end

    def can_manage_positions(self):
        """Check if we are within the window to manage (close/roll) positions."""
        if not self.is_market_open():
            return False
        
        now = self.get_current_time().time()
        return self.close_start <= now <= self.close_end
