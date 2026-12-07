def transfer(db, sender, receiver, amount):
    with db.transaction():
        db.execute("UPDATE accounts SET balance = balance - %s WHERE name = %s", (amount, sender))
        db.execute("UPDATE accounts SET balance = balance + %s WHERE name = %s", (amount, receiver))
