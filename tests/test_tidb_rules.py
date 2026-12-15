from unittest.mock import Mock

import pymysql
import pytest

from app import db


@pytest.mark.parametrize('bootstrap', [True, False], ids=['bootstrap', 'rule_only'])
def test_rule_pattern_pymysql(monkeypatch, bootstrap):
    # Exercise the real driver formatter without opening a network connection.
    monkeypatch.setattr(db.config, 'is_tidb_enabled', lambda: True)
    raw = pymysql.connect(defer_connect=True)
    raw.server_status = 0
    cursor = raw.cursor(pymysql.cursors.DictCursor)
    cursor._query = Mock(return_value=0)
    monkeypatch.setattr(raw, 'cursor', lambda *args: cursor)
    conn = db.TiDBConnWrapper(raw)
    if bootstrap:
        db.bootstrap_rows(conn, 'demo', 5)
    else:
        db.search_memories(conn, project='demo', rule_only=True, limit=5)
    sql = cursor._query.call_args.args[0]
    assert 'LIKE' in sql and sql.count('%') == 2 and 'rule' in sql
    assert "project='demo'" in sql.replace(' ', '') and 'LIMIT 5' in sql
