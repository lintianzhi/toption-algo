import csv
import logging
import json
from datetime import datetime
from pathlib import Path

class AuditLogger:
    def __init__(self, log_dir='data/logs'):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.audit_file = self.log_dir / 'trade_audit.csv'
        self.logger = logging.getLogger(__name__)
        
        # Initialize CSV header if file doesn't exist
        if not self.audit_file.exists():
            with open(self.audit_file, 'w', newline='') as f:
                writer = csv.writer(f)
                writer.writerow(['Timestamp', 'Action', 'Symbol', 'Quantity', 'Price', 'Reason', 'Context'])

    def log_trade(self, action, symbol, quantity, price, reason, context=None):
        """
        Logs a trade decision to the audit file.
        
        Args:
            action (str): OPEN, CLOSE, ROLL_CLOSE, ROLL_OPEN
            symbol (str): Contract symbol (e.g., QQQ 231215P00380000)
            quantity (float): Number of contracts
            price (float): Limit price or execution price
            reason (str): Human-readable reason (e.g., "VXN 21.5 > Tier 2 threshold")
            context (dict): Dictionary of market data (VXN, Underlying, Delta, etc.)
        """
        timestamp = datetime.now().isoformat()
        context_str = json.dumps(context) if context else "{}"
        
        try:
            with open(self.audit_file, 'a', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([timestamp, action, symbol, quantity, price, reason, context_str])
            
            self.logger.info(f"AUDIT: {action} {quantity} {symbol} @ {price} | {reason}")
            
        except Exception as e:
            self.logger.error(f"Failed to write audit log: {e}")
