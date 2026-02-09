import asyncio
import logging
from ib_insync import IB, util

class IBConnector:
    def __init__(self, host='127.0.0.1', port=7497, client_id=1):
        self.host = host
        self.port = port
        self.client_id = client_id
        self.ib = IB()
        self.logger = logging.getLogger(__name__)

    async def connect(self):
        """Connects to the IBKR TWS/Gateway."""
        self.logger.info(f"Connecting to IBKR at {self.host}:{self.port}, clientId={self.client_id}...")
        try:
            await self.ib.connectAsync(self.host, self.port, self.client_id)
            self.logger.info("Connected to IBKR.")
        except Exception as e:
            # If Client ID is already in use, try to increment it automatically
            if "client id is already in use" in str(e) or "326" in str(e):
                self.logger.warning(f"Client ID {self.client_id} in use. Attempting to increment...")
                self.client_id += 1
                # Recursively try again with new ID (limit recursion depth practically by loop or simple retry)
                # Let's just try once more or loop slightly
                await asyncio.sleep(1)
                await self.connect() 
                return

            self.logger.error(f"Failed to connect to IBKR: {e}")
            raise

    def disconnect(self):
        """Disconnects from IBKR."""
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
