from shop.shipping import shipping


def test_small_order_pays_shipping():
    assert shipping(20) == 5


def test_members_pay_half():
    assert shipping(20, member=True) == 2.5


def test_large_order_ships_free():
    # The task says "100 or more", but no test uses exactly 100
    assert shipping(250) == 0
