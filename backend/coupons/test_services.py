from unittest.mock import patch

import pytest

from categories.models import Category
from coupons.models import Coupon
from coupons.services import (
    INVALID_COUPON_MESSAGE,
    CouponError,
    get_valid_coupon,
    redeem_coupon,
)
from orders.models import Order
from orders.services import create_order
from products.models import Product


@pytest.fixture
def product(db):
    cat = Category.objects.create(external_id="1", slug="c", name="C")
    return Product.objects.create(
        external_id="272",
        slug="p",
        name="P",
        category=cat,
        price_bgn="10.00",
        client_price="10.00",
        admin_price="5.00",
    )


@pytest.mark.django_db
def test_redeem_coupon_loses_race_to_an_earlier_claim():
    # Both checkouts loaded the coupon while it was still unused (the race
    # window); only the first UPDATE may win.
    Coupon.objects.create(code="ONCE", value="10")
    first = Coupon.objects.get(code="ONCE")
    second = Coupon.objects.get(code="ONCE")
    redeem_coupon(first, None, None)
    with pytest.raises(CouponError):
        redeem_coupon(second, None, None)
    assert Coupon.objects.get(code="ONCE").redeemed_at == first.redeemed_at


@pytest.mark.django_db
def test_create_order_racing_on_a_used_coupon_rolls_back(product):
    coupon = Coupon.objects.create(code="ONCE", value="10")
    stale = Coupon.objects.get(pk=coupon.pk)
    redeem_coupon(coupon, None, None)  # the other checkout won meanwhile
    with (
        patch("orders.services.get_valid_coupon", return_value=stale),
        pytest.raises(CouponError),
    ):
        create_order(
            user=None,
            customer_email="a@example.com",
            items=[{"product_id": product.id, "quantity": 1}],
            coupon_code="ONCE",
        )
    assert not Order.objects.exists()


@pytest.mark.django_db
def test_unknown_and_used_codes_get_the_same_message():
    used = Coupon.objects.create(code="USED", value="10")
    redeem_coupon(used, None, None)
    for code in ("NOPE", "USED"):
        with pytest.raises(CouponError) as exc:
            get_valid_coupon(code, None)
        assert str(exc.value) == INVALID_COUPON_MESSAGE
