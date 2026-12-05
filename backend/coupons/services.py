from decimal import Decimal

from django.utils import timezone

from common.currency import format_eur

from .models import Coupon


class CouponError(Exception):
    """Raised with a user-facing Bulgarian message. Unknown, inactive, used
    and someone-else's codes all get the same INVALID_COUPON_MESSAGE, so a
    guesser can't tell a real code from a wrong one. Only the min-order
    message differs (it's shown for a code that is valid for this user)."""


INVALID_COUPON_MESSAGE = "Невалиден или вече използван купон код."


def get_valid_coupon(code: str, user) -> Coupon:
    coupon = Coupon.objects.filter(code__iexact=code.strip()).first()
    if coupon is None or not coupon.active or coupon.is_redeemed:
        raise CouponError(INVALID_COUPON_MESSAGE)
    is_authenticated = user is not None and getattr(user, "is_authenticated", False)
    if coupon.user_id is not None and (
        not is_authenticated or coupon.user_id != user.id
    ):
        raise CouponError(INVALID_COUPON_MESSAGE)
    return coupon


def check_min_order_amount(coupon: Coupon, subtotal: Decimal) -> None:
    """Guards a flat coupon from wiping out a cheap cart entirely (e.g. a €5
    flat coupon on a €5 item would make it free) — called both from the
    checkout preview and, authoritatively, from create_order once the real
    subtotal is known."""
    if coupon.min_order_amount is not None and subtotal < coupon.min_order_amount:
        raise CouponError(
            f"Купонът важи за поръчки над {format_eur(coupon.min_order_amount)}."
        )


def calculate_coupon_discount(coupon: Coupon, subtotal: Decimal) -> Decimal:
    if coupon.discount_type == Coupon.TYPE_PERCENT:
        discount = subtotal * coupon.value / Decimal(100)
    else:
        discount = coupon.value
    # Never below zero, never more than the subtotal itself.
    return max(Decimal(0), min(discount, subtotal)).quantize(Decimal("0.01"))


def redeem_coupon(coupon: Coupon, user, order) -> None:
    """Atomic single-use claim: the UPDATE only matches while the row is
    still active and unredeemed, so two checkouts racing on one code can't
    both win. The loser gets CouponError, which (inside create_order's
    transaction) rolls its whole order back."""
    now = timezone.now()
    redeemed_by = (
        user if user is not None and getattr(user, "is_authenticated", False) else None
    )
    claimed = Coupon.objects.filter(
        pk=coupon.pk, active=True, redeemed_at__isnull=True
    ).update(
        redeemed_at=now,
        redeemed_by=redeemed_by,
        redeemed_order=order,
        active=False,
        updated_at=now,
    )
    if not claimed:
        raise CouponError(INVALID_COUPON_MESSAGE)
    coupon.redeemed_at = now
    coupon.redeemed_by = redeemed_by
    coupon.redeemed_order = order
    coupon.active = False
    coupon.updated_at = now
