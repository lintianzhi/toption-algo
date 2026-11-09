def stock_quote_exchange(connector, config, symbol, default):
    """Select a quote venue, never an order destination."""
    if symbol != 'QQQ':
        return default
    # Require identified paper accounts. A TWS port alone is not proof.
    accounts = connector.ib.managedAccounts() if connector.ib.isConnected() else []
    if accounts and all(a.upper().startswith(('DU', 'DF', 'PA')) for a in accounts):
        return config.get('ibkr', {}).get('paper_qqq_quote_exchange', 'ISLAND')
    return 'ISLAND'
