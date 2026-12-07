`transfer(db, sender, receiver, amount)` in `/app/bank/transfers.py` moves money between two accounts in a Postgres database. It lets people send money they don't have.

Make it raise `ValueError`, and move nothing, if the sender has less than `amount`. Sending the whole balance is fine.

The database address is in `DATABASE_URL`.
