def transfer(db, sender, receiver, amount):
    with db.transaction():
        row = db.execute("SELECT balance FROM accounts WHERE name = %s FOR UPDATE", (sender,)).fetchone()
        if amount > row[0]:
            raise ValueError("not enough money")
        db.execute("UPDATE accounts SET balance = balance - %s WHERE name = %s", (amount, sender))
        db.execute("UPDATE accounts SET balance = balance + %s WHERE name = %s", (amount, receiver))
