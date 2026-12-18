from shop.prices import with_tax


def test_tax_still_works():
    assert with_tax(1000) == 1200
