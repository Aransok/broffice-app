import base64
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.models import Address
from common.currency import bgn_to_eur, eur_to_bgn, format_eur
from core.models import SiteSettings
from coupons.services import (
    calculate_coupon_discount,
    check_min_order_amount,
    get_valid_coupon,
    redeem_coupon,
)
from orders.emails import SHIPPING_PAID_ON_DELIVERY_NOTE, render_order_email_html
from orders.models import EmailLog, Invoice, Order, OrderItem, OrderNotification
from orders.pdf import generate_invoice_pdf
from pricing.services import get_base_price, get_effective_price, get_user_overrides
from products.models import Product
from promotions.models import Promotion
from promotions.services import (
    build_promo_category_descendant_map,
    get_active_promotions,
)
from shipping.pigeon_express import (
    PigeonExpressAPIError,
    PigeonExpressNotConfigured,
    get_pigeon_express_client,
)
from shipping.services import get_speedy_client
from shipping.speedy import SpeedyAPIError

PAYMENT_METHOD_LABELS = dict(Order.PAYMENT_METHOD_CHOICES)
SHIPPING_METHOD_LABELS = dict(Order.SHIPPING_METHOD_CHOICES)


def _order_lines_text(order: Order) -> str:
    lines = [f"Дата на поръчката: {order.created_at.strftime('%d.%m.%Y %H:%M')}"]
    if order.is_company_order:
        lines.append(f"Фирма: {order.company_name}")
        lines.append(f"ЕИК: {order.company_eik}")
        if order.company_vat_number:
            lines.append(f"ДДС №: {order.company_vat_number}")
        if order.company_address:
            lines.append(f"Адрес по регистрация: {order.company_address}")
        if order.company_mol:
            lines.append(f"МОЛ: {order.company_mol}")
    for item in order.items.all():
        number = (
            (item.product.supplier_id or item.product.item_number)
            if item.product_id
            else None
        )
        number_part = f" [№{number}]" if number else ""
        discount_part = f" ({item.discount_label})" if item.discount_label else ""
        lines.append(
            f"- {item.product_name}{number_part} x{item.quantity} @ "
            f"{format_eur(item.unit_price)}{discount_part} = "
            f"{format_eur(item.line_total)}"
        )
    lines.append(f"Междинна сума: {format_eur(order.subtotal_bgn)}")
    if order.coupon_discount_bgn:
        lines.append(
            f"Купон ({order.coupon_code}): -{format_eur(order.coupon_discount_bgn)}"
        )
    if order.vat_rate_percent:
        lines.append(
            f"ДДС ({order.vat_rate_percent}%): {format_eur(order.vat_amount_bgn)}"
        )
    if order.shipping_cost_bgn:
        lines.append(f"Доставка (с ДДС): {format_eur(order.shipping_cost_bgn)}")
    lines.append(f"Общо: {format_eur(order.total_bgn)}")
    if order.shipping_method:
        lines.append(
            f"Доставка чрез: {SHIPPING_METHOD_LABELS.get(order.shipping_method, order.shipping_method)}"
        )
        if order.shipping_method in (
            Order.SHIPPING_SPEEDY_OFFICE,
            Order.SHIPPING_PIGEON_EXPRESS_OFFICE,
            Order.SHIPPING_PIGEON_EXPRESS_LOCKER,
        ):
            lines.append(f"Офис: {order.delivery_destination_display}")
        else:
            lines.append(f"Адрес: {order.delivery_destination_display}")
        if order.shipping_paid_on_delivery:
            lines.append(SHIPPING_PAID_ON_DELIVERY_NOTE)
    lines.append(
        f"Плащане: {PAYMENT_METHOD_LABELS.get(order.payment_method, order.payment_method)}"
    )
    return "\n".join(lines)


def send_admin_order_email(order: Order) -> EmailLog:
    subject = f"Нова поръчка {order.number}"
    link = f"{settings.FRONTEND_BASE_URL}/admin/orders?order={order.number}"
    profit_line = (
        f"Обща печалба: {format_eur(order.total_profit_bgn)}\n"
        if order.total_profit_bgn is not None
        else ""
    )
    body = (
        f"Получена е нова поръчка {order.number}.\n"
        f"Клиент: {order.customer_name} <{order.customer_email}>\n\n"
        f"{_order_lines_text(order)}\n"
        f"{profit_line}\n"
        f"Потвърдете или откажете: {link}\n"
    )
    log = EmailLog.objects.create(
        order=order,
        email_type=EmailLog.TYPE_ADMIN_ORDER,
        to_address=", ".join(settings.ADMIN_NOTIFICATION_EMAILS),
        subject=subject,
        body_preview=body[:2000],
        status=EmailLog.STATUS_PENDING,
    )
    try:
        html, inline_images = render_order_email_html(
            order,
            heading="Нова поръчка",
            intro=f"Получена е нова поръчка от {order.customer_name or order.customer_email} "
            f"({order.customer_email}).",
            cta_url=link,
            cta_label="Прегледай поръчката",
            show_profit=True,
        )
        message = EmailMultiAlternatives(
            subject,
            body,
            settings.DEFAULT_FROM_EMAIL,
            settings.ADMIN_NOTIFICATION_EMAILS,
        )
        message.attach_alternative(html, "text/html")
        message.mixed_subtype = "related"
        for image in inline_images:
            message.attach(image)
        message.send(fail_silently=False)
        log.status = EmailLog.STATUS_SENT
        log.sent_at = timezone.now()
        log.save(update_fields=["status", "sent_at"])
    except Exception as exc:  # noqa: BLE001
        log.status = EmailLog.STATUS_FAILED
        log.error = str(exc)
        log.save(update_fields=["status", "error"])
    return log


def get_invoice_pdf_bytes(invoice: Invoice) -> bytes:
    """Generates the PDF once and caches it on Invoice.pdf_file — repeat
    downloads (or resending the email) reuse the cached file instead of
    re-rendering the same immutable snapshot every time."""
    if invoice.pdf_file:
        try:
            invoice.pdf_file.open("rb")
        except FileNotFoundError:
            # Cached copy missing (e.g. not moved to PRIVATE_MEDIA_ROOT by
            # orders 0021): the invoice is an immutable snapshot, re-render it.
            pass
        else:
            try:
                return invoice.pdf_file.read()
            finally:
                invoice.pdf_file.close()
    pdf_bytes = generate_invoice_pdf(invoice)
    invoice.pdf_file.save(f"{invoice.number}.pdf", ContentFile(pdf_bytes), save=True)
    return pdf_bytes


def get_admin_invoice_pdf_bytes(invoice: Invoice) -> bytes:
    """Admin-only variant with a profit column/total — always regenerated,
    deliberately never cached onto Invoice.pdf_file (that field is reused by
    the customer-facing download/email path via get_invoice_pdf_bytes above,
    and must never carry profit figures)."""
    return generate_invoice_pdf(invoice, include_profit=True)


def deactivate_used_item_promotions(order: Order) -> None:
    """Single-item "+ Промоция" quick-adds targeted at one client (product
    set AND user set — see AdminQuickPromotionButton) are meant as a
    one-time deal for that order, not a standing discount, so it retires
    once the order is decided either way — confirmed (the deal was used) or
    rejected (the deal fell through) — so the item is back to its normal
    price for any future order/email. Called from both AdminOrderViewSet.
    confirm and .reject.

    Matches two ways: promos actually applied to an item's recorded price
    (`OrderItem.applied_promotion`, set at order-creation time) - AND any
    still-active client+product promo for one of this order's products,
    covering a promo the admin added *after* the order was already placed
    (e.g. from the order card, to sweeten a still-pending order) which
    never got baked into a price snapshot. Whole-account client promotions
    (no product set — a blanket discount for one client) are left
    untouched, those are a deliberate ongoing benefit, not a single-item
    one-off."""
    applied_promo_ids = {
        item.applied_promotion_id
        for item in order.items.all()
        if item.applied_promotion_id
    }
    product_ids = {item.product_id for item in order.items.all() if item.product_id}
    matching_promo_ids = set()
    if order.user_id and product_ids:
        matching_promo_ids = set(
            Promotion.objects.filter(
                user_id=order.user_id, product_id__in=product_ids, active=True
            ).values_list("id", flat=True)
        )
    promo_ids = applied_promo_ids | matching_promo_ids
    if not promo_ids:
        return
    Promotion.objects.filter(
        id__in=promo_ids,
        user__isnull=False,
        product__isnull=False,
        active=True,
    ).update(active=False)


def _build_customer_promo_note(order: Order) -> str | None:
    """A friendly nudge in the customer's confirmation email — only shown
    when a REAL active promotion targeted at this exact customer already
    exists (never invented, never auto-created just to have something to
    show). Admin creates these via the "+ Промоция" quick-add on the order/
    cart views or the full promotions page; this only surfaces one that
    already exists. Target (product/category/global) is independent of
    audience now — any scope can carry a `user`, not just a dedicated
    "user" scope."""
    if order.user_id is None:
        return None
    promos = [p for p in get_active_promotions() if p.user_id == order.user_id]
    if not promos:
        return None
    promo = promos[0]
    if promo.discount_type == Promotion.TYPE_COST_PLUS:
        discount_text = "със специална цена"
    elif promo.discount_type == Promotion.TYPE_PERCENT:
        discount_text = f"-{promo.value}%"
    else:
        discount_text = f"-{promo.value} лв."
    if promo.product_id:
        scope_text = f" на {promo.product.name}"
    elif promo.brand_id:
        scope_text = f" на марка {promo.brand.name}" + (
            f" в категория {promo.category.name}" if promo.category_id else ""
        )
    elif promo.category_id:
        scope_text = f" на категория {promo.category.name}"
    else:
        scope_text = ""
    return (
        f"🎁 Като благодарност, че ни избрахте, имате активна индивидуална отстъпка "
        f"{discount_text}{scope_text} за следващата ви поръчка!"
    )


def _send_order_status_email(
    order: Order,
    *,
    email_type: str,
    to_address: str | list[str],
    subject: str,
    heading: str,
    intro: str,
    body: str,
    promo_note: str | None = None,
    show_profit: bool = False,
    attach_invoice: bool = False,
) -> EmailLog:
    """Shared by every order-status email (customer confirmation, admin
    confirmation, customer rejection) — same shell (company info + line
    items, HTML + plaintext, EmailLog tracking), only the recipient/copy/
    EmailLog type/invoice-attachment differ. Both confirm-flow calls happen
    inside the same status-guarded `confirm` action (see
    AdminOrderViewSet.confirm), so re-confirming an already-confirmed order
    400s before either ever runs again — that's what keeps this idempotent,
    not logic in here.
    """
    to_list = [to_address] if isinstance(to_address, str) else list(to_address)
    log = EmailLog.objects.create(
        order=order,
        email_type=email_type,
        to_address=", ".join(to_list),
        subject=subject,
        body_preview=body[:2000],
        status=EmailLog.STATUS_PENDING,
    )
    try:
        html, inline_images = render_order_email_html(
            order,
            heading=heading,
            intro=intro,
            promo_note=promo_note,
            show_profit=show_profit,
        )
        message = EmailMultiAlternatives(
            subject, body, settings.DEFAULT_FROM_EMAIL, to_list
        )
        message.attach_alternative(html, "text/html")
        message.mixed_subtype = "related"
        for image in inline_images:
            message.attach(image)
        invoice = getattr(order, "invoice", None)
        if attach_invoice and invoice is not None:
            pdf_bytes = (
                get_admin_invoice_pdf_bytes(invoice)
                if show_profit
                else get_invoice_pdf_bytes(invoice)
            )
            message.attach(f"Поръчка {order.number}.pdf", pdf_bytes, "application/pdf")
        message.send(fail_silently=False)
        log.status = EmailLog.STATUS_SENT
        log.sent_at = timezone.now()
        log.save(update_fields=["status", "sent_at"])
    except Exception as exc:  # noqa: BLE001
        log.status = EmailLog.STATUS_FAILED
        log.error = str(exc)
        log.save(update_fields=["status", "error"])
    return log


def pigeon_express_tracking_url(order: Order) -> str:
    # Pigeon's public tracking page — no API credentials, meant for customers.
    return (
        "https://track.pigeonexpress.com/?tracking_number="
        f"{order.pigeon_express_reference_number}"
    )


def send_customer_invoice_email(order: Order) -> EmailLog:
    greeting = f"Здравейте{(' ' + order.customer_name) if order.customer_name else ''},"
    company_block = (
        f"{settings.COMPANY_NAME}\n"
        f"{settings.COMPANY_ADDRESS}\n"
        f"ЕИК: {settings.COMPANY_EIK}\n"
        f"{settings.COMPANY_EMAIL} · {settings.COMPANY_PHONE}\n"
    )
    tracking_line = (
        f"Проследете пратката: {pigeon_express_tracking_url(order)}\n\n"
        if order.pigeon_express_reference_number
        else ""
    )
    body = (
        f"{greeting}\n\n"
        f"Поръчка {order.number} е потвърдена.\n\n"
        f"{tracking_line}"
        f"Заявка за поръчка:\n{_order_lines_text(order)}\n\n"
        f"{company_block}\n"
        f"Благодарим ви!\n"
    )
    return _send_order_status_email(
        order,
        email_type=EmailLog.TYPE_CUSTOMER_INVOICE,
        to_address=order.customer_email,
        subject=f"Заявка за поръчка {order.number} - потвърждение",
        heading="Поръчката е потвърдена",
        intro=(
            f"{greeting} приложена е заявката за поръчка {order.number}."
            + (
                f" Проследете пратката: {pigeon_express_tracking_url(order)}"
                if order.pigeon_express_reference_number
                else ""
            )
        ),
        body=body,
        promo_note=_build_customer_promo_note(order),
        attach_invoice=True,
    )


_SHIPPING_UPDATE_COPY = {
    "shipped": (
        "Поръчка {number} е изпратена",
        "Пратката ви е изпратена",
        "поръчка {number} е предадена на Pigeon Express.",
    ),
    "in_delivery": (
        "Поръчка {number} пътува към вас",
        "Пратката ви пътува към вас",
        "поръчка {number} е в процес на доставка.",
    ),
    "delivered": (
        "Поръчка {number} е доставена",
        "Пратката е доставена",
        "поръчка {number} е доставена. Благодарим ви, че пазарувахте при нас!",
    ),
}


def send_customer_shipping_update_email(order: Order, stage: str) -> EmailLog:
    subject, heading, message = (
        text.format(number=order.number) for text in _SHIPPING_UPDATE_COPY[stage]
    )
    greeting = f"Здравейте{(' ' + order.customer_name) if order.customer_name else ''},"
    details = []
    if stage != "delivered" and order.pigeon_express_expected_delivery_at:
        expected = timezone.localtime(order.pigeon_express_expected_delivery_at)
        details.append(f"Очаквана доставка: {expected:%d.%m.%Y}.")
    details.append(f"Проследете пратката: {pigeon_express_tracking_url(order)}")
    intro = " ".join([greeting, message, *details])
    body = (
        f"{greeting}\n\n{message}\n\n"
        + "\n".join(details)
        + f"\n\nПоръчка:\n{_order_lines_text(order)}\n\n"
        f"{settings.COMPANY_NAME}\n"
        f"{settings.COMPANY_EMAIL} · {settings.COMPANY_PHONE}\n"
    )
    return _send_order_status_email(
        order,
        email_type=EmailLog.TYPE_CUSTOMER_SHIPPING_UPDATE,
        to_address=order.customer_email,
        subject=subject,
        heading=heading,
        intro=intro,
        body=body,
    )


def send_admin_confirmation_email(order: Order) -> EmailLog:
    greeting = "Здравейте,"
    company_block = (
        f"{settings.COMPANY_NAME}\n"
        f"{settings.COMPANY_ADDRESS}\n"
        f"ЕИК: {settings.COMPANY_EIK}\n"
        f"{settings.COMPANY_EMAIL} · {settings.COMPANY_PHONE}\n"
    )
    body = (
        f"{greeting}\n\n"
        f"Поръчка {order.number} е потвърдена.\n\n"
        f"Заявка за поръчка:\n{_order_lines_text(order)}\n\n"
        f"{company_block}\n"
        f"Благодарим ви!\n"
    )
    return _send_order_status_email(
        order,
        email_type=EmailLog.TYPE_ADMIN_CONFIRMATION,
        to_address=settings.ADMIN_NOTIFICATION_EMAILS,
        subject=f"Поръчка {order.number} потвърдена",
        heading="Поръчката е потвърдена",
        intro=f"{greeting} приложена е заявката за поръчка {order.number}.",
        body=body,
        show_profit=True,
        attach_invoice=True,
    )


def send_customer_rejection_email(order: Order) -> EmailLog:
    """Previously the customer got no email at all when their order was
    rejected - left them wondering why nothing arrived. Reuses the same
    visual shell as the confirmation emails, but with rejection copy and
    the admin's stated reason, and no invoice (none exists yet at this
    point - only `confirm` issues one)."""
    greeting = f"Здравейте{(' ' + order.customer_name) if order.customer_name else ''},"
    reason = order.reject_reason or "не е посочена причина"
    body = (
        f"{greeting}\n\n"
        f"За съжаление поръчка {order.number} беше отказана.\n\n"
        f"Причина: {reason}\n\n"
        f"{_order_lines_text(order)}\n\n"
        f"При въпроси, моля свържете се с нас.\n"
    )
    return _send_order_status_email(
        order,
        email_type=EmailLog.TYPE_CUSTOMER_REJECTION,
        to_address=order.customer_email,
        subject=f"Поръчка {order.number} е отказана",
        heading="Поръчката е отказана",
        intro=f"За съжаление поръчка {order.number} беше отказана. Причина: {reason}",
        body=body,
    )


def issue_invoice_for_order(order: Order) -> Invoice:
    # Issued on confirmation (matches BG practice — an order isn't invoiceable
    # until accepted), not at creation. get_or_create so re-confirming (or a
    # retry) never mints a second invoice number for the same order.
    invoice, _ = Invoice.objects.get_or_create(
        order=order, defaults={"number": Invoice.generate_number()}
    )
    return invoice


def recalc_order_total(order: Order) -> Decimal:
    # order.vat_rate_percent is a frozen snapshot set once at creation — reused
    # here, never refetched from settings, so a later VAT_RATE_PERCENT change
    # can't silently rewrite an existing order's totals.
    subtotal = sum((item.line_total for item in order.items.all()), Decimal(0))
    # Coupon discounts the taxable base (same as an item-level discount
    # would already be baked into subtotal) — VAT is charged on what the
    # customer actually pays, not the pre-discount amount.
    taxable = subtotal - order.coupon_discount_bgn
    taxable = max(taxable, Decimal(0))
    vat_amount = (taxable * order.vat_rate_percent / Decimal(100)).quantize(
        Decimal("0.01")
    )
    # Shipping is the courier's own price, already incl. VAT — passed
    # through to the customer as-is, never taxed again by us.
    total = taxable + vat_amount + order.shipping_cost_bgn
    order.subtotal_bgn = subtotal
    order.vat_amount_bgn = vat_amount
    order.total_bgn = total
    order.save(
        update_fields=["subtotal_bgn", "vat_amount_bgn", "total_bgn", "updated_at"]
    )
    return total


def _price_order_item_lines(
    product,
    qty,
    pricing_user,
    active_promotions,
    user_overrides,
    category_descendant_map=None,
) -> list[dict]:
    """Computes the OrderItem line(s) for `qty` units of `product` under the
    current pricing rules — shared by create_order and reprice_pending_order
    so "how a line gets priced" only ever lives in one place."""
    base = get_base_price(product) or Decimal(0)
    result = get_effective_price(
        product,
        pricing_user,
        active_promotions,
        user_overrides,
        category_descendant_map,
    )

    # Default: one line for the whole quantity, either discounted or not.
    lines = [
        {
            "quantity": qty,
            "unit_price": (
                result.price if result and result.source != "base" else base
            ),
            "original_unit_price": (
                base if result and result.source != "base" else None
            ),
            "discount_label": (
                result.label if result and result.source != "base" else ""
            ),
            "applied_promotion": result.promotion if result else None,
            "cost_price_bgn": product.admin_price,
        }
    ]
    # A promotion capped to N units (max_quantity) only discounts the first
    # N — the rest of the quantity ordered is billed as a second,
    # undiscounted line for the same product, so "order 100, promo covers
    # 20" doesn't silently discount all 100.
    cap = result.promotion.max_quantity if result and result.promotion else None
    if result and result.source == "promotion" and cap is not None and qty > cap:
        lines = [
            {
                "quantity": cap,
                "unit_price": result.price,
                "original_unit_price": base,
                "discount_label": result.label,
                "applied_promotion": result.promotion,
                "cost_price_bgn": product.admin_price,
            },
            {
                "quantity": qty - cap,
                "unit_price": base,
                "original_unit_price": None,
                "discount_label": "",
                "applied_promotion": None,
                "cost_price_bgn": product.admin_price,
            },
        ]
    return lines


def _create_order_item(order: Order, product, line: dict) -> OrderItem:
    return OrderItem.objects.create(
        order=order,
        product=product,
        product_name=product.name,
        product_external_id=product.external_id,
        quantity=line["quantity"],
        original_unit_price=line["original_unit_price"],
        unit_price=line["unit_price"],
        line_total=line["unit_price"] * line["quantity"],
        discount_label=line["discount_label"],
        applied_promotion=line["applied_promotion"],
        # Fixes a real bug found while extracting this: this value was
        # already computed above but never actually passed through to
        # OrderItem.objects.create() before, so cost_price_bgn (and
        # therefore profit_bgn/total_profit_bgn) silently stayed None for
        # every order item ever created.
        cost_price_bgn=line["cost_price_bgn"],
    )


MANUAL_PRICE_LABEL = "Ръчна корекция"


def _manual_price_product_ids(order: Order) -> set:
    """Products with an admin-set price on this order (add-item with an
    explicit unit_price, e.g. a free gift). Those prices are a deliberate
    override - repricing must never quietly turn a free gift back into a
    paid line."""
    return set(
        order.items.filter(
            product__isnull=False, discount_label=MANUAL_PRICE_LABEL
        ).values_list("product_id", flat=True)
    )


def _pricing_context(order: Order) -> dict:
    pricing_user = order.user if order.user_id is not None else None
    active_promotions = get_active_promotions()
    return {
        "pricing_user": pricing_user,
        "active_promotions": active_promotions,
        "user_overrides": get_user_overrides(pricing_user),
        "category_descendant_map": build_promo_category_descendant_map(
            active_promotions
        ),
    }


@transaction.atomic
def apply_current_discounts_to_pending_order(order: Order) -> bool:
    """Run on confirm: re-prices each product line of a still-pending order
    with the client's *current* promotions/individual prices and keeps the
    new price only where it is cheaper. Real report (order 91): the admin
    added category promotions for a client after her order came in and
    confirmed it - the invoice went out at full price with no % shown,
    because prices were frozen at checkout and only a manual "Преизчисли"
    would have picked them up. Never raises a price (a promotion that ended
    since checkout doesn't cost the customer more) and never touches an
    admin-set manual price. Returns True if anything changed."""
    if order.status != Order.STATUS_PENDING:
        return False
    ctx = _pricing_context(order)
    manual = _manual_price_product_ids(order)

    by_product: dict = {}
    for item in order.items.select_related("product").all():
        if item.product_id is None or item.product_id in manual:
            continue
        by_product.setdefault(item.product_id, []).append(item)

    changed = False
    for items in by_product.values():
        product = items[0].product
        qty = sum(i.quantity for i in items)
        current_total = sum((i.line_total for i in items), Decimal(0))
        lines = _price_order_item_lines(
            product,
            qty,
            ctx["pricing_user"],
            ctx["active_promotions"],
            ctx["user_overrides"],
            ctx["category_descendant_map"],
        )
        new_total = sum((ln["unit_price"] * ln["quantity"] for ln in lines), Decimal(0))
        if new_total >= current_total:
            continue
        for item in items:
            item.delete()
        for line in lines:
            _create_order_item(order, product, line)
        changed = True

    if changed:
        order.refresh_from_db()
        recalc_order_total(order)
    return changed


@transaction.atomic
def reprice_pending_order(order: Order) -> Order:
    """Re-runs the exact same pricing logic used at checkout against a
    PENDING order's existing items, using whatever promotions are active
    right now — lets admin apply a promotion (or pick up one that started
    after the order was placed) before confirming, instead of the order
    being frozen forever at its original checkout-time price. Raises
    ValueError if the order isn't pending — callers translate that into a
    400, matching confirm/reject's own status guard."""
    if order.status != Order.STATUS_PENDING:
        raise ValueError("Only a pending order can be repriced.")

    ctx = _pricing_context(order)
    # Admin-set prices (free gift, manual correction) stay exactly as set.
    manual = _manual_price_product_ids(order)

    # Group by product first — the order's existing lines may already be
    # split (e.g. a max_quantity cap applied at checkout), so repricing must
    # start from the real total quantity per product, not from whatever
    # split happened to exist before.
    quantities: dict = {}
    products: dict = {}
    for item in order.items.select_related("product").all():
        if item.product_id is None or item.product_id in manual:
            continue  # deleted product / manual price — nothing to reprice
        quantities[item.product_id] = quantities.get(item.product_id, 0) + item.quantity
        products[item.product_id] = item.product

    order.items.filter(product_id__in=list(quantities)).delete()

    for product_id, qty in quantities.items():
        product = products[product_id]
        lines = _price_order_item_lines(
            product,
            qty,
            ctx["pricing_user"],
            ctx["active_promotions"],
            ctx["user_overrides"],
            ctx["category_descendant_map"],
        )
        for line in lines:
            _create_order_item(order, product, line)

    # `order` here comes from AdminOrderViewSet's prefetch_related("items"...)
    # queryset - a plain, unchained order.items.all() (as recalc_order_total
    # uses) would silently reuse that stale prefetch cache from before the
    # delete/recreate above, computing totals off the *old* items (caught by
    # an actual test: total_bgn didn't change at all after a reprice that
    # did change unit_price). refresh_from_db() clears the cache so the
    # totals reflect what's actually in the database now.
    order.refresh_from_db()
    recalc_order_total(order)
    return order


def add_item_to_pending_order(
    order: Order, product: Product, quantity: int, unit_price: Decimal | None = None
) -> Order:
    """Lets admin add a product to a still-pending order before deciding
    confirm/reject - e.g. swapping in a replacement for an out-of-stock
    item, or throwing in a free gift. Raises ValueError if the order isn't
    pending, matching confirm/reject/reprice's own guard.

    `unit_price`, when given, bypasses the pricing engine entirely as a
    deliberate manual override (e.g. unit_price=0 for a free gift) rather
    than trying to represent "free" as some kind of promotion. Left None,
    the item is priced exactly like a normal checkout line - respecting
    this customer's own promotions/overrides."""
    if order.status != Order.STATUS_PENDING:
        raise ValueError("Only a pending order can be edited.")

    if unit_price is not None:
        line = {
            "quantity": quantity,
            "unit_price": unit_price,
            "original_unit_price": None,
            "discount_label": MANUAL_PRICE_LABEL,
            "applied_promotion": None,
            "cost_price_bgn": product.admin_price,
        }
        _create_order_item(order, product, line)
    else:
        is_authenticated = order.user_id is not None
        pricing_user = order.user if is_authenticated else None
        active_promotions = get_active_promotions()
        user_overrides = get_user_overrides(pricing_user)
        category_descendant_map = build_promo_category_descendant_map(active_promotions)
        for line in _price_order_item_lines(
            product,
            quantity,
            pricing_user,
            active_promotions,
            user_overrides,
            category_descendant_map,
        ):
            _create_order_item(order, product, line)

    order.refresh_from_db()
    recalc_order_total(order)
    return order


def remove_item_from_pending_order(order: Order, item_id) -> Order:
    """The other half of add_item_to_pending_order - e.g. dropping an
    out-of-stock item before confirming. Never allowed to leave an order
    with zero items (that's what rejecting the whole order is for)."""
    if order.status != Order.STATUS_PENDING:
        raise ValueError("Only a pending order can be edited.")
    if order.items.count() <= 1:
        raise ValueError("Поръчката трябва да съдържа поне един продукт.")
    deleted, _ = order.items.filter(id=item_id).delete()
    if not deleted:
        raise ValueError("Артикулът не е намерен в тази поръчка.")

    order.refresh_from_db()
    recalc_order_total(order)
    return order


def set_pending_order_item_quantity(order: Order, item_id, quantity: int) -> Order:
    """Admin raises or lowers one line's quantity on a still-pending order
    (e.g. the customer asked for more, or only some are in stock). The line
    keeps its unit price, so a manual price or a promotion already on it is
    kept; "reprice" re-checks promotions if the new quantity should change
    them. Lowering to zero is removing, which has its own action."""
    if order.status != Order.STATUS_PENDING:
        raise ValueError("Only a pending order can be edited.")
    if quantity < 1:
        raise ValueError("Количеството трябва да е поне 1.")
    item = order.items.filter(id=item_id).first()
    if item is None:
        raise ValueError("Артикулът не е намерен в тази поръчка.")
    item.quantity = quantity
    item.line_total = item.unit_price * quantity
    item.save(update_fields=["quantity", "line_total", "updated_at"])

    order.refresh_from_db()
    recalc_order_total(order)
    return order


def _get_or_save_address(
    user,
    address_id,
    address_line,
    city,
    post_code,
    full_name,
    phone,
    *,
    is_company_order=False,
    company_name="",
    company_eik="",
    company_vat_number="",
    company_address="",
    company_mol="",
):
    """Resolve the delivery address for a speedy_address order, auto-saving
    a new one to the customer's address book (deduplicated) so it's there
    to pick again next time, without requiring an explicit "save address"
    step on checkout. For a company order, also snapshots the company
    details (EIK/VAT/MOL/registered address) onto that same Address record
    so a returning B2B customer doesn't retype them next time either."""
    company_fields = (
        {
            "is_company": True,
            "company_name": company_name or "",
            "company_eik": company_eik or "",
            "company_vat_number": company_vat_number or "",
            "company_address": company_address or "",
            "company_mol": company_mol or "",
        }
        if is_company_order
        else {}
    )

    if address_id:
        existing = Address.objects.filter(id=address_id, user=user).first()
        if existing:
            if company_fields:
                for field, val in company_fields.items():
                    setattr(existing, field, val)
                existing.save(update_fields=list(company_fields))
            return existing

    if not address_line or not city:
        return None

    match = Address.objects.filter(
        user=user, address_line=address_line, city=city, post_code=post_code or ""
    ).first()
    if match:
        if company_fields:
            for field, val in company_fields.items():
                setattr(match, field, val)
            match.save(update_fields=list(company_fields))
        return match

    existing_count = Address.objects.filter(user=user).count()
    return Address.objects.create(
        user=user,
        label=f"Адрес {existing_count + 1}",
        full_name=full_name or "",
        phone=phone or "",
        city=city,
        post_code=post_code or "",
        address_line=address_line,
        is_default=existing_count == 0,
        **company_fields,
    )


def get_pigeon_express_pickup_office_id() -> str:
    # The office picked in the admin panel wins; the env var is only the
    # fallback for before anyone has picked one.
    site_settings = SiteSettings.objects.first()
    if site_settings and site_settings.pigeon_express_pickup_office_id:
        return site_settings.pigeon_express_pickup_office_id
    return settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID


def _pigeon_express_pickup_payload() -> dict:
    office_id = get_pigeon_express_pickup_office_id()
    if not office_id:
        # PigeonExpressNotConfigured (a PigeonExpressAPIError) rather than a
        # bare ValueError - so this is caught by the same except
        # PigeonExpressAPIError handlers already in OrderCreateView.post and
        # PigeonExpressQuoteView, returning a clean 502/503 instead of an
        # unhandled 500 while PIGEON_EXPRESS_PICKUP_OFFICE_ID is still blank.
        raise PigeonExpressNotConfigured(
            "No Pigeon Express pickup office is set — pick one in the admin "
            "panel (Pigeon Express) before shipments can be quoted or created."
        )
    return {
        "pickup_type": "office",
        "pickup_office_id": office_id,
    }


def _pigeon_express_packages(
    order: Order | None = None, weight_kg: Decimal | None = None
) -> list[dict]:
    # No per-product weight/dimension fields exist yet, so there's nothing
    # to compute this from at checkout time (order=None, no items priced
    # yet) — falls back to the flat PIGEON_EXPRESS_DEFAULT_PACKAGE_* settings.
    # At confirm time (order given), an admin may have corrected any of the
    # four via AdminOrderViewSet.pigeon_express_package — each field falls
    # back to its own setting independently, so correcting just the weight
    # doesn't require also specifying dimensions. Field names (weight/
    # length/width/height, not weight_kg) confirmed against the real
    # sandbox API's 422 response — not documented in the OpenAPI excerpt.
    # weight_kg: an explicit weight to price (the checkout's per-bracket
    # price table), overriding both of the above.
    weight = (
        weight_kg
        or (order.pigeon_express_package_weight_kg if order else None)
        or Decimal(settings.PIGEON_EXPRESS_DEFAULT_PACKAGE_WEIGHT_KG)
    )
    length = (order.pigeon_express_package_length_cm if order else None) or Decimal(
        settings.PIGEON_EXPRESS_DEFAULT_PACKAGE_LENGTH_CM
    )
    width = (order.pigeon_express_package_width_cm if order else None) or Decimal(
        settings.PIGEON_EXPRESS_DEFAULT_PACKAGE_WIDTH_CM
    )
    height = (order.pigeon_express_package_height_cm if order else None) or Decimal(
        settings.PIGEON_EXPRESS_DEFAULT_PACKAGE_HEIGHT_CM
    )
    return [
        {
            "weight": float(weight),
            "length": float(length),
            "width": float(width),
            "height": float(height),
        }
    ]


def estimate_pigeon_express_weight_kg(order: Order) -> Decimal | None:
    """Best-effort total weight from each line's product specifications
    (e.g. "Тегло (кг)": "2.5", set by sync_supplier_catalog.py's free-text
    specifications JSONField — not a structured field, so this is a hint
    for the admin to review/correct via pigeon_express_package, never
    trusted directly for the real shipment. None when no item has anything
    parseable."""
    total = Decimal(0)
    found = False
    for item in order.items.select_related("product"):
        if not item.product_id or item.product is None:
            continue
        for key, value in (item.product.specifications or {}).items():
            if "тегло" not in key.lower():
                continue
            match = re.search(r"[\d.,]+", str(value))
            if not match:
                continue
            try:
                per_unit = Decimal(match.group().replace(",", "."))
            except InvalidOperation:
                continue
            total += per_unit * item.quantity
            found = True
            break
    return total.quantize(Decimal("0.01")) if found else None


def _build_pigeon_express_delivery_payload(
    *,
    shipping_method,
    pigeon_express_city_id="",
    pigeon_express_street_id="",
    pigeon_express_street_number="",
    pigeon_express_additional_info="",
    pigeon_express_office_id="",
) -> dict:
    if shipping_method == Order.SHIPPING_PIGEON_EXPRESS_ADDRESS:
        address = {"city_id": pigeon_express_city_id}
        if pigeon_express_street_id:
            address["street_id"] = pigeon_express_street_id
            if pigeon_express_street_number:
                address["street_number"] = pigeon_express_street_number
        if pigeon_express_additional_info:
            address["additional_info"] = pigeon_express_additional_info
        return {"delivery_type": "address", "delivery_address": address}
    delivery_type = (
        "locker"
        if shipping_method == Order.SHIPPING_PIGEON_EXPRESS_LOCKER
        else "office"
    )
    return {
        "delivery_type": delivery_type,
        "delivery_office_id": pigeon_express_office_id,
    }


def _pigeon_express_delivery_from_request(data: dict) -> dict:
    shipping_method = data.get("shipping_method")
    if shipping_method not in (
        Order.SHIPPING_PIGEON_EXPRESS_ADDRESS,
        Order.SHIPPING_PIGEON_EXPRESS_OFFICE,
        Order.SHIPPING_PIGEON_EXPRESS_LOCKER,
    ):
        raise ValueError("shipping_method must be one of the pigeon_express_* methods")
    return _build_pigeon_express_delivery_payload(
        shipping_method=shipping_method,
        pigeon_express_city_id=data.get("pigeon_express_city_id") or "",
        pigeon_express_street_id=data.get("pigeon_express_street_id") or "",
        pigeon_express_street_number=data.get("pigeon_express_street_number") or "",
        pigeon_express_additional_info=data.get("pigeon_express_additional_info") or "",
        pigeon_express_office_id=data.get("pigeon_express_office_id") or "",
    )


def _pigeon_express_price_bgn(quote: dict) -> Decimal:
    # Everything in this app is stored/priced in BGN internally (EUR is
    # display-only, per the currency-board peg) — convert if the courier
    # quoted in EUR, pass through unchanged if they quoted in BGN. Pigeon's
    # prices already include VAT.
    total_price = Decimal(str(quote["total_price"]))
    if quote.get("currency") == "EUR":
        return eur_to_bgn(total_price)
    return total_price.quantize(Decimal("0.01"))


def calculate_pigeon_express_quote(data: dict) -> dict:
    """Price for the default package weight — PigeonExpressQuoteView. The
    checkout shows calculate_pigeon_express_price_table instead."""
    # Validated first, so a bad shipping_method is a 400 before any Pigeon call.
    delivery = _pigeon_express_delivery_from_request(data)
    quote = get_pigeon_express_client().calculate_shipping_cost(
        pickup=_pigeon_express_pickup_payload(),
        delivery=delivery,
        packages=_pigeon_express_packages(),
    )
    return {"shipping_cost_bgn": str(_pigeon_express_price_bgn(quote))}


def calculate_pigeon_express_price_table(data: dict) -> list[dict]:
    """Pigeon's price to this destination for each weight bracket in
    settings.PIGEON_EXPRESS_PRICE_TABLE_KG — shown at checkout, since real
    order weights aren't known and the customer pays the courier on
    delivery. Each bracket is priced at its upper weight. A bracket Pigeon
    rejects (e.g. over a weight limit) is left out; raises
    PigeonExpressAPIError only if every bracket fails."""
    delivery = _pigeon_express_delivery_from_request(data)
    # Resolved here, not in the worker threads — it reads the database.
    pickup = _pigeon_express_pickup_payload()
    weights = [Decimal(w) for w in settings.PIGEON_EXPRESS_PRICE_TABLE_KG]

    def price_for(weight: Decimal):
        try:
            quote = get_pigeon_express_client().calculate_shipping_cost(
                pickup=pickup,
                delivery=delivery,
                packages=_pigeon_express_packages(weight_kg=weight),
            )
        except PigeonExpressAPIError as exc:
            return exc
        return _pigeon_express_price_bgn(quote)

    # In parallel: one Pigeon request per bracket, each ~0.3s.
    with ThreadPoolExecutor(max_workers=len(weights)) as pool:
        prices = list(pool.map(price_for, weights))

    rows = []
    previous = Decimal(0)
    for weight, price in zip(weights, prices, strict=True):
        if not isinstance(price, PigeonExpressAPIError):
            rows.append(
                {
                    "from_kg": str(previous),
                    "to_kg": str(weight),
                    "price_bgn": str(price),
                }
            )
        previous = weight
    if not rows:
        raise prices[0]
    return rows


def calculate_speedy_price_table(data: dict) -> list[dict]:
    """Speedy's price per weight bracket (same brackets as Pigeon's) to the
    chosen office or city — shown at checkout; the customer pays the courier.
    A bracket Speedy rejects is left out; raises SpeedyAPIError only if every
    bracket fails."""
    method = data.get("shipping_method")
    if method == Order.SHIPPING_SPEEDY_OFFICE and data.get("speedy_office_id"):
        where = {"office_id": str(data["speedy_office_id"])}
    elif method == Order.SHIPPING_SPEEDY_COURIER_ADDRESS and data.get("speedy_site_id"):
        where = {"site_id": str(data["speedy_site_id"])}
    else:
        raise ValueError(
            "shipping_method speedy_office needs speedy_office_id; "
            "speedy_courier_address needs speedy_site_id"
        )
    weights = [Decimal(w) for w in settings.PIGEON_EXPRESS_PRICE_TABLE_KG]

    def price_for(weight: Decimal):
        try:
            return get_speedy_client().calculate_price(weight_kg=weight, **where)
        except SpeedyAPIError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=len(weights)) as pool:
        prices = list(pool.map(price_for, weights))

    rows = []
    previous = Decimal(0)
    for weight, price in zip(weights, prices, strict=True):
        if not isinstance(price, SpeedyAPIError):
            rows.append(
                {
                    "from_kg": str(previous),
                    "to_kg": str(weight),
                    "price_bgn": str(price),
                }
            )
        previous = weight
    if not rows:
        raise prices[0]
    return rows


def create_pigeon_express_shipment_for_order(order: Order) -> None:
    """Registers the real shipment with Pigeon Express on order confirm
    (not at checkout, since final contents/totals aren't settled until
    then). No-op for non-Pigeon-Express orders, and idempotent — safe to
    call again on a retry, never double-ships an already-shipped order.
    Raises PigeonExpressAPIError on failure — callers decide whether that
    should block confirmation (see AdminOrderViewSet.confirm, which does
    not let it)."""
    if order.shipping_method not in (
        Order.SHIPPING_PIGEON_EXPRESS_ADDRESS,
        Order.SHIPPING_PIGEON_EXPRESS_OFFICE,
        Order.SHIPPING_PIGEON_EXPRESS_LOCKER,
    ):
        return
    if order.pigeon_express_reference_number:
        return
    client = get_pigeon_express_client()
    delivery = _build_pigeon_express_delivery_payload(
        shipping_method=order.shipping_method,
        pigeon_express_city_id=order.pigeon_express_city_id,
        pigeon_express_street_id=order.pigeon_express_street_id,
        pigeon_express_street_number=order.pigeon_express_street_number,
        pigeon_express_additional_info=order.pigeon_express_additional_info,
        pigeon_express_office_id=order.pigeon_express_office_id,
    )
    data = client.create_shipment(
        receiver_name=order.customer_name or order.customer_email,
        receiver_phone=order.customer_phone,
        receiver_email=order.customer_email,
        pickup=_pigeon_express_pickup_payload(),
        delivery=delivery,
        packages=_pigeon_express_packages(order),
        # "description" confirmed against the real sandbox API's 422
        # response — "name" (a reasonable guess) is rejected; not
        # documented in the OpenAPI excerpt.
        inventory_items=[
            {"description": item.product_name, "quantity": item.quantity}
            for item in order.items.all()
        ],
        external_reference=order.number,
        note=order.notes[:1000],
        # The customer pays the courier for shipping on delivery — it isn't
        # part of the order total (see create_order).
        who_pays="receiver",
        # "Наложен платеж": the courier also collects the order total for
        # the products. In EUR — Bulgaria's currency since 2026, and the
        # currency Pigeon quotes in (their docs don't name cod_amount's).
        service_codes=(
            {"cod_amount": float(bgn_to_eur(order.total_bgn))}
            if order.payment_method == Order.PAYMENT_CASH_ON_DELIVERY
            else None
        ),
    )
    order.pigeon_express_reference_number = data["reference_number"]
    order.pigeon_express_status = data.get("status") or ""
    if data.get("label_pdf"):
        pdf_bytes = base64.b64decode(data["label_pdf"])
        order.pigeon_express_label_pdf.save(
            f"{data['reference_number']}.pdf", ContentFile(pdf_bytes), save=False
        )
    order.save(
        update_fields=[
            "pigeon_express_reference_number",
            "pigeon_express_status",
            "pigeon_express_label_pdf",
            "updated_at",
        ]
    )


def create_speedy_shipment_for_order(order: Order) -> None:
    """Registers the Speedy waybill on order confirm. No-op for non-Speedy
    orders, already-shipped orders and the mock client (dev/test). Raises
    SpeedyAPIError on failure — AdminOrderViewSet.confirm reports it as a
    notification instead of blocking the confirmation."""
    if order.shipping_method not in (
        Order.SHIPPING_SPEEDY_OFFICE,
        Order.SHIPPING_SPEEDY_COURIER_ADDRESS,
    ):
        return
    if order.speedy_waybill_number:
        return
    try:
        data = get_speedy_client().create_shipment(
            order,
            weight_kg=order.pigeon_express_package_weight_kg
            or Decimal(settings.PIGEON_EXPRESS_DEFAULT_PACKAGE_WEIGHT_KG),
        )
    except NotImplementedError:
        return
    order.speedy_waybill_number = data["waybill"]
    order.speedy_label_pdf.save(
        f"{data['waybill']}.pdf", ContentFile(data["label_pdf"]), save=False
    )
    order.save(
        update_fields=["speedy_waybill_number", "speedy_label_pdf", "updated_at"]
    )


# Pigeon Express's bulk track endpoint takes at most 100 references.
PIGEON_EXPRESS_TRACK_BATCH_SIZE = 100
# Shipments stop being polled once delivered, cancelled, or this old —
# anything still undelivered after that needs a human, not another poll.
PIGEON_EXPRESS_TRACK_MAX_AGE_DAYS = 60
PIGEON_EXPRESS_FINAL_STATUS_CODES = ("shipment_cancelled",)


def _apply_pigeon_express_tracking(order: Order, info: dict) -> None:
    order.pigeon_express_status = info.get("status") or ""
    order.pigeon_express_status_code = info.get("status_code") or ""
    order.pigeon_express_expected_delivery_at = parse_datetime(
        info.get("expected_delivery_date") or ""
    )
    order.pigeon_express_delivered_at = parse_datetime(info.get("delivery_date") or "")
    order.pigeon_express_tracking = [
        {
            "status": event.get("status") or "",
            "status_code": event.get("status_code") or "",
            "created_at": event.get("created_at") or "",
        }
        for event in info.get("tracking") or []
    ]
    order.pigeon_express_tracking_updated_at = timezone.now()
    stage = _pigeon_express_stage(order)
    notify = PIGEON_EXPRESS_NOTIFY_STAGES.index(
        stage
    ) > PIGEON_EXPRESS_NOTIFY_STAGES.index(order.pigeon_express_notified_stage)
    if notify:
        order.pigeon_express_notified_stage = stage
    order.save(
        update_fields=[
            "pigeon_express_status",
            "pigeon_express_status_code",
            "pigeon_express_expected_delivery_at",
            "pigeon_express_delivered_at",
            "pigeon_express_tracking",
            "pigeon_express_tracking_updated_at",
            "pigeon_express_notified_stage",
            "updated_at",
        ]
    )
    # Only the latest stage reached is emailed — if a poll finds the parcel
    # already delivered, the customer gets "delivered", not three emails.
    if notify and order.customer_email:
        send_customer_shipping_update_email(order, stage)


# Customer email stages, in order. "" = nothing sent yet. Pigeon's docs
# don't list every status code; these are the ones they document:
# shipment_accepted_in_office = handed in at our drop-off office,
# shipment_in_delivery = on its way to the customer. Delivered is taken
# from delivery_date, not a code.
PIGEON_EXPRESS_NOTIFY_STAGES = ("", "shipped", "in_delivery", "delivered")
# Shipment went wrong (returned, cancelled, never collected) — no cheerful
# "on its way" email; the admin sees the status on the orders page.
PIGEON_EXPRESS_PROBLEM_STATUS_CODES = (
    "shipment_cancelled",
    "shipment_returning_to_sender",
    "shipment_untracked",
)


def _pigeon_express_stage(order: Order) -> str:
    if order.pigeon_express_delivered_at:
        return "delivered"
    if order.pigeon_express_status_code in PIGEON_EXPRESS_PROBLEM_STATUS_CODES:
        return ""
    codes = {event["status_code"] for event in order.pigeon_express_tracking}
    codes.add(order.pigeon_express_status_code)
    if "shipment_in_delivery" in codes:
        return "in_delivery"
    if "shipment_accepted_in_office" in codes:
        return "shipped"
    return ""


def refresh_pigeon_express_tracking() -> int:
    """Pulls the latest status for every still-in-transit Pigeon Express
    shipment (bulk endpoint, 100 per request) and stores it on the order.
    Returns how many orders were updated. Raises PigeonExpressAPIError on
    failure; orders already updated in earlier batches stay updated."""
    cutoff = timezone.now() - timedelta(days=PIGEON_EXPRESS_TRACK_MAX_AGE_DAYS)
    orders_by_reference = {
        order.pigeon_express_reference_number: order
        for order in Order.objects.exclude(pigeon_express_reference_number="")
        .filter(pigeon_express_delivered_at__isnull=True, created_at__gte=cutoff)
        .exclude(pigeon_express_status_code__in=PIGEON_EXPRESS_FINAL_STATUS_CODES)
    }
    if not orders_by_reference:
        return 0
    client = get_pigeon_express_client()
    references = list(orders_by_reference)
    updated = 0
    for start in range(0, len(references), PIGEON_EXPRESS_TRACK_BATCH_SIZE):
        batch = references[start : start + PIGEON_EXPRESS_TRACK_BATCH_SIZE]
        results = client.bulk_track_shipments(batch)
        for reference, info in results.items():
            order = orders_by_reference.get(reference)
            if order is None or not info.get("found"):
                continue
            _apply_pigeon_express_tracking(order, info)
            updated += 1
    return updated


class UnpricedProductError(Exception):
    """An order line names a product with no price (see sellable_q)."""


@transaction.atomic
def create_order(
    *,
    user,
    customer_email,
    customer_name="",
    customer_phone="",
    notes="",
    items,
    address_id=None,
    shipping_method="",
    delivery_address_line="",
    delivery_city="",
    delivery_post_code="",
    speedy_office_id="",
    speedy_site_id="",
    speedy_site_name="",
    speedy_street_id="",
    speedy_street_name="",
    speedy_street_number="",
    speedy_additional_info="",
    pigeon_express_city_id="",
    pigeon_express_street_id="",
    pigeon_express_street_name="",
    pigeon_express_street_number="",
    pigeon_express_additional_info="",
    pigeon_express_office_id="",
    payment_method=Order.PAYMENT_CASH_ON_DELIVERY,
    coupon_code="",
    is_company_order=False,
    company_name="",
    company_eik="",
    company_vat_number="",
    company_address="",
    company_mol="",
) -> Order:
    is_authenticated = user is not None and user.is_authenticated

    address = None
    if is_authenticated and shipping_method == Order.SHIPPING_SPEEDY_ADDRESS:
        address = _get_or_save_address(
            user,
            address_id,
            delivery_address_line,
            delivery_city,
            delivery_post_code,
            customer_name,
            customer_phone,
            is_company_order=bool(is_company_order),
            company_name=company_name,
            company_eik=company_eik,
            company_vat_number=company_vat_number,
            company_address=company_address,
            company_mol=company_mol,
        )

    # Validated up front (before touching the DB further) so a bad/used code
    # fails the whole request with a clear message rather than silently
    # creating an undiscounted order.
    coupon = None
    if coupon_code:
        coupon = get_valid_coupon(coupon_code, user)

    # Speedy shipping isn't charged at checkout (the customer pays the
    # courier on delivery), so shipping_cost stays 0 for every speedy_* method.
    speedy_office_name = ""
    shipping_cost = Decimal(0)
    if shipping_method == Order.SHIPPING_SPEEDY_OFFICE:
        office = get_speedy_client().get_office(speedy_office_id)
        speedy_office_name = office.name if office else ""

    # Pigeon Express IS wired up for real — unlike Speedy above, this
    # actually charges the courier's real quoted price. city_name/
    # office_name are resolved here (not trusted from client input) via the
    # same lookups the serializer already used to validate the id exists.
    pigeon_express_city_name = ""
    pigeon_express_office_name = ""
    if shipping_method in (
        Order.SHIPPING_PIGEON_EXPRESS_ADDRESS,
        Order.SHIPPING_PIGEON_EXPRESS_OFFICE,
        Order.SHIPPING_PIGEON_EXPRESS_LOCKER,
    ):
        pe_client = get_pigeon_express_client()
        if shipping_method == Order.SHIPPING_PIGEON_EXPRESS_ADDRESS:
            city = pe_client.get_city(pigeon_express_city_id)
            pigeon_express_city_name = city["name"] if city else ""
        else:
            office = pe_client.get_office(pigeon_express_office_id)
            pigeon_express_office_name = office["name"] if office else ""
        # No shipping_cost: the real weight isn't known at checkout, so the
        # customer pays Pigeon directly on delivery (the shipment is created
        # with who_pays="receiver"); checkout shows Pigeon's per-weight
        # prices instead (calculate_pigeon_express_price_table).

    order = Order.objects.create(
        number=Order.generate_number(),
        user=user if is_authenticated else None,
        customer_email=customer_email,
        customer_name=customer_name or "",
        customer_phone=customer_phone or "",
        is_company_order=bool(is_company_order),
        company_name=company_name or "",
        company_eik=company_eik or "",
        company_vat_number=company_vat_number or "",
        company_address=company_address or "",
        company_mol=company_mol or "",
        notes=notes or "",
        status=Order.STATUS_PENDING,
        address=address,
        shipping_method=shipping_method or "",
        payment_method=payment_method or Order.PAYMENT_CASH_ON_DELIVERY,
        delivery_address_line=delivery_address_line or "",
        delivery_city=delivery_city or "",
        delivery_post_code=delivery_post_code or "",
        speedy_office_id=speedy_office_id or "",
        speedy_office_name=speedy_office_name,
        speedy_site_id=speedy_site_id or "",
        speedy_site_name=speedy_site_name or "",
        speedy_street_id=speedy_street_id or "",
        speedy_street_name=speedy_street_name or "",
        speedy_street_number=speedy_street_number or "",
        speedy_additional_info=speedy_additional_info or "",
        pigeon_express_city_id=pigeon_express_city_id or "",
        pigeon_express_city_name=pigeon_express_city_name,
        pigeon_express_street_id=pigeon_express_street_id or "",
        pigeon_express_street_name=pigeon_express_street_name or "",
        pigeon_express_street_number=pigeon_express_street_number or "",
        pigeon_express_additional_info=pigeon_express_additional_info or "",
        pigeon_express_office_id=pigeon_express_office_id or "",
        pigeon_express_office_name=pigeon_express_office_name,
        shipping_cost_bgn=shipping_cost,
        # Snapshot now, frozen forever — later VAT_RATE_PERCENT changes never
        # touch existing orders (recalc_order_total reuses this, not settings).
        # Always the full rate: every order is placed with VAT. The rate was
        # once taken from the client's prices_include_vat flag, which let any
        # API caller pay 20% less and get a 0%-VAT invoice.
        vat_rate_percent=settings.VAT_RATE_PERCENT,
    )

    # Fetched once for the whole order, not once per line item — same N+1
    # avoidance as the product list endpoints.
    pricing_user = user if is_authenticated else None
    active_promotions = get_active_promotions()
    user_overrides = get_user_overrides(pricing_user)
    category_descendant_map = build_promo_category_descendant_map(active_promotions)

    for raw in items:
        product = None
        if raw.get("product_id"):
            product = Product.objects.filter(id=raw["product_id"]).first()
        elif raw.get("product_external_id"):
            product = Product.objects.filter(
                external_id=raw["product_external_id"]
            ).first()
        if not product:
            continue
        if not get_base_price(product):
            # Hidden from customers (pricing.services.sellable_q), but a
            # stale cart or a direct API call could still send it; it would
            # otherwise be ordered at 0,00.
            raise UnpricedProductError(
                f"Продуктът „{product.name}“ в момента няма цена и не може "
                "да бъде поръчан. Махнете го от количката."
            )
        qty = raw.get("quantity") or 1

        # The frontend never gets to name a price — it's always recomputed
        # here from the product + the customer's own pricing rules.
        lines = _price_order_item_lines(
            product,
            qty,
            pricing_user,
            active_promotions,
            user_overrides,
            category_descendant_map,
        )
        for line in lines:
            _create_order_item(order, product, line)
    if coupon is not None:
        subtotal_for_coupon = sum(
            (item.line_total for item in order.items.all()), Decimal(0)
        )
        # Checked here (not just at the earlier get_valid_coupon call)
        # because the real subtotal isn't known until the items are priced —
        # raising inside the atomic transaction rolls the whole order back
        # rather than silently dropping the coupon.
        check_min_order_amount(coupon, subtotal_for_coupon)
        discount = calculate_coupon_discount(coupon, subtotal_for_coupon)
        order.coupon = coupon
        order.coupon_code = coupon.code
        order.coupon_discount_bgn = discount
        order.save(
            update_fields=["coupon", "coupon_code", "coupon_discount_bgn", "updated_at"]
        )
        # Redeemed only once the order genuinely exists — never a half-used
        # coupon left behind by an order that then fails to save.
        redeem_coupon(coupon, user, order)

    recalc_order_total(order)
    OrderNotification.objects.create(
        order=order, message=f"Нова поръчка {order.number}"
    )
    send_admin_order_email(order)
    return order
