from shop.prices import with_tax


def test_adds_twenty_percent():
    assert with_tax(1000) == 1200


def test_rounds_down():
    assert with_tax(999) == 1198
