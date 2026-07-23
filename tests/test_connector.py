import unittest
from unittest.mock import MagicMock
from broker.connector import IBConnector

class TestIBConnectorDelayedData(unittest.TestCase):
    def test_is_paper_account_by_port(self):
        """Test paper account detection by port numbers 7497 and 4002."""
        conn_7497 = IBConnector(port=7497)
        self.assertTrue(conn_7497.is_paper_account())

        conn_4002 = IBConnector(port=4002)
        self.assertTrue(conn_4002.is_paper_account())

        conn_7496 = IBConnector(port=7496)
        conn_7496.ib = MagicMock()
        conn_7496.ib.isConnected.return_value = False
        self.assertFalse(conn_7496.is_paper_account())

    def test_is_paper_account_by_account_id(self):
        """Test paper account detection by account ID prefix (DU/DF/PA)."""
        conn = IBConnector(port=7496) # Non-paper port
        conn.ib = MagicMock()
        conn.ib.isConnected.return_value = True
        conn.ib.managedAccounts.return_value = ['DU123456']
        self.assertTrue(conn.is_paper_account())

        conn.ib.managedAccounts.return_value = ['U654321']
        self.assertFalse(conn.is_paper_account())

    def test_configure_market_data_type_paper(self):
        """Should enable delayed data (type 3) if allow_delayed_data=True and paper account."""
        conn = IBConnector(port=7497, allow_delayed_data=True)
        conn.ib = MagicMock()
        conn._configure_market_data_type()
        conn.ib.reqMarketDataType.assert_called_once_with(3)

    def test_configure_market_data_type_live(self):
        """Should NOT enable delayed data if allow_delayed_data=True but live account."""
        conn = IBConnector(port=7496, allow_delayed_data=True)
        conn.ib = MagicMock()
        conn.ib.isConnected.return_value = True
        conn.ib.managedAccounts.return_value = ['U123456']
        conn._configure_market_data_type()
        conn.ib.reqMarketDataType.assert_not_called()

    def test_configure_market_data_type_disabled_by_config(self):
        """Should NOT enable delayed data if allow_delayed_data=False."""
        conn = IBConnector(port=7497, allow_delayed_data=False)
        conn.ib = MagicMock()
        conn._configure_market_data_type()
        conn.ib.reqMarketDataType.assert_not_called()

if __name__ == '__main__':
    unittest.main()
