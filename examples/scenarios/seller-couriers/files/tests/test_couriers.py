import pytest

from shiptime import couriers


def test_a_seller_can_add_a_courier():
    couriers.register("bike-post", 3)
    assert couriers.transit_days("bike-post") == 3
    assert "bike-post" in couriers.known_couriers()


def test_default_couriers_have_transit_times():
    assert couriers.transit_days("express") == 2


def test_unknown_courier_is_an_error():
    with pytest.raises(KeyError):
        couriers.transit_days("pigeon")
