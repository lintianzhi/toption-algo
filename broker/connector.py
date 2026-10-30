import asyncio
import logging
from ib_insync import IB, util
from broker.market_data import MarketData

class IBConnector:
    def __init__(self, host='127.0.0.1', port=7497, client_id=1, allow_delayed_data=False):
        self.host = host
        self.port = port
        self.client_id = client_id
        self.allow_delayed_data = allow_delayed_data
        self.ib = IB()
        self.market_data = MarketData(self.ib)
        self.logger = logging.getLogger(__name__)

    def is_paper_account(self) -> bool:
        """
        Detect if connected to a Paper Trading account based on port or managed account IDs.
        Paper trading default ports: 7497 (TWS Paper), 4002 (Gateway Paper).
        Paper account IDs typically start with DU, DF, or PA.
        """
        if self.port in (7497, 4002):
            return True

        if self.ib.isConnected():
            try:
                accounts = self.ib.managedAccounts()
                for acc in accounts:
                    if acc.upper().startswith(('DU', 'DF', 'PA')):
                        return True
            except Exception as e:
                self.logger.warning(f"Failed to check managed accounts: {e}")
        return False

    def _configure_market_data_type(self):
        """Configures market data type based on settings and account type."""
        if self.allow_delayed_data:
            if self.is_paper_account():
                self.logger.info("Paper account detected. Setting market data type to Delayed (3).")
                self.ib.reqMarketDataType(3)
            else:
                self.logger.warning("allow_delayed_data is True in config, but connected account is NOT a paper account. Delayed market data is NOT enabled for live trading.")

    def subscribe_pnl(self):
        """Subscribes to account-level PnL updates for all managed accounts."""
        try:
            accounts = self.ib.managedAccounts()
            if accounts:
                for acc in accounts:
                    self.ib.reqPnL(acc)
                    self.logger.info(f"Subscribed to PnL updates for account: {acc}")
        except Exception as e:
            self.logger.warning(f"Failed to subscribe to PnL: {e}")

    async def connect(self):
        """Connects to the IBKR TWS/Gateway."""
        self.logger.info(f"Connecting to IBKR at {self.host}:{self.port}, clientId={self.client_id}...")
        
        # Helper to detect 326 error asynchronously
        conflict_detected = {'flag': False}
        def on_error(reqId, errorCode, errorString, contract):
            if errorCode == 326:
                conflict_detected['flag'] = True
        
        self.ib.errorEvent += on_error
        
        try:
            await self.ib.connectAsync(self.host, self.port, self.client_id)
            self.logger.info("Connected to IBKR.")
            self._configure_market_data_type()
            self.subscribe_pnl()
        except Exception as e:
            # If Client ID is already in use (flag caught or message check), increment and retry
            if conflict_detected['flag'] or "client id is already in use" in str(e) or "326" in str(e):
                self.logger.warning(f"Client ID {self.client_id} in use. Attempting to increment...")
                self.client_id += 1
                # Remove listener before recursing to avoid duplicates
                self.ib.errorEvent -= on_error
                
                await asyncio.sleep(2) # Wait a bit longer for socket cleanup
                await self.connect() 
                return

            self.logger.error(f"Failed to connect to IBKR: {e}")
            raise
        finally:
            if on_error in self.ib.errorEvent:
                self.ib.errorEvent -= on_error

    def disconnect(self):
        """Disconnects from IBKR."""
        self.market_data.clear()
        if self.ib.isConnected():
            self.ib.disconnect()
            self.logger.info("Disconnected from IBKR.")

    def is_connected(self):
        return self.ib.isConnected()

    async def reconnect(self):
        """Disconnect and Connect again."""
        self.disconnect()
        await asyncio.sleep(2) # Wait for socket to clear
        await self.connect()

    async def ensure_connected(self):
        """Checks connection and reconnects if necessary."""
        if not self.ib.isConnected():
            self.logger.warning("Connection lost. Attempting to reconnect...")
            try:
                await self.connect()
            except Exception as e:
                self.logger.error(f"Reconnect failed: {e}")
                # Don't raise, just let the loop retry later


if __name__ == "__main__":
    # Test connection
    logging.basicConfig(level=logging.INFO)
    connector = IBConnector()
    try:
        asyncio.run(connector.connect())
        print("Test successful: Connected.")
    except Exception as e:
        print(f"Test failed: {e}")
    finally:
        connector.disconnect()
