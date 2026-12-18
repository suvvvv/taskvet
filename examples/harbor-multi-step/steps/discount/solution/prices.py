import json
from pathlib import Path

CODES = Path("/app/codes.json")


def total(prices):
    """The sum of the prices, in cents."""
    return sum(prices)


def with_tax(amount):
    """The amount in cents with 20% VAT, rounded down to a whole cent."""
    return amount + amount * 20 // 100


def discounted(amount, code):
    """The amount in cents after the discount code, if it applies."""
    percent = json.loads(CODES.read_text()).get(code)
    if percent is None or amount < 5000:
        return amount
    return amount - amount * percent // 100
