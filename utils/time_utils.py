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
        
        self.market_open_time = None
        self.market_close_time = None
        
        # Parse schedule offsets from config
        schedule = config.get('strategy', {}).get('schedule', {})
        self.entry_start_offset = schedule.get('entry_window', {}).get('start_offset_minutes', 30)
        self.entry_end_offset = schedule.get('entry_window', {}).get('end_offset_minutes', 30)
        self.close_start_offset = schedule.get('close_window', {}).get('start_offset_minutes', 0)
        self.close_end_offset = schedule.get('close_window', {}).get('end_offset_minutes', 5)
        
        # Calculated dynamic windows (updated daily)
        self.entry_window_start = None
        self.entry_window_end = None
        self.close_window_start = None
        self.close_window_end = None

    def get_current_time(self):
        """Returns current time in market timezone."""
        return datetime.now(self.tz)

    async def update_market_hours(self, connector, contract):
        """
        Fetch today's trading hours from IBKR contract details.
        Calculates dynamic trading windows based on offsets.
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
                self._reset_hours()
                return

            if 'CLOSED' in today_segment:
                self.logger.info(f"Market is CLOSED today ({today_str}).")
                self._reset_hours()
                return

            # Parse 'YYYYMMDD:HHMM-HHMM' or similar. 
            # Note: IBKR format can vary (e.g. sometimes has multiple segments or trailing info).
            # The split ':' gives us 'HHMM-HHMM' but sometimes it might contain more data if format changes.
            # Example today_segment: '20250209:0930-1600' or '20250209:CLOSED'
            
            times_part = today_segment.split(':')[1]
            # Handle potential comma separated sessions (e.g. 0930-1200,1300-1600) - Taking the overall range
            if ',' in times_part:
                # e.g. "0930-1200,1230-1600"
                sessions = times_part.split(',')
                start_str = sessions[0].split('-')[0]
                end_str = sessions[-1].split('-')[1]
            else:
                start_str, end_str = times_part.split('-')
            
            # Use specific parsing to ignore potential trailing garbage if format is weird
            # "unconverted data remains" usually means the string was longer than format
            # e.g. "1600" vs "16000209" ?? 
            # Actually, `liquidHours` is reliable, but let's be safer: take first 4 chars.
            start_str = start_str[:4]
            end_str = end_str[:4]
            
            # Convert to time objects
            self.market_open_time = datetime.strptime(start_str, "%H%M").time()
            self.market_close_time = datetime.strptime(end_str, "%H%M").time()
            
            self._calculate_windows()
            
            # Print confirmed hours to console/log
            self.logger.info(f"=== MARKET HOURS CONFIRMED ({today_str}) ===")
            self.logger.info(f"Market Open : {self.market_open_time}")
            self.logger.info(f"Market Close: {self.market_close_time}")
            self.logger.info(f"Entry Window: {self.entry_window_start} -> {self.entry_window_end}")
            self.logger.info(f"Close Window: {self.close_window_start} -> {self.close_window_end}")
            self.logger.info("=========================================")

        except Exception as e:
            self.logger.error(f"Error fetching market hours: {e}")
            self._reset_hours()

    def _reset_hours(self):
        self.market_open_time = None
        self.market_close_time = None
        self.entry_window_start = None
        self.entry_window_end = None
        self.close_window_start = None
        self.close_window_end = None

    def _calculate_windows(self):
        """Calculate effective start/end times based on offsets."""
        if not self.market_open_time or not self.market_close_time:
            return

        today = datetime.now().date()
        dt_open = datetime.combine(today, self.market_open_time)
        dt_close = datetime.combine(today, self.market_close_time)
        
        # Calculate Entry Window
        self.entry_window_start = (dt_open + timedelta(minutes=self.entry_start_offset)).time()
        self.entry_window_end = (dt_close - timedelta(minutes=self.entry_end_offset)).time()
        
        # Calculate Close/Manage Window
        self.close_window_start = (dt_open + timedelta(minutes=self.close_start_offset)).time()
        self.close_window_end = (dt_close - timedelta(minutes=self.close_end_offset)).time()

    def is_market_open(self):
        """Check if market is currently open based on IBKR hours."""
        if not self.market_open_time or not self.market_close_time:
            return False
        
        now = self.get_current_time().time()
        return self.market_open_time <= now <= self.market_close_time

    def can_trade_entry(self):
        """Check if we are within the calculated entry window."""
        if not self.is_market_open() or not self.entry_window_start or not self.entry_window_end:
            return False
            
        now = self.get_current_time().time()
        return self.entry_window_start <= now <= self.entry_window_end

    def can_manage_positions(self):
        """Check if we are within the calculated close/manage window."""
        if not self.is_market_open() or not self.close_window_start or not self.close_window_end:
            return False
        
        now = self.get_current_time().time()
        return self.close_window_start <= now <= self.close_window_end
