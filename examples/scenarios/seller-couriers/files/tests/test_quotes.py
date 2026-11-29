from shiptime import couriers


def test_checkout_lists_the_default_couriers():
    assert couriers.known_couriers() == ["express", "overnight", "standard"]
