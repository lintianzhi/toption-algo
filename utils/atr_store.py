"""Small durable account/conId ledger. Broker positions remain authoritative."""
import json
import sqlite3
from pathlib import Path


class ATRStore:
    def __init__(self, path=None):
        self.path = Path(path) if path else Path(__file__).resolve().parents[1] / 'data' / 'atr_state.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS positions (account TEXT, conid INTEGER, state TEXT, PRIMARY KEY(account, conid))')

    def all(self, account):
        with sqlite3.connect(self.path) as db:
            return {cid: json.loads(raw) for cid, raw in db.execute(
                'SELECT conid,state FROM positions WHERE account=?', (account,))}

    def save(self, state):
        with sqlite3.connect(self.path) as db:
            db.execute('INSERT OR REPLACE INTO positions VALUES (?,?,?)',
                       (state['account'], state['conid'], json.dumps(state, allow_nan=False)))
