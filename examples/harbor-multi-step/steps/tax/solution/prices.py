def total(prices):
    """The sum of the prices, in cents."""
    return sum(prices)


def with_tax(amount):
    """The amount in cents with 20% VAT, rounded down to a whole cent."""
    return amount + amount * 20 // 100
