"""Centralized price calculation — the one place discount/price rules live.

Priority (highest wins — never stacked):
1. The customer's individual override price (`AdminPriceOverride`, keyed by
   product+user) — sits in the pre-existing `pricing` app, originally built
   for per-admin pricing but reused here unchanged for per-customer special
   pricing (same shape: one price, one product, one user).
2. The single best matching active `Promotion` (global/category/product/user
   scope) — see `promotions/services.py` for the matching rules themselves.
3. The product's own base price (`client_price`, falling back to `price_bgn`).

An individual override is never modified or bypassed by a promotion, and two
discounts never combine — this function always returns exactly one effective
price with one clearly labeled source, which is what makes it safe to reuse
for display, cart, checkout, and order/invoice snapshots alike.
"""

from dataclasses import dataclass
from decimal import Decimal

from django.db.models import Q

from promotions.models import Promotion
from promotions.services import find_matching_promotions, get_active_promotions

from .models import AdminPriceOverride


@dataclass
class PriceResult:
    price: Decimal
    source: str  # "individual" | "promotion" | "base"
    label: str  # human-readable — used for order/invoice line "discount" text
    promotion: Promotion | None = None
    override: AdminPriceOverride | None = None


def get_base_price(product) -> Decimal | None:
    return product.client_price or product.price_bgn


def sellable_q() -> Q:
    """Products a customer may see and buy: ones with a real price
    (`client_price` or `price_bgn` above 0), the same fields
    `get_base_price` reads. A product with no price showed as 0,00 € in the
    shop and could be ordered for free.

    Storefront querysets only; the admin product list keeps showing them
    (it has its own "no price" filter to fix them)."""
    return Q(client_price__gt=0) | Q(price_bgn__gt=0)


def compute_promo_price(base: Decimal, promotion: Promotion, product=None) -> Decimal:
    """The price a promotion resolves to for a given base price — shared by
    get_effective_price below and the promo banner generator (banners/services.py),
    so both apply "percent off" / "flat = final price" identically.

    Never resolves below the product's own reseller/cost price
    (`admin_price`) when known - a promotion (of any scope: product,
    category, or global) is a discount for the customer, not a subsidy paid
    out of the reseller's own margin. A category/global promo can't have its
    stored value adjusted per-product (one % covers many products with
    different costs), so the floor is enforced here, at the point where a
    specific product's price is actually resolved, rather than on the
    Promotion record itself."""
    if promotion.discount_type == Promotion.TYPE_COST_PLUS:
        # Cost + markup. Without a known cost there is nothing to build on,
        # and a markup that lands above the normal price never applies.
        if product is None or product.admin_price is None:
            return base.quantize(Decimal("0.01"))
        candidate = product.admin_price * (Decimal(1) + promotion.value / Decimal(100))
        candidate = min(candidate, base)
    elif promotion.discount_type == Promotion.TYPE_PERCENT:
        candidate = base * (Decimal(1) - promotion.value / Decimal(100))
    else:
        # Flat is the final price itself ("this costs €X for this
        # customer"), not an amount subtracted off the base price — matches
        # how admins actually enter it (a target price).
        candidate = promotion.value
    candidate = max(candidate, Decimal(0))
    if product is not None and product.admin_price is not None:
        candidate = max(candidate, product.admin_price)
    return candidate.quantize(Decimal("0.01"))


def get_user_overrides(user) -> dict:
    """Fetch a user's overrides once per request (keyed by product_id) instead
    of one query per product — same N+1 avoidance as `get_active_promotions`."""
    if user is None or not getattr(user, "is_authenticated", False):
        return {}
    return {
        override.product_id: override
        for override in AdminPriceOverride.objects.filter(user=user)
    }


def get_individual_override(product, user, overrides=None) -> AdminPriceOverride | None:
    if overrides is not None:
        return overrides.get(product.id)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    return AdminPriceOverride.objects.filter(product=product, user=user).first()


def get_effective_price(
    product, user=None, promotions=None, overrides=None, category_descendant_map=None
) -> PriceResult | None:
    base = get_base_price(product)
    if base is None:
        return None

    override = get_individual_override(product, user, overrides)
    if override and override.client_price is not None:
        price = override.client_price.quantize(Decimal("0.01"))
        # Same reseller-cost floor as a promotion (compute_promo_price) - an
        # individual price is still a discount for one customer, not a
        # subsidy paid out of the reseller's own margin.
        if product.admin_price is not None:
            price = max(price, product.admin_price)
        return PriceResult(
            price=price,
            source="individual",
            label="Индивидуална цена",
            override=override,
        )

    if promotions is None:
        promotions = get_active_promotions()
    matches = find_matching_promotions(
        product, user, promotions, category_descendant_map
    )
    if matches:
        best_price = base
        best_promo = None
        for promo in matches:
            candidate = compute_promo_price(base, promo, product=product)
            if promo.discount_type == Promotion.TYPE_COST_PLUS and candidate >= base:
                # No cost price, or the markup isn't cheaper: not a deal.
                continue
            if best_promo is None or candidate < best_price:
                best_price = candidate
                best_promo = promo
        if best_promo is not None:
            return PriceResult(
                price=best_price,
                source="promotion",
                label=best_promo.name,
                promotion=best_promo,
            )

    return PriceResult(price=base.quantize(Decimal("0.01")), source="base", label="")
