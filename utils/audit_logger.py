import csv
import logging
import json
import uuid
from datetime import datetime
from pathlib import Path

class AuditLogger:
    def __init__(self, log_dir='data/logs'):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.audit_file = self.log_dir / 'trade_audit.csv'
        self.order_file = self.log_dir / 'order_audit.csv'
        self.logger = logging.getLogger(__name__)
        
        # Initialize Signal/Attempt CSV header
        if not self.audit_file.exists():
            with open(self.audit_file, 'w', newline='') as f:
                writer = csv.writer(f)
                writer.writerow(['UUID', 'Timestamp', 'Action', 'Symbol', 'Quantity', 'Price', 'Reason', 'Context'])

        # Initialize Execution CSV header
        if not self.order_file.exists():
            with open(self.order_file, 'w', newline='') as f:
                writer = csv.writer(f)
                writer.writerow(['UUID', 'Timestamp', 'Symbol', 'Action', 'Quantity', 'AvgPrice', 'OrderId', 'Commission'])

    def log_trade(self, action, symbol, quantity, price, reason, context=None, trace_id=None):
        """
        Logs a trade signal/attempt to the audit file.
        Returns the trace_id used (generated if not provided).
        """
        if not trace_id:
            trace_id = str(uuid.uuid4())
            
        timestamp = datetime.now().isoformat()
        context_str = json.dumps(context) if context else "{}"
        
        try:
            with open(self.audit_file, 'a', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([trace_id, timestamp, action, symbol, quantity, price, reason, context_str])
            
            self.logger.info(f"AUDIT [{trace_id}]: {action} {quantity} {symbol} @ {price} | {reason}")
            
        except Exception as e:
            self.logger.error(f"Failed to write audit log: {e}")
            
        return trace_id

    def log_execution(self, trace_id, trade):
        """
        Logs a successful order execution to the order audit file.
        """
        if not trace_id:
            self.logger.warning("Cannot log execution without trace_id")
            return

        timestamp = datetime.now().isoformat()
        contract = trade.contract
        order = trade.order
        status = trade.orderStatus
        
        # Calculate average fill price and total commission
        avg_price = status.avgFillPrice
        # Commission might be in trade.fills list
        commission = sum(fill.commissionReport.commission for fill in trade.fills if fill.commissionReport)
        
        try:
            with open(self.order_file, 'a', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([
                    trace_id, 
                    timestamp, 
                    contract.localSymbol, 
                    order.action, 
                    status.filled, 
                    avg_price, 
                    order.orderId, 
                    commission
                ])
            
            self.logger.info(f"ORDER_AUDIT [{trace_id}]: Filled {status.filled} {contract.localSymbol} @ {avg_price}")
            
        except Exception as e:
            self.logger.error(f"Failed to write order audit log: {e}")
