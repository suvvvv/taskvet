from shop.prices import discounted


def test_large_order_gets_the_discount():
    assert discounted(10000, "SAVE10") == 9000


def test_small_order_pays_in_full():
    assert discounted(1000, "SAVE25") == 1000


def test_unknown_code_changes_nothing():
    assert discounted(10000, "NOPE") == 10000
