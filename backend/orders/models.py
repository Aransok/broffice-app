import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models

from common.models import TimeStampedModel
from common.storage import private_storage


class OrderNumberSequence(TimeStampedModel):
    """Singleton row (exactly one, created by this model's own migration)
    backing Order.generate_number()'s plain incrementing numbers (Order
    #1, #2, #3...). A dedicated counter incremented inside an atomic
    transaction with select_for_update() is safe under concurrent
    checkouts — unlike a naive Order.objects.count() + 1, where two
    simultaneous orders could both read the same count before either
    saves, minting the same number twice. Orders created before this
    existed keep their old ORD-xxxxxxxxxx numbers untouched; numbering
    starts fresh from 1 going forward, by design (confirmed with the
    client rather than migrating real historical order/invoice numbers).

    Looked up via .first() rather than a fixed pk - TimeStampedModel's id
    is a random UUID, not an integer, so there's no fixed pk value to
    target; being a genuine singleton (only ever one row) makes .first()
    under select_for_update() just as safe."""

    last_value = models.PositiveIntegerField(default=0)

    @classmethod
    def next_value(cls) -> int:
        seq = cls.objects.select_for_update().first()
        seq.last_value += 1
        seq.save(update_fields=["last_value"])
        return seq.last_value


class Order(TimeStampedModel):
    STATUS_PENDING = "pending"
    STATUS_CONFIRMED = "confirmed"
    STATUS_REJECTED = "rejected"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_CONFIRMED, "Confirmed"),
        (STATUS_REJECTED, "Rejected"),
    ]

    SHIPPING_SPEEDY_ADDRESS = "speedy_address"
    SHIPPING_SPEEDY_OFFICE = "speedy_office"
    SHIPPING_SPEEDY_COURIER_ADDRESS = "speedy_courier_address"
    SHIPPING_PIGEON_EXPRESS_ADDRESS = "pigeon_express_address"
    SHIPPING_PIGEON_EXPRESS_OFFICE = "pigeon_express_office"
    SHIPPING_PIGEON_EXPRESS_LOCKER = "pigeon_express_locker"
    SHIPPING_METHOD_CHOICES = [
        (SHIPPING_SPEEDY_ADDRESS, "Вътрешен транспорт (BRoffice)"),
        (SHIPPING_SPEEDY_OFFICE, "До офис на Спиди"),
        (SHIPPING_SPEEDY_COURIER_ADDRESS, "Доставка до адрес (Speedy)"),
        (SHIPPING_PIGEON_EXPRESS_ADDRESS, "Доставка до адрес (Pigeon Express)"),
        (SHIPPING_PIGEON_EXPRESS_OFFICE, "До офис на Pigeon Express"),
        (SHIPPING_PIGEON_EXPRESS_LOCKER, "До автомат на Pigeon Express"),
    ]

    PAYMENT_CASH_ON_DELIVERY = "cash_on_delivery"
    PAYMENT_BANK_TRANSFER = "bank_transfer"
    PAYMENT_METHOD_CHOICES = [
        (PAYMENT_CASH_ON_DELIVERY, "Наложен платеж"),
        (PAYMENT_BANK_TRANSFER, "Плащане по банков път"),
    ]

    number = models.CharField(max_length=32, unique=True, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        related_name="orders",
        on_delete=models.SET_NULL,
    )
    customer_email = models.EmailField()
    customer_name = models.CharField(max_length=255, blank=True, default="")
    customer_phone = models.CharField(max_length=64, blank=True, default="")

    # Company/B2B order details — snapshot at order time (same "never
    # recompute historical orders" rule as the money fields below), never
    # sourced from a mutable profile, so a later profile edit can't silently
    # change an already-placed order's invoice details.
    is_company_order = models.BooleanField(default=False)
    company_name = models.CharField(max_length=255, blank=True, default="")
    company_eik = models.CharField(max_length=32, blank=True, default="")
    company_vat_number = models.CharField(max_length=32, blank=True, default="")
    company_address = models.CharField(max_length=512, blank=True, default="")
    company_mol = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True
    )
    # subtotal (items, excl. VAT) + shipping -> vat_amount -> total, all snapshot
    # at order time so a later VAT_RATE_PERCENT/setting change never rewrites history.
    subtotal_bgn = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    vat_rate_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    vat_amount_bgn = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total_bgn = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    notes = models.TextField(blank=True, default="")
    reject_reason = models.TextField(blank=True, default="")

    address = models.ForeignKey(
        "accounts.Address",
        null=True,
        blank=True,
        related_name="orders",
        on_delete=models.SET_NULL,
    )
    shipping_method = models.CharField(
        max_length=32, choices=SHIPPING_METHOD_CHOICES, blank=True, default=""
    )
    payment_method = models.CharField(
        max_length=32, choices=PAYMENT_METHOD_CHOICES, default=PAYMENT_CASH_ON_DELIVERY
    )
    delivery_address_line = models.CharField(max_length=512, blank=True, default="")
    delivery_city = models.CharField(max_length=128, blank=True, default="")
    delivery_post_code = models.CharField(max_length=16, blank=True, default="")
    speedy_office_id = models.CharField(max_length=64, blank=True, default="")
    speedy_office_name = models.CharField(max_length=255, blank=True, default="")
    # Speedy's own address delivery (speedy_courier_address): site = city.
    speedy_site_id = models.CharField(max_length=64, blank=True, default="")
    speedy_site_name = models.CharField(max_length=255, blank=True, default="")
    speedy_street_id = models.CharField(max_length=64, blank=True, default="")
    speedy_street_name = models.CharField(max_length=255, blank=True, default="")
    speedy_street_number = models.CharField(max_length=64, blank=True, default="")
    speedy_additional_info = models.CharField(max_length=255, blank=True, default="")
    # Set on confirm for speedy_office orders once the real waybill exists
    # (see create_speedy_shipment_for_order).
    speedy_waybill_number = models.CharField(
        max_length=64, blank=True, default="", db_index=True
    )
    speedy_label_pdf = models.FileField(
        upload_to="speedy-labels/", storage=private_storage, null=True, blank=True
    )
    # Courier's price incl. VAT — added to the total as-is, not taxed again
    # (see recalc_order_total).
    shipping_cost_bgn = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Pigeon Express delivery details — structured (not free text) because
    # their calculate/create-shipment APIs require real city_id/street_id,
    # unlike Speedy's free-text delivery_address_line/city/post_code above.
    # Only populated when shipping_method starts with "pigeon_express_".
    # Either street_id or additional_info (min 3 chars) is required by
    # their API — validated in the order-creation service, not at the DB
    # level (same style as the rest of this model).
    pigeon_express_city_id = models.CharField(max_length=32, blank=True, default="")
    pigeon_express_city_name = models.CharField(max_length=255, blank=True, default="")
    pigeon_express_street_id = models.CharField(max_length=32, blank=True, default="")
    pigeon_express_street_name = models.CharField(
        max_length=255, blank=True, default=""
    )
    pigeon_express_street_number = models.CharField(
        max_length=32, blank=True, default=""
    )
    pigeon_express_additional_info = models.CharField(
        max_length=255, blank=True, default=""
    )
    pigeon_express_office_id = models.CharField(max_length=32, blank=True, default="")
    pigeon_express_office_name = models.CharField(
        max_length=255, blank=True, default=""
    )
    # Set only once admin confirms the order and a real shipment is
    # registered with Pigeon Express (see create_pigeon_express_shipment_for_order)
    # — blank until then, same as Invoice not existing until confirm either.
    pigeon_express_reference_number = models.CharField(
        max_length=64, blank=True, default="", db_index=True
    )
    pigeon_express_label_pdf = models.FileField(
        upload_to="pigeon-express-labels/",
        storage=private_storage,
        null=True,
        blank=True,
    )
    # Latest tracking snapshot from Pigeon Express. They have no webhooks,
    # so refresh_pigeon_express_tracking (hourly Celery Beat task) polls for
    # it. delivered_at is Pigeon's own delivery_date, the reliable
    # "delivered" signal — their status codes aren't a closed documented list.
    pigeon_express_status = models.CharField(max_length=255, blank=True, default="")
    pigeon_express_status_code = models.CharField(max_length=64, blank=True, default="")
    pigeon_express_expected_delivery_at = models.DateTimeField(null=True, blank=True)
    pigeon_express_delivered_at = models.DateTimeField(null=True, blank=True)
    # Status history: [{status, status_code, created_at}], oldest first.
    pigeon_express_tracking = models.JSONField(default=list, blank=True)
    pigeon_express_tracking_updated_at = models.DateTimeField(null=True, blank=True)
    # Last shipping-update email sent to the customer ("shipped",
    # "in_delivery" or "delivered") — so each one goes out exactly once.
    pigeon_express_notified_stage = models.CharField(
        max_length=16, blank=True, default=""
    )
    # Package facts for the real shipment — null until an admin sets them
    # (see AdminOrderViewSet.pigeon_express_package); _pigeon_express_packages()
    # falls back to the PIGEON_EXPRESS_DEFAULT_PACKAGE_* settings per-field
    # for whichever of these are still null. No per-product weight/dimension
    # fields exist yet, so this can only ever be a best-effort admin
    # correction, never fully automatic.
    pigeon_express_package_weight_kg = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True
    )
    pigeon_express_package_length_cm = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True
    )
    pigeon_express_package_width_cm = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True
    )
    pigeon_express_package_height_cm = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True
    )
    # Snapshot, same as everything else above — a coupon's value could
    # change (it can't, single-use, but this stays consistent with the
    # "never recompute historical orders" rule regardless) and deleting the
    # Coupon later must never touch this order's own recorded numbers.
    coupon = models.ForeignKey(
        "coupons.Coupon",
        null=True,
        blank=True,
        related_name="orders",
        on_delete=models.SET_NULL,
    )
    coupon_code = models.CharField(max_length=32, blank=True, default="")
    coupon_discount_bgn = models.DecimalField(
        max_digits=12, decimal_places=2, default=0
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.number

    @staticmethod
    def generate_number() -> str:
        return str(OrderNumberSequence.next_value())

    @property
    def delivery_address_display(self) -> str:
        # BRoffice orders carry the whole address in one free-text line, so
        # city/post code are usually empty - join only what's there.
        place = f"{self.delivery_city} {self.delivery_post_code}".strip()
        return ", ".join(part for part in (self.delivery_address_line, place) if part)

    @property
    def shipping_paid_on_delivery(self) -> bool:
        # Pigeon orders placed since shipping stopped being charged at
        # checkout — the customer pays the courier (older ones carry a cost).
        return (
            self.shipping_method
            in (
                self.SHIPPING_PIGEON_EXPRESS_ADDRESS,
                self.SHIPPING_PIGEON_EXPRESS_OFFICE,
                self.SHIPPING_PIGEON_EXPRESS_LOCKER,
                self.SHIPPING_SPEEDY_OFFICE,
                self.SHIPPING_SPEEDY_COURIER_ADDRESS,
            )
            and not self.shipping_cost_bgn
        )

    @property
    def delivery_destination_display(self) -> str:
        """Where the order goes — office name or address — for whichever
        shipping method it uses. Shared by the order emails."""
        if self.shipping_method == self.SHIPPING_SPEEDY_OFFICE:
            return self.speedy_office_name
        if self.shipping_method == self.SHIPPING_SPEEDY_COURIER_ADDRESS:
            street = f"{self.speedy_street_name} {self.speedy_street_number}".strip()
            return ", ".join(
                part
                for part in (street, self.speedy_additional_info, self.speedy_site_name)
                if part
            )
        if self.shipping_method in (
            self.SHIPPING_PIGEON_EXPRESS_OFFICE,
            self.SHIPPING_PIGEON_EXPRESS_LOCKER,
        ):
            return self.pigeon_express_office_name
        if self.shipping_method == self.SHIPPING_PIGEON_EXPRESS_ADDRESS:
            street = (
                f"{self.pigeon_express_street_name} "
                f"{self.pigeon_express_street_number}".strip()
            )
            return ", ".join(
                part
                for part in (
                    street,
                    self.pigeon_express_additional_info,
                    self.pigeon_express_city_name,
                )
                if part
            )
        return self.delivery_address_display

    @property
    def total_profit_bgn(self) -> Decimal | None:
        # None (not zero) when no line has a recorded cost — e.g. orders
        # placed before cost_price_bgn existed, or products with no
        # admin_price set — so the UI can tell "no cost data" from "broke even".
        profits = [
            item.profit_bgn for item in self.items.all() if item.profit_bgn is not None
        ]
        if not profits:
            return None
        return sum(profits, Decimal(0))


class OrderItem(TimeStampedModel):
    order = models.ForeignKey(Order, related_name="items", on_delete=models.CASCADE)
    product = models.ForeignKey(
        "products.Product",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="order_items",
    )
    product_name = models.CharField(max_length=512)
    product_external_id = models.CharField(max_length=64, blank=True, default="")
    product_sku = models.CharField(max_length=128, blank=True, default="")
    quantity = models.PositiveIntegerField(default=1)
    # unit_price is what was actually charged (after any discount); original_unit_price
    # is the pre-discount base price, kept only so invoices can show "was / now".
    # Both are permanent snapshots — never recomputed from current product data.
    original_unit_price = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)
    line_total = models.DecimalField(max_digits=12, decimal_places=2)
    # Snapshot of Product.admin_price (reseller/cost price) at order-creation
    # time — same "never recompute historical orders" rule as unit_price
    # above. Null when the product had no admin_price set, or for orders
    # placed before this field existed; profit_bgn below stays None in that
    # case rather than pretending the cost was 0.
    cost_price_bgn = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    discount_label = models.CharField(max_length=255, blank=True, default="")
    # Which Promotion (if any) actually won the price for this line, captured
    # at order-creation time — used to retire single-item "+ Промоция"
    # quick-adds once the order confirming their use goes through, rather
    # than re-deriving "which promo was used" later from mutable state.
    # SET_NULL so deleting a promotion later never breaks a historical order.
    applied_promotion = models.ForeignKey(
        "promotions.Promotion",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="order_items",
    )

    def __str__(self) -> str:
        return f"{self.product_name} x{self.quantity}"

    @property
    def profit_bgn(self) -> Decimal | None:
        if self.cost_price_bgn is None:
            return None
        return (self.unit_price - self.cost_price_bgn) * self.quantity


class OrderNotification(TimeStampedModel):
    order = models.ForeignKey(
        Order, related_name="notifications", on_delete=models.CASCADE
    )
    is_read = models.BooleanField(default=False)
    message = models.CharField(max_length=512, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Notification {self.order.number}"


class Invoice(TimeStampedModel):
    """Structure only for now (spec #11/#23) — PDF generation lands in Phase 6.

    Deliberately thin: every money/product fact an invoice needs to print
    already lives on the immutable Order/OrderItem snapshot, so this model
    doesn't duplicate it. It exists to hold the invoice's own sequential
    number (distinct from the order number, per BG accounting convention)
    and, later, the generated PDF file.
    """

    order = models.OneToOneField(
        Order, related_name="invoice", on_delete=models.CASCADE
    )
    number = models.CharField(max_length=32, unique=True, db_index=True)
    issued_at = models.DateTimeField(auto_now_add=True)
    pdf_file = models.FileField(
        upload_to="invoices/", storage=private_storage, null=True, blank=True
    )

    def __str__(self) -> str:
        return self.number

    @staticmethod
    def generate_number() -> str:
        return f"INV-{uuid.uuid4().hex[:10].upper()}"


class CreditNote(TimeStampedModel):
    """DB foundation only (spec #24) — full refund/credit workflow is future
    work. Mirrors Invoice's snapshot philosophy: amount/reason are the only
    facts that don't already live elsewhere, everything else traces back to
    the original invoice/order."""

    invoice = models.ForeignKey(
        Invoice, related_name="credit_notes", on_delete=models.CASCADE
    )
    number = models.CharField(max_length=32, unique=True, db_index=True)
    issued_at = models.DateTimeField(auto_now_add=True)
    amount_bgn = models.DecimalField(max_digits=12, decimal_places=2)
    reason = models.TextField(blank=True, default="")
    pdf_file = models.FileField(
        upload_to="credit-notes/", storage=private_storage, null=True, blank=True
    )

    def __str__(self) -> str:
        return self.number

    @staticmethod
    def generate_number() -> str:
        return f"CN-{uuid.uuid4().hex[:10].upper()}"


class EmailLog(TimeStampedModel):
    TYPE_ADMIN_ORDER = "admin_order"
    TYPE_CUSTOMER_INVOICE = "customer_invoice"
    TYPE_ADMIN_CONFIRMATION = "admin_confirmation"
    TYPE_CUSTOMER_REJECTION = "customer_rejection"
    TYPE_CUSTOMER_SHIPPING_UPDATE = "customer_shipping_update"
    TYPE_CHOICES = [
        (TYPE_ADMIN_ORDER, "Admin order"),
        (TYPE_CUSTOMER_INVOICE, "Customer invoice"),
        (TYPE_ADMIN_CONFIRMATION, "Admin confirmation"),
        (TYPE_CUSTOMER_REJECTION, "Customer rejection"),
        (TYPE_CUSTOMER_SHIPPING_UPDATE, "Customer shipping update"),
    ]

    STATUS_SENT = "sent"
    STATUS_FAILED = "failed"
    STATUS_PENDING = "pending"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_SENT, "Sent"),
        (STATUS_FAILED, "Failed"),
    ]

    order = models.ForeignKey(Order, related_name="emails", on_delete=models.CASCADE)
    email_type = models.CharField(max_length=32, choices=TYPE_CHOICES)
    to_address = models.EmailField()
    subject = models.CharField(max_length=512, blank=True, default="")
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING
    )
    body_preview = models.TextField(blank=True, default="")
    error = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"{self.email_type} → {self.to_address}"
