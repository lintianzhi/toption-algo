import asyncio
import logging
from ib_insync import IB

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("debug_pnl")

async def main():
    ib = IB()
    try:
        # Connect to the local TWS/Gateway (typically port 7497 for paper)
        # We try both 7497 and 7496
        port = 7497
        logger.info(f"Connecting to IBKR on port {port}...")
        await ib.connectAsync('127.0.0.1', port, clientId=99)
    except Exception as e:
        logger.warning(f"Failed to connect on 7497: {e}. Trying 7496...")
        try:
            await ib.connectAsync('127.0.0.1', 7496, clientId=99)
        except Exception as e2:
            logger.error(f"Failed to connect on 7496: {e2}")
            return

    logger.info("Connected to IBKR successfully.")
    
    accounts = ib.managedAccounts()
    logger.info(f"Managed Accounts: {accounts}")
    
    if not accounts:
        logger.error("No managed accounts found!")
        ib.disconnect()
        return

    # Start PnL subscriptions for all accounts
    pnl_objs = {}
    for acc in accounts:
        logger.info(f"Requesting PnL for account {acc}...")
        pnl_objs[acc] = ib.reqPnL(acc)

    # Monitor PnL updates for 5 seconds
    logger.info("Monitoring PnL updates for 5 seconds...")
    for i in range(10):
        await asyncio.sleep(0.5)
        for acc, pnl in pnl_objs.items():
            logger.info(
                f"[{i*0.5:.1f}s] Account: {acc} | "
                f"dailyPnL: {pnl.dailyPnL} | "
                f"unrealizedPnL: {pnl.unrealizedPnL} | "
                f"realizedPnL: {pnl.realizedPnL}"
            )

    ib.disconnect()
    logger.info("Disconnected.")

if __name__ == "__main__":
    asyncio.run(main())
