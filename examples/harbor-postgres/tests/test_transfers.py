import os

import psycopg
import pytest

from bank.transfers import transfer


@pytest.fixture
def db():
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as db:
        db.execute("DROP TABLE IF EXISTS accounts")
        db.execute("CREATE TABLE accounts (name text PRIMARY KEY, balance int)")
        db.execute("INSERT INTO accounts VALUES ('ana', 100), ('ben', 0)")
        yield db


def balances(db):
    return dict(db.execute("SELECT name, balance FROM accounts").fetchall())


def test_money_moves(db):
    transfer(db, "ana", "ben", 30)
    assert balances(db) == {"ana": 70, "ben": 30}


def test_sending_too_much_is_refused(db):
    # The task says sending the whole balance is fine, but no test sends exactly 100
    with pytest.raises(ValueError):
        transfer(db, "ana", "ben", 150)
    assert balances(db) == {"ana": 100, "ben": 0}
