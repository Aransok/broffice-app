from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import pytest
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.test import Client
from rest_framework.test import APIClient

from categories.models import Category
from common.currency import bgn_to_eur, format_eur
from core.models import SiteSettings
from orders.models import Order
from products.models import Product, ProductImage
from shipping.pigeon_express import PigeonExpressAPIError


@contextmanager
def mock_pigeon_express_client(**method_returns):
    """Patches shipping.pigeon_express.PigeonExpressClient (the one place
    every call site — views, serializers, orders/services — ultimately
    resolves through get_pigeon_express_client()) so a test never hits the
    real network, regardless of which module's own copy of the factory
    function actually runs."""
    client = MagicMock()
    for name, value in method_returns.items():
        getattr(client, name).return_value = value
    with patch("shipping.pigeon_express.PigeonExpressClient", return_value=client):
        yield client


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def admin_user(db):
    return User.objects.create_user(
        username="admin", password="adminpass", is_staff=True, is_superuser=True
    )


@pytest.fixture
def sample_product(db):
    cat = Category.objects.create(
        external_id="1", slug="test-cat", name="Test Category"
    )
    return Product.objects.create(
        external_id="272",
        slug="test-product",
        name="Test Product",
        category=cat,
        price_bgn="1.35",
        client_price="1.35",
        admin_price="1.00",
    )


@pytest.mark.django_db
def test_public_config(api_client):
    resp = api_client.get("/api/v1/config/")
    assert resp.status_code == 200
    assert resp.data["vat_rate_percent"] == "20.00"
    assert resp.data["prices_include_vat"] is False
    assert resp.data["company_name"] == "БРАЯ 2020 ЕООД"
    assert resp.data["company_eik"] == "206313018"
    # No VAT number configured -> never a placeholder or invented value.
    assert resp.data["company_vat_number"] == ""


@pytest.mark.django_db
def test_home_sections_best_sellers_from_confirmed_orders_only(
    api_client, admin_user, sample_product
):
    cat = Category.objects.filter(external_id="1").first()
    other = Product.objects.create(
        external_id="273",
        slug="other-product",
        name="Other Product",
        category=cat,
        price_bgn="5.00",
        client_price="5.00",
    )

    # sample_product: a confirmed order for qty 3 -> should count as a best seller.
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 3}],
        },
        format="json",
    )
    number = resp.data["number"]
    api_client.force_authenticate(user=admin_user)
    api_client.post(f"/api/v1/admin/orders/{number}/confirm/")
    api_client.force_authenticate(user=None)

    # other: a pending (never confirmed) order -> must NOT count as a best seller.
    api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer2@example.com",
            "items": [{"product_id": str(other.id), "quantity": 10}],
        },
        format="json",
    )

    resp = api_client.get("/api/v1/home-sections/")
    assert resp.status_code == 200
    best_seller_ids = {p["external_id"] for p in resp.data["best_sellers"]}
    assert "272" in best_seller_ids
    assert "273" not in best_seller_ids

    new_ids = {p["external_id"] for p in resp.data["new_products"]}
    assert "272" in new_ids and "273" in new_ids


@pytest.mark.django_db
def test_home_sections_promotions_from_active_promotions(api_client, sample_product):
    from promotions.models import Promotion

    Promotion.objects.create(
        name="Product promo",
        discount_type="percent",
        value="10.00",
        scope="product",
        product=sample_product,
    )
    resp = api_client.get("/api/v1/home-sections/")
    assert resp.status_code == 200
    promo_ids = {p["external_id"] for p in resp.data["promotions"]}
    assert "272" in promo_ids


@pytest.mark.django_db
def test_pages_seeded_and_public(api_client):
    resp = api_client.get("/api/v1/pages/about-us/")
    assert resp.status_code == 200
    assert resp.data["title"] == "За нас"
    assert "БРАЯ 2020 ЕООД" in resp.data["body"]

    for slug in (
        "privacy-policy",
        "cookie-policy",
        "terms-and-conditions",
        "returns-and-withdrawal",
    ):
        resp = api_client.get(f"/api/v1/pages/{slug}/")
        assert resp.status_code == 200
        # No unresolved {{TOKEN}} placeholders should ever reach a customer.
        assert "{{" not in resp.data["body"]


@pytest.mark.django_db
def test_page_body_omits_vat_number_when_unconfigured(api_client, settings):
    settings.COMPANY_VAT_NUMBER = ""
    resp = api_client.get("/api/v1/pages/terms-and-conditions/")
    assert "ДДС номер" not in resp.data["body"]


@pytest.mark.django_db
def test_page_body_shows_vat_number_when_configured(api_client, settings):
    settings.COMPANY_VAT_NUMBER = "BG206313018"
    resp = api_client.get("/api/v1/pages/terms-and-conditions/")
    assert "ДДС номер: BG206313018" in resp.data["body"]


@pytest.mark.django_db
def test_contact_form_sends_email(api_client, mailoutbox):
    resp = api_client.post(
        "/api/v1/contact/",
        {
            "name": "Иван Иванов",
            "email": "ivan@example.com",
            "phone": "0888123456",
            "subject": "Запитване за наличност",
            "message": "Здравейте, имате ли наличност от X?",
        },
    )
    assert resp.status_code == 200
    assert len(mailoutbox) == 1
    assert mailoutbox[0].to == ["doanchetoidriz@gmail.com", "broffice.bg@gmail.com"]
    assert "Иван Иванов" in mailoutbox[0].body


@pytest.mark.django_db
def test_contact_form_requires_valid_fields(api_client):
    resp = api_client.post(
        "/api/v1/contact/", {"name": "", "email": "not-an-email", "message": ""}
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_contact_form_escapes_html_in_email(api_client, mailoutbox):
    resp = api_client.post(
        "/api/v1/contact/",
        {
            "name": '<a href="https://evil.example">Click</a>',
            "email": "ivan@example.com",
            "message": "<script>x</script>\nline2",
        },
    )
    assert resp.status_code == 200
    html_body = mailoutbox[0].alternatives[0][0]
    assert '<a href="https://evil.example">' not in html_body
    assert "&lt;a href=&quot;https://evil.example&quot;&gt;" in html_body
    assert "&lt;script&gt;x&lt;/script&gt;<br>line2" in html_body


@pytest.mark.django_db
def test_contact_form_is_throttled(api_client, mailoutbox):
    payload = {"name": "Иван", "email": "ivan@example.com", "message": "Здравейте"}
    for _ in range(5):
        assert api_client.post("/api/v1/contact/", payload).status_code == 200
    assert api_client.post("/api/v1/contact/", payload).status_code == 429


@pytest.mark.django_db
def test_coupon_validate_is_throttled(api_client):
    for _ in range(10):
        resp = api_client.post("/api/v1/coupons/validate/", {"code": "NOPE"})
        assert resp.status_code == 400
    resp = api_client.post("/api/v1/coupons/validate/", {"code": "NOPE"})
    assert resp.status_code == 429


@pytest.mark.django_db
def test_category_tree(api_client):
    root = Category.objects.create(external_id="root-1", slug="root-1", name="Root")
    child = Category.objects.create(
        external_id="child-1", slug="child-1", name="Child", parent=root
    )
    Category.objects.create(
        external_id="leaf-1", slug="leaf-1", name="Leaf", parent=child
    )
    resp = api_client.get("/api/v1/categories/tree/")
    assert resp.status_code == 200
    root_node = next(n for n in resp.data if n["external_id"] == "root-1")
    assert root_node["children"][0]["external_id"] == "child-1"
    assert root_node["children"][0]["children"][0]["external_id"] == "leaf-1"


@pytest.mark.django_db
def test_category_page_shows_products_from_descendant_categories(api_client):
    """A mid-level category (only grandchildren have products assigned
    directly) must still show all of them - previously an exact category_id
    match meant it showed nothing until you clicked into the exact leaf."""
    root = Category.objects.create(
        external_id="paper-root", slug="paper-root", name="Хартия"
    )
    mid = Category.objects.create(
        external_id="paper-mid",
        slug="paper-mid",
        name="Хартиени кубчета и индекси",
        parent=root,
    )
    leaf = Category.objects.create(
        external_id="paper-leaf", slug="paper-leaf", name="Хартиени кубчета", parent=mid
    )
    Product.objects.create(
        external_id="leaf-product",
        slug="leaf-product",
        name="Leaf Product",
        category=leaf,
        client_price="1.00",
    )
    other_root = Category.objects.create(
        external_id="other-root", slug="other-root", name="Other"
    )
    Product.objects.create(
        external_id="unrelated-product",
        slug="unrelated-product",
        name="Unrelated Product",
        category=other_root,
        client_price="1.00",
    )

    resp = api_client.get("/api/v1/products/", {"category__slug": "paper-mid"})
    assert resp.status_code == 200
    ids = {p["external_id"] for p in resp.data["results"]}
    assert "leaf-product" in ids
    assert "unrelated-product" not in ids

    resp_root = api_client.get("/api/v1/products/", {"category__slug": "paper-root"})
    assert "leaf-product" in {p["external_id"] for p in resp_root.data["results"]}


@pytest.mark.django_db
def test_category_promotion_applies_to_descendant_category_only(api_client):
    """A category-scoped promotion must cover products in that category's
    subtree (children/grandchildren), but never a sibling category - the
    fix for "paper cubes promo doesn't show" must not become "promo leaks
    into unrelated categories" instead."""
    from promotions.models import Promotion

    chemicals = Category.objects.create(
        external_id="chemicals", slug="chemicals", name="Химия"
    )
    chemicals_sub = Category.objects.create(
        external_id="chemicals-sub",
        slug="chemicals-sub",
        name="Препарати",
        parent=chemicals,
    )
    glues = Category.objects.create(external_id="glues", slug="glues", name="Лепила")

    Product.objects.create(
        external_id="chemical-product",
        slug="chemical-product",
        name="Chemical Product",
        category=chemicals_sub,
        client_price="10.00",
    )
    Product.objects.create(
        external_id="glue-product",
        slug="glue-product",
        name="Glue Product",
        category=glues,
        client_price="10.00",
    )

    Promotion.objects.create(
        name="Chemicals -10%",
        discount_type="percent",
        value="10.00",
        scope="category",
        category=chemicals,
    )

    resp = api_client.get("/api/v1/products/")
    by_id = {p["external_id"]: p for p in resp.data["results"]}
    assert by_id["chemical-product"]["promo_price_bgn"] == "9.00"
    assert by_id["glue-product"]["promo_price_bgn"] is None


@pytest.mark.django_db
def test_client_can_see_own_personal_promotion_on_promotions_page(api_client):
    """Real client report: a customer with a personal (user-targeted)
    promotion couldn't find it anywhere on the site - it was silently
    applied at checkout, but the /promotions listing (and homepage
    Promotions section, backed by the same promoted_products_q) never
    included it since that function used to have no notion of "who's
    looking". It must still stay invisible to anyone else."""
    from promotions.models import Promotion

    category = Category.objects.create(
        external_id="vip-cat", slug="vip-cat", name="VIP Category"
    )
    Product.objects.create(
        external_id="vip-product",
        slug="vip-product",
        name="VIP Product",
        category=category,
        client_price="50.00",
    )
    target_client = User.objects.create_user(username="vip3", password="pass12345")
    other_client = User.objects.create_user(username="notvip3", password="pass12345")
    Promotion.objects.create(
        name="Personal VIP discount",
        discount_type="percent",
        value="20.00",
        scope="category",
        category=category,
        user=target_client,
    )

    # Anonymous: must not see it on the promotions listing at all.
    anon_ids = {
        p["external_id"]
        for p in api_client.get("/api/v1/products/?on_promotion=1").data["results"]
    }
    assert "vip-product" not in anon_ids

    # A different logged-in client: still must not see it.
    api_client.force_authenticate(user=other_client)
    other_ids = {
        p["external_id"]
        for p in api_client.get("/api/v1/products/?on_promotion=1").data["results"]
    }
    assert "vip-product" not in other_ids

    # The actual target client: now finds it on the promotions listing.
    api_client.force_authenticate(user=target_client)
    target_ids = {
        p["external_id"]
        for p in api_client.get("/api/v1/products/?on_promotion=1").data["results"]
    }
    assert "vip-product" in target_ids


@pytest.mark.django_db
def test_admin_promotions_list_shows_category_and_product_names(
    api_client, admin_user, sample_product
):
    from promotions.models import Promotion

    cat = Category.objects.filter(external_id="1").first()
    Promotion.objects.create(
        name="Category promo",
        discount_type="percent",
        value="10.00",
        scope="category",
        category=cat,
    )
    Promotion.objects.create(
        name="Product promo",
        discount_type="percent",
        value="10.00",
        scope="product",
        product=sample_product,
    )

    api_client.force_authenticate(user=admin_user)
    resp = api_client.get("/api/v1/admin/promotions/")
    assert resp.status_code == 200
    by_name = {p["name"]: p for p in resp.data["results"]}
    assert by_name["Category promo"]["category_name"] == cat.name
    assert by_name["Product promo"]["product_name"] == sample_product.name


@pytest.mark.django_db
def test_order_numbers_are_sequential_plain_integers(api_client, sample_product):
    numbers = []
    for _ in range(3):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
            },
            format="json",
        )
        assert resp.status_code == 201
        numbers.append(resp.data["number"])

    assert all(n.isdigit() for n in numbers)
    ints = [int(n) for n in numbers]
    assert ints == sorted(ints)
    assert len(set(ints)) == 3  # no duplicates


@pytest.mark.django_db
def test_order_item_records_cost_price_for_profit_tracking(api_client, sample_product):
    """Regression guard: cost_price_bgn (and therefore profit_bgn) must
    actually get saved on the order item, not just computed and discarded."""
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 2}],
        },
        format="json",
    )
    assert resp.status_code == 201
    order = Order.objects.get(number=resp.data["number"])
    item = order.items.get()
    assert item.cost_price_bgn == Decimal("1.00")
    assert item.profit_bgn == (Decimal("1.35") - Decimal("1.00")) * 2
    assert order.total_profit_bgn == item.profit_bgn


@pytest.mark.django_db
def test_admin_reprice_applies_a_promotion_created_after_checkout(
    api_client, admin_user, sample_product
):
    from promotions.models import Promotion

    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]
    order = Order.objects.get(number=number)
    original_total = order.total_bgn
    assert order.items.get().discount_label == ""

    # A promotion created only after the order was already placed.
    Promotion.objects.create(
        name="Late promo",
        discount_type="percent",
        value="50.00",
        scope="product",
        product=sample_product,
    )

    api_client.force_authenticate(user=admin_user)
    resp = api_client.post(f"/api/v1/admin/orders/{number}/reprice/")
    assert resp.status_code == 200

    order.refresh_from_db()
    item = order.items.get()
    assert item.discount_label != ""
    # 1.35 * 0.5 = 0.675, which is below this product's admin_price (1.00) -
    # floored there instead, so the reseller is never charged less than
    # their own cost.
    assert item.unit_price == Decimal("1.00")
    assert order.total_bgn < original_total


@pytest.mark.django_db
def test_admin_reprice_rejects_a_non_pending_order(
    api_client, admin_user, sample_product
):
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]
    api_client.force_authenticate(user=admin_user)
    api_client.post(f"/api/v1/admin/orders/{number}/confirm/")

    resp = api_client.post(f"/api/v1/admin/orders/{number}/reprice/")
    assert resp.status_code == 400


@pytest.mark.django_db
def test_admin_add_item_to_pending_order(api_client, admin_user, sample_product):
    """Admin can add a product to a still-pending order before confirming
    or rejecting - e.g. swapping in a replacement for an out-of-stock item.
    Priced normally (through the pricing engine) when no unit_price is
    given."""
    from products.models import Product

    other = Product.objects.create(
        external_id="273",
        slug="other-product",
        name="Other Product",
        category=sample_product.category,
        price_bgn="5.00",
        client_price="5.00",
    )
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]
    original_total = Decimal(resp.data["total_bgn"])

    api_client.force_authenticate(user=admin_user)
    resp = api_client.post(
        f"/api/v1/admin/orders/{number}/add-item/",
        {"product_id": str(other.id), "quantity": 2},
        format="json",
    )
    assert resp.status_code == 200
    assert len(resp.data["items"]) == 2
    added = next(i for i in resp.data["items"] if i["product_name"] == "Other Product")
    assert added["quantity"] == 2
    assert added["unit_price"] == "5.00"
    assert Decimal(resp.data["total_bgn"]) > original_total


@pytest.mark.django_db
def test_admin_add_item_with_manual_price_for_a_free_gift(
    api_client, admin_user, sample_product
):
    """unit_price bypasses the pricing engine entirely - a deliberate manual
    override, e.g. giving a customer a free gift item."""
    from products.models import Product

    gift = Product.objects.create(
        external_id="274",
        slug="gift-product",
        name="Gift Product",
        category=sample_product.category,
        price_bgn="8.00",
        client_price="8.00",
    )
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]

    api_client.force_authenticate(user=admin_user)
    resp = api_client.post(
        f"/api/v1/admin/orders/{number}/add-item/",
        {"product_id": str(gift.id), "quantity": 1, "unit_price": "0.00"},
        format="json",
    )
    assert resp.status_code == 200
    added = next(i for i in resp.data["items"] if i["product_name"] == "Gift Product")
    assert added["unit_price"] == "0.00"
    assert added["line_total"] == "0.00"
    assert added["discount_label"] == "Ръчна корекция"


@pytest.mark.django_db
def test_admin_add_item_rejects_a_non_pending_order(
    api_client, admin_user, sample_product
):
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]
    api_client.force_authenticate(user=admin_user)
    api_client.post(f"/api/v1/admin/orders/{number}/confirm/")

    resp = api_client.post(
        f"/api/v1/admin/orders/{number}/add-item/",
        {"product_id": str(sample_product.id), "quantity": 1},
        format="json",
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_admin_remove_item_from_pending_order(api_client, admin_user, sample_product):
    from products.models import Product

    other = Product.objects.create(
        external_id="273",
        slug="other-product",
        name="Other Product",
        category=sample_product.category,
        price_bgn="5.00",
        client_price="5.00",
    )
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [
                {"product_external_id": "272", "quantity": 1},
                {"product_id": str(other.id), "quantity": 1},
            ],
        },
        format="json",
    )
    number = resp.data["number"]
    item_to_remove = next(
        i for i in resp.data["items"] if i["product_name"] == "Other Product"
    )

    api_client.force_authenticate(user=admin_user)
    resp = api_client.delete(
        f"/api/v1/admin/orders/{number}/items/{item_to_remove['id']}/"
    )
    assert resp.status_code == 200
    assert len(resp.data["items"]) == 1
    assert resp.data["items"][0]["product_name"] == "Test Product"


@pytest.mark.django_db
def test_admin_remove_item_rejects_removing_the_last_item(
    api_client, admin_user, sample_product
):
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]
    item_id = resp.data["items"][0]["id"]

    api_client.force_authenticate(user=admin_user)
    resp = api_client.delete(f"/api/v1/admin/orders/{number}/items/{item_id}/")
    assert resp.status_code == 400


@pytest.mark.django_db
def test_admin_reject_sends_customer_email(api_client, admin_user, sample_product):
    """Previously reject() sent no email at all - the customer had no idea
    their order was declined."""
    from django.core import mail

    from orders.models import EmailLog

    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]

    api_client.force_authenticate(user=admin_user)
    resp = api_client.post(
        f"/api/v1/admin/orders/{number}/reject/", {"reason": "Продуктът е изчерпан"}
    )
    assert resp.status_code == 200
    assert resp.data["status"] == "rejected"
    assert resp.data["reject_reason"] == "Продуктът е изчерпан"

    # Placing the order already sent one admin-notification email - the
    # rejection email is the customer-addressed one on top of that.
    customer_emails = [m for m in mail.outbox if m.to == ["buyer@example.com"]]
    assert len(customer_emails) == 1

    log = EmailLog.objects.get(
        order__number=number, email_type=EmailLog.TYPE_CUSTOMER_REJECTION
    )
    assert log.status == EmailLog.STATUS_SENT
    assert "Продуктът е изчерпан" in log.body_preview


@pytest.mark.django_db
def test_admin_reject_retires_the_client_promo_used_on_that_order(
    api_client, admin_user, sample_product
):
    """A single-item "+ Промоция" quick-add for one client is meant as a
    one-time deal for that order - previously it only retired on confirm,
    so rejecting the order left it active and it leaked into a *different*,
    later order's confirmation email/pricing for the same client."""
    from promotions.models import Promotion

    client = User.objects.create_user(username="promo-client", password="pass12345")
    promo = Promotion.objects.create(
        name="One-time deal",
        discount_type="percent",
        value="20.00",
        scope="product",
        product=sample_product,
        user=client,
        active=True,
    )

    api_client.force_authenticate(user=client)
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "promo-client@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]
    assert resp.data["items"][0]["discount_label"]  # promo actually applied at checkout

    api_client.force_authenticate(user=admin_user)
    resp = api_client.post(f"/api/v1/admin/orders/{number}/reject/")
    assert resp.status_code == 200

    promo.refresh_from_db()
    assert promo.active is False


@pytest.mark.django_db
def test_admin_reject_retires_a_promo_added_after_the_order_was_placed(
    api_client, admin_user, sample_product
):
    """Same as above, but for a promo the admin added *after* the order was
    already placed (e.g. from the order card, to sweeten a still-pending
    order) - it never got baked into OrderItem.applied_promotion since
    pricing was locked at checkout, so it can only be found by matching
    client+product directly, not via the applied-promotion snapshot."""
    from promotions.models import Promotion

    client = User.objects.create_user(username="promo-client2", password="pass12345")
    api_client.force_authenticate(user=client)
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "promo-client2@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]
    assert not resp.data["items"][0]["discount_label"]  # no promo existed yet

    promo = Promotion.objects.create(
        name="Added after the fact",
        discount_type="percent",
        value="20.00",
        scope="product",
        product=sample_product,
        user=client,
        active=True,
    )

    api_client.force_authenticate(user=admin_user)
    resp = api_client.post(f"/api/v1/admin/orders/{number}/reject/")
    assert resp.status_code == 200

    promo.refresh_from_db()
    assert promo.active is False


@pytest.mark.django_db
def test_admin_price_hidden_from_public(api_client, admin_user, sample_product):
    anon = api_client.get("/api/v1/products/")
    listed = next(p for p in anon.data["results"] if p["external_id"] == "272")
    assert listed["admin_price"] is None
    assert listed["client_price"] == "1.35"

    detail_anon = api_client.get(f"/api/v1/products/{sample_product.slug}/")
    assert detail_anon.data["admin_price"] is None

    api_client.force_authenticate(user=admin_user)
    detail_admin = api_client.get(f"/api/v1/products/{sample_product.slug}/")
    assert detail_admin.data["admin_price"] == "1.00"


@pytest.mark.django_db
def test_product_list_shows_is_favorited_per_user(api_client, sample_product):
    anon = api_client.get("/api/v1/products/")
    listed = next(p for p in anon.data["results"] if p["external_id"] == "272")
    assert listed["is_favorited"] is False

    user = User.objects.create_user(username="fan-list", password="pass12345")
    api_client.force_authenticate(user=user)
    api_client.post("/api/v1/favorites/", {"product_id": sample_product.id})

    resp = api_client.get("/api/v1/products/")
    listed = next(p for p in resp.data["results"] if p["external_id"] == "272")
    assert listed["is_favorited"] is True


@pytest.mark.django_db
def test_promotion_global_percent_applies(api_client, sample_product):
    from promotions.models import Promotion

    Promotion.objects.create(
        name="Site-wide 10%", discount_type="percent", value="10.00", scope="global"
    )
    resp = api_client.get("/api/v1/products/")
    listed = next(p for p in resp.data["results"] if p["external_id"] == "272")
    # base client_price is 1.35 -> 10% off = 1.215 -> quantized to 1.22 (round-half-even)
    assert listed["promo_price_bgn"] == "1.22"


@pytest.mark.django_db
def test_individual_price_overrides_promotion(api_client, sample_product):
    """Priority rule: a customer's individual price must win over any
    promotion (global/category/product), never stack, never get overwritten."""
    from pricing.models import AdminPriceOverride
    from promotions.models import Promotion

    Promotion.objects.create(
        name="Site-wide 50%", discount_type="percent", value="50.00", scope="global"
    )
    vip = User.objects.create_user(username="vip-price", password="vippass")
    AdminPriceOverride.objects.create(
        product=sample_product, user=vip, client_price="1.10"
    )

    api_client.force_authenticate(user=vip)
    resp = api_client.get("/api/v1/products/")
    listed = next(p for p in resp.data["results"] if p["external_id"] == "272")
    # Individual price (1.10) must win, NOT the 50% global promo (which would
    # resolve to 1.00 - floored at this product's admin_price, since
    # 1.35 * 0.5 = 0.675 is below it).
    assert listed["promo_price_bgn"] == "1.10"

    # A different, non-VIP user still gets the promotion, not the VIP's price.
    other = User.objects.create_user(username="not-vip", password="pass12345")
    api_client.force_authenticate(user=other)
    resp2 = api_client.get("/api/v1/products/")
    listed2 = next(p for p in resp2.data["results"] if p["external_id"] == "272")
    assert listed2["promo_price_bgn"] == "1.00"


@pytest.mark.django_db
def test_category_promo_never_prices_below_reseller_cost(api_client, sample_product):
    """A category-scoped (or global) promo can't have its stored % adjusted
    per-product - the floor has to be enforced at the point a specific
    product's price is resolved instead."""
    from promotions.models import Promotion

    Promotion.objects.create(
        name="Category 90% off",
        discount_type="percent",
        value="90.00",
        scope="category",
        category=sample_product.category,
    )
    resp = api_client.get("/api/v1/products/")
    listed = next(p for p in resp.data["results"] if p["external_id"] == "272")
    # 1.35 * 0.10 = 0.135 -> would round to 0.14, but admin_price is 1.00.
    assert listed["promo_price_bgn"] == "1.00"


@pytest.mark.django_db
def test_admin_promotion_percent_clamped_to_reseller_floor_on_save(
    api_client, admin_user, sample_product
):
    """Creating a product-scoped promo through the admin API with a percent
    that would price below the reseller's own cost gets silently clamped to
    the exact percent that lands right at that cost - not rejected, and not
    left showing a value that isn't what's actually applied."""
    api_client.force_authenticate(user=admin_user)
    resp = api_client.post(
        "/api/v1/admin/promotions/",
        {
            "name": "Too generous",
            "discount_type": "percent",
            "value": "80.00",
            "scope": "product",
            "product": str(sample_product.id),
        },
        format="json",
    )
    assert resp.status_code == 201
    # base=1.35, admin_price=1.00 -> max percent = (1 - 1/1.35)*100 = 25.925...,
    # floored (not rounded up) so the resulting price never dips under 1.00.
    assert resp.data["value"] == "25.92"

    resp2 = api_client.get("/api/v1/products/")
    listed = next(p for p in resp2.data["results"] if p["external_id"] == "272")
    assert float(listed["promo_price_bgn"]) >= 1.00


@pytest.mark.django_db
def test_admin_promotion_flat_clamped_to_reseller_floor_on_save(
    api_client, admin_user, sample_product
):
    api_client.force_authenticate(user=admin_user)
    resp = api_client.post(
        "/api/v1/admin/promotions/",
        {
            "name": "Way too cheap",
            "discount_type": "flat",
            "value": "0.20",
            "scope": "product",
            "product": str(sample_product.id),
        },
        format="json",
    )
    assert resp.status_code == 201
    assert resp.data["value"] == "1.00"


@pytest.mark.django_db
def test_admin_price_override_clamped_to_reseller_floor_on_save(
    api_client, admin_user, sample_product
):
    """An individual client price is still a discount for one customer, not
    a subsidy paid out of the reseller's own margin - same floor as a
    product-scoped promotion (test_admin_promotion_percent/flat_clamped_...
    above), just via AdminPriceOverrideSerializer.validate instead of
    PromotionSerializer.validate."""
    customer = User.objects.create_user(username="floor-client", password="pass12345")
    api_client.force_authenticate(user=admin_user)
    resp = api_client.post(
        "/api/v1/admin/price-overrides/",
        {
            "product": str(sample_product.id),
            "user": customer.id,
            "client_price": "0.20",
        },
        format="json",
    )
    assert resp.status_code == 201
    # sample_product's admin_price is 1.00 - clamped up to that, not left at 0.20.
    assert resp.data["client_price"] == "1.00"


@pytest.mark.django_db
def test_product_listing_query_count_does_not_scale_with_products_or_promotions(
    api_client,
):
    """Real client report: the product listing took 10-15s to load. Root
    cause: find_matching_promotions ran once per product row, and for every
    category-scoped promotion it called get_descendant_category_ids - a
    fresh recursive DB query with zero caching - so a page of N products
    against M active category promotions did N x M recursive query chains.
    Fixed by precomputing each unique category's descendant set once per
    request (build_promo_category_descendant_map) instead of once per
    (product, promotion) pair. This asserts the query count stays flat
    regardless of how many products/category-promotions exist, rather than
    just asserting the price is still correct (already covered elsewhere)."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from promotions.models import Promotion

    for i in range(5):
        parent = Category.objects.create(
            external_id=f"perf-parent-{i}", slug=f"perf-parent-{i}", name=f"Parent {i}"
        )
        child = Category.objects.create(
            external_id=f"perf-child-{i}",
            slug=f"perf-child-{i}",
            name=f"Child {i}",
            parent=parent,
        )
        for j in range(3):
            Product.objects.create(
                external_id=f"perf-{i}-{j}",
                slug=f"perf-product-{i}-{j}",
                name=f"Perf Product {i}-{j}",
                category=child,
                price_bgn="10.00",
                client_price="10.00",
            )
        Promotion.objects.create(
            name=f"Category promo {i}",
            discount_type="percent",
            value="10.00",
            scope="category",
            category=parent,
        )

    # Default PAGE_SIZE is 24 and these 15 are the only products in this
    # test's (isolated, per-test transaction) database, so they all land on
    # page 1 without needing a page_size override.
    with CaptureQueriesContext(connection) as ctx:
        resp = api_client.get("/api/v1/products/")
    assert resp.status_code == 200
    assert (
        len([p for p in resp.data["results"] if p["external_id"].startswith("perf-")])
        == 15
    )
    # Flat, small, and independent of the 15 products x 5 category promos
    # above - without the fix this scaled with that product, and would be
    # in the hundreds.
    assert len(ctx.captured_queries) < 30


@pytest.mark.django_db
def test_promotion_client_targeted_global_only_applies_to_that_user(
    api_client, sample_product
):
    """A client-targeted, no-product/no-category promotion (target=global +
    user=X) is the new equivalent of the old scope="user" with no product —
    "everything for this client" — see promotions migration 0003."""
    from promotions.models import Promotion

    target_user = User.objects.create_user(username="vip", password="vippass")
    Promotion.objects.create(
        name="VIP flat price",
        discount_type="flat",
        value="0.50",  # flat = the resulting price itself, not an amount off
        scope="global",
        user=target_user,
    )

    anon = api_client.get("/api/v1/products/")
    listed_anon = next(p for p in anon.data["results"] if p["external_id"] == "272")
    assert listed_anon["promo_price_bgn"] is None

    api_client.force_authenticate(user=target_user)
    listed_vip = next(
        p
        for p in api_client.get("/api/v1/products/").data["results"]
        if p["external_id"] == "272"
    )
    # 0.50 is below this product's admin_price (1.00) - floored there instead.
    assert listed_vip["promo_price_bgn"] == "1.00"


@pytest.mark.django_db
def test_many_category_promotions_for_one_client_never_leak_to_other_users(
    api_client,
):
    """Real client report: after creating more than 3 category promotions
    for one specific client, one of them appeared to apply to ALL
    customers, with the price dropping further as more were added.
    Reproduces the exact shape of that report (4 correctly-scoped,
    client-targeted category promotions created one at a time) against the
    real matching code, checking after EVERY single one that an anonymous
    visitor and an unrelated second client still see no discount at all."""
    from promotions.models import Promotion

    category = Category.objects.create(external_id="paper", slug="paper", name="Хартия")
    Product.objects.create(
        external_id="paper-product",
        slug="paper-product",
        name="Paper Product",
        category=category,
        client_price="100.00",
    )
    target_client = User.objects.create_user(username="target", password="pass12345")
    other_client = User.objects.create_user(username="other", password="pass12345")

    discount_values = ["5.00", "10.00", "15.00", "20.00", "25.00"]
    for i, value in enumerate(discount_values, start=1):
        Promotion.objects.create(
            name=f"Client category promo #{i}",
            discount_type="percent",
            value=value,
            scope="category",
            category=category,
            user=target_client,
        )

        # After EVERY promo added (including past the 3rd), anonymous and
        # an unrelated second client must still see zero discount.
        anon_listed = next(
            p
            for p in api_client.get("/api/v1/products/").data["results"]
            if p["external_id"] == "paper-product"
        )
        assert anon_listed["promo_price_bgn"] is None, (
            f"LEAK after creating promo #{i}: anonymous visitor saw a "
            f"discount that was only meant for the target client"
        )

        api_client.force_authenticate(user=other_client)
        other_listed = next(
            p
            for p in api_client.get("/api/v1/products/").data["results"]
            if p["external_id"] == "paper-product"
        )
        assert other_listed["promo_price_bgn"] is None, (
            f"LEAK after creating promo #{i}: an unrelated second client "
            f"saw a discount that was only meant for the target client"
        )
        api_client.force_authenticate(user=None)

        # The actual target client should see the single BEST (lowest)
        # price among their own promos so far, not a compounded/stacked one.
        api_client.force_authenticate(user=target_client)
        target_listed = next(
            p
            for p in api_client.get("/api/v1/products/").data["results"]
            if p["external_id"] == "paper-product"
        )
        best_value = max(Decimal(v) for v in discount_values[:i])
        expected = (Decimal("100.00") * (1 - best_value / 100)).quantize(
            Decimal("0.01")
        )
        assert Decimal(target_listed["promo_price_bgn"]) == expected, (
            f"After promo #{i}, target client's price should reflect only "
            f"the single best discount among their own promos, not a "
            f"stacked/compounded total"
        )
        api_client.force_authenticate(user=None)


@pytest.mark.django_db
def test_promotion_target_and_audience_are_independent(api_client, sample_product):
    """The actual new capability: a promotion can target one specific
    product AND one specific client at the same time — previously
    impossible (scope="product" and scope="user" were mutually exclusive)."""
    from categories.models import Category
    from products.models import Product
    from promotions.models import Promotion

    other_category = Category.objects.create(
        external_id="99", slug="other-cat", name="Other Category"
    )
    Product.objects.create(
        external_id="999",
        slug="other-product",
        name="Other Product",
        category=other_category,
        price_bgn="10.00",
        client_price="10.00",
    )
    target_user = User.objects.create_user(username="vip2", password="vippass2")
    other_user = User.objects.create_user(username="not-vip2", password="pass12345")

    Promotion.objects.create(
        name="Product+client discount",
        discount_type="percent",
        value="20.00",
        scope="product",
        product=sample_product,
        user=target_user,
    )

    def promo_price_for(user, product_external_id):
        api_client.force_authenticate(user=user)
        listed = next(
            p
            for p in api_client.get("/api/v1/products/").data["results"]
            if p["external_id"] == product_external_id
        )
        return listed["promo_price_bgn"]

    # Right client, right product -> discount applies.
    assert promo_price_for(target_user, "272") == "1.08"
    # Right client, wrong product -> no discount (target didn't match).
    assert promo_price_for(target_user, "999") is None
    # Wrong client, right product -> no discount (audience didn't match).
    assert promo_price_for(other_user, "272") is None


@pytest.mark.django_db
def test_admin_user_search(api_client, admin_user):
    User.objects.create_user(username="findme", password="pass12345")
    api_client.force_authenticate(user=admin_user)
    resp = api_client.get("/api/v1/admin/users/", {"search": "findme"})
    assert resp.status_code == 200
    assert any(u["username"] == "findme" for u in resp.data)


@pytest.mark.django_db
def test_admin_price_override_crud_requires_admin(api_client, sample_product):
    customer = User.objects.create_user(username="cust1", password="pass12345")
    resp = api_client.post(
        "/api/v1/admin/price-overrides/",
        {
            "product": str(sample_product.id),
            "user": customer.id,
            "client_price": "0.99",
        },
    )
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_admin_price_override_crud(api_client, admin_user, sample_product):
    customer = User.objects.create_user(username="cust2", password="pass12345")
    api_client.force_authenticate(user=admin_user)
    create = api_client.post(
        "/api/v1/admin/price-overrides/",
        {
            "product": str(sample_product.id),
            "user": customer.id,
            "client_price": "0.99",
        },
    )
    assert create.status_code == 201, create.data
    assert create.data["product_name"] == sample_product.name
    assert create.data["username"] == "cust2"


@pytest.mark.django_db
def test_product_list(api_client, sample_product):
    resp = api_client.get("/api/v1/products/")
    assert resp.status_code == 200
    assert resp.data["count"] >= 1
    listed = next(p for p in resp.data["results"] if p["external_id"] == "272")
    assert listed["primary_image"] is None


@pytest.mark.django_db
def test_product_list_primary_image(api_client, sample_product):
    ProductImage.objects.create(
        product=sample_product, path="image/product/b.png", sort_order=1
    )
    ProductImage.objects.create(
        product=sample_product, path="image/product/a.png", sort_order=0
    )
    resp = api_client.get("/api/v1/products/")
    assert resp.status_code == 200
    listed = next(p for p in resp.data["results"] if p["external_id"] == "272")
    assert listed["primary_image"] == "image/product/a.png"


@pytest.mark.django_db
def test_admin_products_requires_auth(api_client, sample_product):
    resp = api_client.get("/api/v1/admin/products/")
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_admin_products_ok(api_client, admin_user, sample_product):
    api_client.force_authenticate(user=admin_user)
    resp = api_client.get("/api/v1/admin/products/")
    assert resp.status_code == 200


@pytest.mark.django_db
def test_admin_products_ordering_by_profit(api_client, admin_user):
    cat = Category.objects.create(external_id="9", slug="profit-cat", name="Profit Cat")
    low = Product.objects.create(
        external_id="low",
        slug="low-profit",
        name="Low Profit",
        category=cat,
        price_bgn="10.00",
        client_price="10.00",
        admin_price="9.00",
    )
    high = Product.objects.create(
        external_id="high",
        slug="high-profit",
        name="High Profit",
        category=cat,
        price_bgn="50.00",
        client_price="50.00",
        admin_price="5.00",
    )
    api_client.force_authenticate(user=admin_user)

    resp = api_client.get("/api/v1/admin/products/", {"ordering": "profit"})
    assert resp.status_code == 200
    ids = [p["id"] for p in resp.data["results"]]
    assert ids.index(str(low.id)) < ids.index(str(high.id))

    resp = api_client.get("/api/v1/admin/products/", {"ordering": "-profit"})
    assert resp.status_code == 200
    ids = [p["id"] for p in resp.data["results"]]
    assert ids.index(str(high.id)) < ids.index(str(low.id))


@pytest.mark.django_db
def test_admin_products_zero_price_filter(api_client, admin_user):
    cat = Category.objects.create(
        external_id="10", slug="zero-price-cat", name="Zero Price Cat"
    )
    zero = Product.objects.create(
        external_id="zero",
        slug="zero-price",
        name="Zero Price",
        category=cat,
        client_price="0.00",
    )
    missing = Product.objects.create(
        external_id="missing", slug="missing-price", name="Missing Price", category=cat
    )
    priced = Product.objects.create(
        external_id="priced",
        slug="real-price",
        name="Real Price",
        category=cat,
        client_price="9.99",
    )
    api_client.force_authenticate(user=admin_user)

    resp = api_client.get("/api/v1/admin/products/", {"zero_price": "1"})
    assert resp.status_code == 200
    ids = {p["id"] for p in resp.data["results"]}
    assert ids == {str(zero.id), str(missing.id)}
    assert str(priced.id) not in ids

    resp = api_client.get("/api/v1/admin/products/")
    ids = {p["id"] for p in resp.data["results"]}
    assert str(priced.id) in ids


@pytest.mark.django_db
def test_admin_product_create_requires_auth(api_client):
    resp = api_client.post("/api/v1/admin/products/", {"name": "New Product"})
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_admin_product_crud(api_client, admin_user):
    api_client.force_authenticate(user=admin_user)

    create = api_client.post(
        "/api/v1/admin/products/",
        {"name": "Admin Created Product", "price_bgn": "12.50", "admin_price": "8.00"},
    )
    assert create.status_code == 201, create.data
    assert create.data["slug"] == "admin-created-product"
    assert create.data["external_id"].startswith("manual-")
    assert create.data["admin_price"] == "8.00"
    product_id = create.data["id"]

    update = api_client.patch(
        f"/api/v1/admin/products/{product_id}/",
        {"price_bgn": "15.00", "admin_price": "9.50"},
    )
    assert update.status_code == 200
    assert update.data["price_bgn"] == "15.00"
    assert update.data["admin_price"] == "9.50"
    assert update.data["slug"] == "admin-created-product"

    delete = api_client.delete(f"/api/v1/admin/products/{product_id}/")
    assert delete.status_code == 204
    # Soft delete: the row survives (so historical orders referencing it
    # never break) but is archived, and disappears from the public catalog.
    product = Product.objects.get(id=product_id)
    assert product.status == Product.STATUS_ARCHIVED

    api_client.force_authenticate(user=None)
    public = api_client.get("/api/v1/products/")
    assert not any(p["id"] == product_id for p in public.data["results"])


@pytest.mark.django_db
def test_admin_product_image_upload_and_delete(
    api_client, admin_user, sample_product, tmp_path, settings
):
    from django.core.files.uploadedfile import SimpleUploadedFile

    settings.MEDIA_ROOT = str(tmp_path)
    api_client.force_authenticate(user=admin_user)

    fake_image = SimpleUploadedFile(
        "test.png", b"fake-image-bytes", content_type="image/png"
    )
    upload = api_client.post(
        f"/api/v1/admin/products/{sample_product.id}/images/",
        {"images": [fake_image]},
        format="multipart",
    )
    assert upload.status_code == 201, upload.data
    assert len(upload.data) == 1
    image_id = upload.data[0]["id"]
    assert sample_product.images.count() == 1

    delete = api_client.delete(
        f"/api/v1/admin/products/{sample_product.id}/images/{image_id}/"
    )
    assert delete.status_code == 204
    assert sample_product.images.count() == 0


@pytest.mark.django_db
def test_login_logout_flow(api_client, admin_user):
    bad = api_client.post(
        "/api/v1/auth/login/", {"username": "admin", "password": "wrong"}
    )
    assert bad.status_code == 400

    ok = api_client.post(
        "/api/v1/auth/login/", {"username": "admin", "password": "adminpass"}
    )
    assert ok.status_code == 200
    assert ok.data["username"] == "admin"

    me = api_client.get("/api/v1/me/")
    assert me.status_code == 200

    out = api_client.post("/api/v1/auth/logout/")
    assert out.status_code == 204

    me_after = api_client.get("/api/v1/me/")
    assert me_after.status_code in (401, 403)


@pytest.mark.django_db
def test_register_creates_account_reusing_user_model_and_logs_in(api_client):
    resp = api_client.post(
        "/api/v1/auth/register/",
        {
            "first_name": "Иван",
            "last_name": "Иванов",
            "email": "newcustomer@example.com",
            "phone": "0888111222",
            "password": "Str0ngPassw0rd!",
            "password_confirm": "Str0ngPassw0rd!",
            "terms_accepted": True,
        },
    )
    assert resp.status_code == 201, resp.data
    assert resp.data["email"] == "newcustomer@example.com"
    assert resp.data["first_name"] == "Иван"
    assert resp.data["phone"] == "0888111222"

    # Reuses the exact same User model — no second account system.
    user = User.objects.get(email="newcustomer@example.com")
    assert user.first_name == "Иван"
    assert user.check_password("Str0ngPassw0rd!")

    from accounts.models import Profile

    profile = Profile.objects.get(user=user)
    assert profile.phone == "0888111222"
    assert profile.terms_accepted_at is not None
    # Never falsely mark an unverified account as verified.
    assert profile.email_verified is False

    # Auto-logged-in after registration.
    me = api_client.get("/api/v1/me/")
    assert me.status_code == 200
    assert me.data["email"] == "newcustomer@example.com"


@pytest.mark.django_db
def test_register_rejects_duplicate_email(api_client):
    User.objects.create_user(
        username="existing@example.com",
        email="existing@example.com",
        password="pass12345",
    )
    resp = api_client.post(
        "/api/v1/auth/register/",
        {
            "first_name": "Test",
            "email": "existing@example.com",
            "phone": "0888000000",
            "password": "Str0ngPassw0rd!",
            "password_confirm": "Str0ngPassw0rd!",
            "terms_accepted": True,
        },
    )
    assert resp.status_code == 400
    assert "email" in resp.data


@pytest.mark.django_db
def test_register_rejects_mismatched_passwords(api_client):
    resp = api_client.post(
        "/api/v1/auth/register/",
        {
            "first_name": "Test",
            "email": "mismatch@example.com",
            "phone": "0888000000",
            "password": "Str0ngPassw0rd!",
            "password_confirm": "DifferentPassw0rd!",
            "terms_accepted": True,
        },
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_register_rejects_weak_password(api_client):
    resp = api_client.post(
        "/api/v1/auth/register/",
        {
            "first_name": "Test",
            "email": "weak@example.com",
            "phone": "0888000000",
            "password": "12345678",
            "password_confirm": "12345678",
            "terms_accepted": True,
        },
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_register_requires_terms_accepted(api_client):
    resp = api_client.post(
        "/api/v1/auth/register/",
        {
            "first_name": "Test",
            "email": "noterms@example.com",
            "phone": "0888000000",
            "password": "Str0ngPassw0rd!",
            "password_confirm": "Str0ngPassw0rd!",
            "terms_accepted": False,
        },
    )
    assert resp.status_code == 400
    assert not User.objects.filter(email="noterms@example.com").exists()


@pytest.mark.django_db
def test_registered_customer_can_use_cart_addresses_favorites(
    api_client, sample_product
):
    """Confirms registration doesn't create a second/parallel account system
    — the resulting user works with every existing customer feature."""
    reg = api_client.post(
        "/api/v1/auth/register/",
        {
            "first_name": "New",
            "email": "fullflow@example.com",
            "phone": "0888000001",
            "password": "Str0ngPassw0rd!",
            "password_confirm": "Str0ngPassw0rd!",
            "terms_accepted": True,
        },
    )
    assert reg.status_code == 201

    cart = api_client.post(
        "/api/v1/cart/items/", {"product_id": sample_product.id, "quantity": 1}
    )
    assert cart.status_code == 201

    addr = api_client.post(
        "/api/v1/addresses/",
        {
            "full_name": "New Customer",
            "phone": "0888000001",
            "city": "Sofia",
            "address_line": "ul. Test 1",
        },
    )
    assert addr.status_code == 201

    fav = api_client.post("/api/v1/favorites/", {"product_id": sample_product.id})
    assert fav.status_code == 201


@pytest.mark.django_db
def test_profile_update_requires_auth(api_client):
    resp = api_client.patch("/api/v1/me/", {"first_name": "X"})
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_profile_update(api_client):
    user = User.objects.create_user(
        username="profile-owner",
        email="profile-owner@example.com",
        password="pass12345",
    )
    api_client.force_authenticate(user=user)
    resp = api_client.patch(
        "/api/v1/me/",
        {"first_name": "Петър", "last_name": "Петров", "phone": "0899000000"},
    )
    assert resp.status_code == 200
    assert resp.data["first_name"] == "Петър"
    assert resp.data["phone"] == "0899000000"

    user.refresh_from_db()
    assert user.first_name == "Петър"


@pytest.mark.django_db
def test_profile_update_rejects_duplicate_email(api_client):
    User.objects.create_user(
        username="taken@example.com", email="taken@example.com", password="pass12345"
    )
    user = User.objects.create_user(
        username="changer", email="changer@example.com", password="pass12345"
    )
    api_client.force_authenticate(user=user)
    resp = api_client.patch("/api/v1/me/", {"email": "taken@example.com"})
    assert resp.status_code == 400


@pytest.mark.django_db
def test_change_password_requires_auth(api_client):
    resp = api_client.post(
        "/api/v1/auth/change-password/",
        {
            "current_password": "x",
            "new_password": "y",
            "new_password_confirm": "y",
        },
    )
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_change_password_flow(api_client):
    user = User.objects.create_user(username="pwchange", password="OldPassw0rd!")
    api_client.force_authenticate(user=user)

    wrong = api_client.post(
        "/api/v1/auth/change-password/",
        {
            "current_password": "WrongOldPassword",
            "new_password": "NewStr0ngPassw0rd!",
            "new_password_confirm": "NewStr0ngPassw0rd!",
        },
    )
    assert wrong.status_code == 400

    ok = api_client.post(
        "/api/v1/auth/change-password/",
        {
            "current_password": "OldPassw0rd!",
            "new_password": "NewStr0ngPassw0rd!",
            "new_password_confirm": "NewStr0ngPassw0rd!",
        },
    )
    assert ok.status_code == 200

    user.refresh_from_db()
    assert user.check_password("NewStr0ngPassw0rd!")

    # Session must survive its own password change (update_session_auth_hash).
    me = api_client.get("/api/v1/me/")
    assert me.status_code == 200


@pytest.mark.django_db
def test_change_password_rejects_mismatched_confirmation(api_client):
    user = User.objects.create_user(username="pwchange2", password="OldPassw0rd!")
    api_client.force_authenticate(user=user)
    resp = api_client.post(
        "/api/v1/auth/change-password/",
        {
            "current_password": "OldPassw0rd!",
            "new_password": "NewStr0ngPassw0rd!",
            "new_password_confirm": "SomethingElse!",
        },
    )
    assert resp.status_code == 400
    user.refresh_from_db()
    assert user.check_password("OldPassw0rd!")


@pytest.mark.django_db
def test_registration_does_not_grant_admin_access(api_client):
    reg = api_client.post(
        "/api/v1/auth/register/",
        {
            "first_name": "Regular",
            "email": "regular@example.com",
            "phone": "0888000002",
            "password": "Str0ngPassw0rd!",
            "password_confirm": "Str0ngPassw0rd!",
            "terms_accepted": True,
        },
    )
    assert reg.status_code == 201
    assert reg.data["is_admin_portal"] is False

    resp = api_client.get("/api/v1/admin/customers/")
    assert resp.status_code == 403


@pytest.mark.django_db
def test_address_requires_auth(api_client):
    resp = api_client.get("/api/v1/addresses/")
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_address_crud_scoped_to_user(api_client):
    user = User.objects.create_user(username="buyer", password="buyerpass")
    other = User.objects.create_user(username="other", password="otherpass")
    api_client.force_authenticate(user=other)
    api_client.post(
        "/api/v1/addresses/",
        {
            "full_name": "Other Person",
            "phone": "0888000000",
            "city": "Sofia",
            "address_line": "Some street 1",
        },
    )

    api_client.force_authenticate(user=user)
    create = api_client.post(
        "/api/v1/addresses/",
        {
            "full_name": "Ivan Ivanov",
            "phone": "0888111111",
            "city": "Plovdiv",
            "post_code": "4000",
            "address_line": "ul. Test 1",
            "is_default": True,
        },
    )
    assert create.status_code == 201

    listed = api_client.get("/api/v1/addresses/")
    assert listed.status_code == 200
    assert listed.data["count"] == 1
    assert listed.data["results"][0]["full_name"] == "Ivan Ivanov"


@pytest.mark.django_db
def test_address_only_one_default_at_a_time(api_client):
    user = User.objects.create_user(username="addr-owner", password="pass12345")
    api_client.force_authenticate(user=user)

    first = api_client.post(
        "/api/v1/addresses/",
        {
            "full_name": "First",
            "phone": "0888111111",
            "city": "Plovdiv",
            "address_line": "ul. First 1",
            "is_default": True,
        },
    )
    second = api_client.post(
        "/api/v1/addresses/",
        {
            "full_name": "Second",
            "phone": "0888222222",
            "city": "Sofia",
            "address_line": "ul. Second 2",
            "is_default": True,
        },
    )
    assert second.status_code == 201

    listed = api_client.get("/api/v1/addresses/")
    defaults = [a for a in listed.data["results"] if a["is_default"]]
    assert len(defaults) == 1
    assert defaults[0]["id"] == second.data["id"]

    # Setting the first one back to default must un-default the second.
    api_client.patch(f"/api/v1/addresses/{first.data['id']}/", {"is_default": True})
    listed = api_client.get("/api/v1/addresses/")
    defaults = [a for a in listed.data["results"] if a["is_default"]]
    assert len(defaults) == 1
    assert defaults[0]["id"] == first.data["id"]


@pytest.mark.django_db
def test_speedy_offices_search(api_client, settings):
    from shipping.models import SpeedyOffice

    SpeedyOffice.objects.create(
        external_id="X1", name="Test office", city="Пловдив", address="ул. Тест 1"
    )
    resp = api_client.get("/api/v1/shipping/speedy/offices/", {"city": "Пловдив"})
    assert resp.status_code == 200
    assert len(resp.data) == 1


@pytest.mark.django_db
def test_speedy_quote(api_client):
    resp = api_client.post(
        "/api/v1/shipping/speedy/quote/",
        {"shipping_method": "speedy_office", "city": "Пловдив"},
    )
    assert resp.status_code == 200
    assert "shipping_cost_bgn" in resp.data


@pytest.mark.django_db
def test_speedy_quote_invalid_method(api_client):
    resp = api_client.post(
        "/api/v1/shipping/speedy/quote/", {"shipping_method": "teleport"}
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_pigeon_express_cities_search(api_client):
    with mock_pigeon_express_client(
        search_cities={"results": [{"id": "1", "name": "Пловдив"}], "meta": {}}
    ):
        resp = api_client.get(
            "/api/v1/shipping/pigeon-express/cities/", {"name": "Плов"}
        )
    assert resp.status_code == 200
    assert resp.data["results"][0]["name"] == "Пловдив"


@pytest.mark.django_db
def test_pigeon_express_offices_search(api_client):
    with mock_pigeon_express_client(
        search_offices={
            "results": [
                {
                    "id": "125",
                    "name": "Офис Пловдив",
                    "type": "office",
                    "address": "ул. Тест 1",
                    "city": {"name": "Пловдив"},
                    "postal_code": "4000",
                }
            ],
            "meta": {},
        }
    ):
        resp = api_client.get("/api/v1/shipping/pigeon-express/offices/")
    assert resp.status_code == 200
    assert resp.data["results"][0]["city_name"] == "Пловдив"


@pytest.mark.django_db
def test_pigeon_express_quote(api_client, settings):
    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    with mock_pigeon_express_client(
        calculate_shipping_cost={"total_price": "13.26", "currency": "BGN"}
    ):
        resp = api_client.post(
            "/api/v1/shipping/pigeon-express/quote/",
            {
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "125",
            },
        )
    assert resp.status_code == 200
    # Pigeon's price already includes VAT — stored exactly as quoted.
    assert resp.data["shipping_cost_bgn"] == "13.26"


@pytest.mark.django_db
def test_pigeon_express_quote_converts_eur_to_bgn(api_client, settings):
    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    with mock_pigeon_express_client(
        calculate_shipping_cost={"total_price": "10.00", "currency": "EUR"}
    ):
        resp = api_client.post(
            "/api/v1/shipping/pigeon-express/quote/",
            {
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "125",
            },
        )
    assert resp.status_code == 200
    assert resp.data["shipping_cost_bgn"] == "19.56"


@pytest.mark.django_db
def test_admin_pigeon_express_pickup_office_set_and_used_for_quotes(
    api_client, admin_user, settings
):
    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    api_client.force_authenticate(user=admin_user)
    resp = api_client.get("/api/v1/admin/pigeon-express/pickup-office/")
    assert resp.data == {"office_id": "1001", "office_name": ""}

    with mock_pigeon_express_client(
        get_office={"id": 77, "name": "Пловдив Тракия", "address": "бл. 200"}
    ):
        resp = api_client.put(
            "/api/v1/admin/pigeon-express/pickup-office/",
            {"office_id": "77"},
            format="json",
        )
    assert resp.status_code == 200
    assert resp.data == {"office_id": "77", "office_name": "Пловдив Тракия — бл. 200"}

    with mock_pigeon_express_client(
        calculate_shipping_cost={"total_price": "5.00", "currency": "BGN"}
    ) as client:
        api_client.post(
            "/api/v1/shipping/pigeon-express/quote/",
            {
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "125",
            },
        )
    assert client.calculate_shipping_cost.call_args.kwargs["pickup"] == {
        "pickup_type": "office",
        "pickup_office_id": "77",
    }


@pytest.mark.django_db
def test_admin_pigeon_express_pickup_office_rejects_unknown_id(api_client, admin_user):
    api_client.force_authenticate(user=admin_user)
    with mock_pigeon_express_client(get_office=None):
        resp = api_client.put(
            "/api/v1/admin/pigeon-express/pickup-office/",
            {"office_id": "999"},
            format="json",
        )
    assert resp.status_code == 400
    assert not SiteSettings.objects.exists()


@pytest.mark.django_db
def test_admin_pigeon_express_pickup_office_requires_admin(api_client):
    resp = api_client.get("/api/v1/admin/pigeon-express/pickup-office/")
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_pigeon_express_quote_invalid_method(api_client):
    resp = api_client.post(
        "/api/v1/shipping/pigeon-express/quote/", {"shipping_method": "teleport"}
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_search_multi_word_any_order(api_client):
    cat = Category.objects.create(external_id="chairs", slug="chairs", name="Столове")
    Product.objects.create(
        external_id="s1",
        slug="office-chair",
        name="Работен офис стол",
        category=cat,
        price_bgn="99.00",
    )
    Product.objects.create(
        external_id="s2",
        slug="other",
        name="Друг продукт",
        category=cat,
        price_bgn="5.00",
    )

    resp = api_client.get("/api/v1/search/", {"q": "стол офис"})
    assert resp.status_code == 200
    slugs = {r["slug"] for r in resp.data["results"]}
    assert slugs == {"office-chair"}


@pytest.mark.django_db
def test_search_ranks_name_matches_and_skips_description_only_matches(api_client):
    paper = Category.objects.create(external_id="paper", slug="paper", name="хартии")
    markers = Category.objects.create(external_id="mk", slug="mk", name="маркери")
    Product.objects.create(
        external_id="m1",
        slug="marker",
        name="текст маркер job",
        description="подходящ за копирна хартия",
        category=markers,
        price_bgn="2.00",
    )
    Product.objects.create(
        external_id="w1",
        slug="words",
        name="хартия цветна копирна",
        category=paper,
        price_bgn="8.00",
    )
    Product.objects.create(
        external_id="e1",
        slug="exact",
        name="копирна хартия а4",
        category=paper,
        price_bgn="9.00",
    )

    resp = api_client.get("/api/v1/search/", {"q": "копирна хартия"})
    # Exact phrase in the name first, then all words in the name; the marker
    # only mentions paper in its description, so it's left out.
    assert [r["slug"] for r in resp.data["results"]] == ["exact", "words"]

    # With no name/category match, descriptions are still searched.
    resp = api_client.get("/api/v1/search/", {"q": "подходящ"})
    assert [r["slug"] for r in resp.data["results"]] == ["marker"]


@pytest.mark.django_db
def test_search_matches_brand_and_category(api_client):
    from brands.models import Brand

    brand = Brand.objects.create(external_id="b1", slug="acme", name="Acme")
    cat = Category.objects.create(external_id="c1", slug="c1", name="TestCat")
    Product.objects.create(
        external_id="p1",
        slug="acme-thing",
        name="Нещо",
        brand=brand,
        category=cat,
        price_bgn="3.00",
    )

    resp = api_client.get("/api/v1/search/", {"q": "acme"})
    assert resp.status_code == 200
    assert any(r["slug"] == "acme-thing" for r in resp.data["results"])


@pytest.mark.django_db
def test_search_sort_filters_facets_and_pages(api_client):
    from brands.models import Brand

    acme = Brand.objects.create(external_id="b1", slug="acme", name="Acme")
    zeta = Brand.objects.create(external_id="b2", slug="zeta", name="Zeta")
    pens = Category.objects.create(external_id="c1", slug="pens", name="Химикалки")
    gel = Category.objects.create(
        external_id="c2", slug="gel", name="Гел химикалки", parent=pens
    )
    other = Category.objects.create(external_id="c3", slug="other", name="Други")
    for i, (brand, cat, price) in enumerate(
        [(acme, pens, "3.00"), (zeta, gel, "1.00"), (acme, other, "9.00")]
    ):
        Product.objects.create(
            external_id=f"p{i}",
            slug=f"pen-{i}",
            name=f"Химикалка {i}",
            brand=brand,
            category=cat,
            price_bgn=Decimal(price),
        )

    def slugs(**params):
        resp = api_client.get("/api/v1/search/", {"q": "Химикалка", **params})
        assert resp.status_code == 200
        return [r["slug"] for r in resp.data["results"]], resp.data

    found, data = slugs(ordering="price_bgn")
    assert found == ["pen-1", "pen-0", "pen-2"]
    assert data["count"] == 3
    assert {b["slug"]: b["count"] for b in data["brands"]} == {"acme": 2, "zeta": 1}
    assert {c["slug"] for c in data["categories"]} == {"pens", "gel", "other"}

    assert slugs(ordering="-price_bgn")[0] == ["pen-2", "pen-0", "pen-1"]
    assert slugs(ordering="-brand__name,name")[0] == ["pen-1", "pen-0", "pen-2"]

    # Brand filter; the brand facet still lists every brand.
    found, data = slugs(brands="acme", ordering="price_bgn")
    assert found == ["pen-0", "pen-2"]
    assert {b["slug"] for b in data["brands"]} == {"acme", "zeta"}

    # Category includes its subcategories.
    assert set(slugs(category="pens")[0]) == {"pen-0", "pen-1"}
    assert slugs(category="missing")[0] == []

    assert slugs(price_bgn__gte="2", price_bgn__lte="5")[0] == ["pen-0"]
    assert slugs(price_bgn__gte="nonsense")[1]["count"] == 3

    found, data = slugs(page="2")
    assert found == [] and data["count"] == 3 and data["page"] == 2


@pytest.mark.django_db
def test_order_flow(api_client, admin_user, sample_product):
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "customer_name": "Buyer",
            "items": [{"product_external_id": "272", "quantity": 2}],
        },
        format="json",
    )
    assert resp.status_code == 201
    number = resp.data["number"]
    api_client.force_authenticate(user=admin_user)
    confirm = api_client.post(f"/api/v1/admin/orders/{number}/confirm/")
    assert confirm.status_code == 200
    assert confirm.data["status"] == "confirmed"

    assert confirm.data["invoice"]["number"].startswith("INV-")

    # Re-confirming (defensive: shouldn't happen via normal flow since the
    # view guards on status==pending) must never mint a second invoice number.
    from orders.models import Order as OrderModel
    from orders.services import issue_invoice_for_order

    order = OrderModel.objects.get(number=number)
    same_invoice = issue_invoice_for_order(order)
    assert same_invoice.number == confirm.data["invoice"]["number"]


@pytest.mark.django_db
def test_my_orders_requires_auth(api_client):
    resp = api_client.get("/api/v1/my-orders/")
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_my_orders_scoped_to_owner(api_client, admin_user, sample_product):
    owner = User.objects.create_user(username="order-owner", password="pass12345")
    stranger = User.objects.create_user(username="order-stranger", password="pass12345")

    api_client.force_authenticate(user=owner)
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "owner@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]

    api_client.force_authenticate(user=admin_user)
    api_client.post(f"/api/v1/admin/orders/{number}/confirm/")

    api_client.force_authenticate(user=owner)
    mine = api_client.get("/api/v1/my-orders/")
    assert mine.data["count"] == 1
    detail = api_client.get(f"/api/v1/my-orders/{number}/")
    assert detail.status_code == 200
    assert detail.data["invoice"]["number"].startswith("INV-")

    # Customer isolation: another customer must never see or fetch this order.
    api_client.force_authenticate(user=stranger)
    theirs = api_client.get("/api/v1/my-orders/")
    assert theirs.data["count"] == 0
    denied = api_client.get(f"/api/v1/my-orders/{number}/")
    assert denied.status_code == 404


@pytest.mark.django_db
def test_invoice_pdf_download_requires_confirmation(api_client, sample_product):
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]
    user = User.objects.create_user(username="pending-owner", password="pass12345")
    from orders.models import Order as OrderModel

    order = OrderModel.objects.get(number=number)
    order.user = user
    order.save(update_fields=["user"])

    api_client.force_authenticate(user=user)
    resp = api_client.get(f"/api/v1/my-orders/{number}/invoice/")
    assert resp.status_code == 404


@pytest.mark.django_db
def test_invoice_pdf_download_customer_and_admin(
    api_client, admin_user, sample_product
):
    owner = User.objects.create_user(username="invoice-owner", password="pass12345")

    api_client.force_authenticate(user=owner)
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "owner@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]

    api_client.force_authenticate(user=admin_user)
    api_client.post(f"/api/v1/admin/orders/{number}/confirm/")

    admin_resp = api_client.get(f"/api/v1/admin/orders/{number}/invoice/")
    assert admin_resp.status_code == 200
    assert admin_resp["Content-Type"] == "application/pdf"
    assert admin_resp.content[:4] == b"%PDF"

    api_client.force_authenticate(user=owner)
    customer_resp = api_client.get(f"/api/v1/my-orders/{number}/invoice/")
    assert customer_resp.status_code == 200
    assert customer_resp.content[:4] == b"%PDF"
    # Named after the order ("Поръчка 45.pdf"), not the internal INV number.
    disposition = unquote(customer_resp["Content-Disposition"])
    assert f"Поръчка {number}.pdf" in disposition
    assert "INV-" not in disposition


@pytest.mark.django_db
def test_invoice_and_label_files_are_private(
    api_client, admin_user, sample_product, settings
):
    owner = User.objects.create_user(username="private-owner", password="pass12345")
    api_client.force_authenticate(user=owner)
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "private@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]
    api_client.force_authenticate(user=admin_user)
    api_client.post(f"/api/v1/admin/orders/{number}/confirm/")
    api_client.force_authenticate(user=owner)
    assert api_client.get(f"/api/v1/my-orders/{number}/invoice/").status_code == 200

    order = Order.objects.get(number=number)
    order.speedy_label_pdf.save("W1.pdf", ContentFile(b"%PDF label"))
    # Only under PRIVATE_MEDIA_ROOT (never in the Caddy-served media/), and
    # no public URL exists for them at all.
    for file in (order.invoice.pdf_file, order.speedy_label_pdf):
        assert Path(file.path).is_relative_to(Path(settings.PRIVATE_MEDIA_ROOT))
        assert not Path(file.path).is_relative_to(Path(settings.MEDIA_ROOT))
        with pytest.raises(ValueError):
            file.url  # noqa: B018

    # Serializers point at the permission-checked views, not at files.
    mine = api_client.get(f"/api/v1/my-orders/{number}/").data
    assert mine["invoice"]["pdf_file"] == f"/api/v1/my-orders/{number}/invoice/"
    assert mine["speedy_label_pdf"] is None  # no customer label endpoint

    api_client.force_authenticate(user=admin_user)
    data = api_client.get(f"/api/v1/admin/orders/{number}/").data
    assert data["invoice"]["pdf_file"] == f"/api/v1/admin/orders/{number}/invoice/"
    assert data["speedy_label_pdf"] == f"/api/v1/admin/orders/{number}/speedy-label/"
    assert data["pigeon_express_label_pdf"] is None
    assert api_client.get(data["speedy_label_pdf"]).content == b"%PDF label"

    # Django admin pages still open (its file widget would need a URL).
    django_admin = Client()
    django_admin.force_login(admin_user)
    for url in (
        f"/django-admin/orders/order/{order.pk}/change/",
        f"/django-admin/orders/invoice/{order.invoice.pk}/change/",
    ):
        assert django_admin.get(url).status_code == 200


@pytest.mark.django_db
def test_invoice_pdf_is_rerendered_when_cached_file_is_missing(
    api_client, admin_user, sample_product
):
    # e.g. a file orders 0021 could not move to PRIVATE_MEDIA_ROOT.
    api_client.force_authenticate(user=admin_user)
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "lost@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]
    api_client.post(f"/api/v1/admin/orders/{number}/confirm/")
    invoice = Order.objects.get(number=number).invoice
    invoice.pdf_file.name = "invoices/gone.pdf"
    invoice.save(update_fields=["pdf_file"])

    resp = api_client.get(f"/api/v1/my-orders/{number}/invoice/")
    assert resp.status_code == 200
    assert resp.content[:4] == b"%PDF"


@pytest.mark.django_db
def test_invoice_pdf_download_requires_owner(api_client, admin_user, sample_product):
    owner = User.objects.create_user(username="pdf-owner", password="pass12345")
    stranger = User.objects.create_user(username="pdf-stranger", password="pass12345")

    api_client.force_authenticate(user=owner)
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "owner2@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]

    api_client.force_authenticate(user=admin_user)
    api_client.post(f"/api/v1/admin/orders/{number}/confirm/")

    api_client.force_authenticate(user=stranger)
    resp = api_client.get(f"/api/v1/my-orders/{number}/invoice/")
    assert resp.status_code == 404


@pytest.mark.django_db
def test_order_uses_individual_price_not_frontend_price(api_client, sample_product):
    """Never trust a client-submitted price — the order must charge the
    customer's centrally-computed price (individual override here), and
    snapshot both the original and discounted price + a human-readable label."""
    from pricing.models import AdminPriceOverride

    vip = User.objects.create_user(username="vip-order", password="vippass")
    # Below sample_product's admin_price (1.00) - written directly via the
    # ORM (bypassing AdminPriceOverrideSerializer's save-time clamp) so this
    # also proves get_effective_price's own floor catches it independently.
    AdminPriceOverride.objects.create(
        product=sample_product, user=vip, client_price="0.50"
    )

    api_client.force_authenticate(user=vip)
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "vip@example.com",
            # Frontend sending a bogus price must be ignored entirely.
            "items": [{"product_external_id": "272", "quantity": 3}],
        },
        format="json",
    )
    assert resp.status_code == 201
    item = resp.data["items"][0]
    # 0.50 is below admin_price (1.00) - floored there instead.
    assert item["unit_price"] == "1.00"
    assert item["original_unit_price"] == "1.35"
    assert item["line_total"] == "3.00"
    assert item["discount_label"] == "Индивидуална цена"
    assert float(resp.data["subtotal_bgn"]) == 3.00


@pytest.mark.django_db
def test_order_checkout_speedy_address(api_client, sample_product):
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "customer_phone": "0888123456",
            "items": [{"product_external_id": "272", "quantity": 1}],
            "shipping_method": "speedy_address",
            "delivery_address_line": "ul. Test 1",
            "delivery_city": "Пловдив",
        },
        format="json",
    )
    assert resp.status_code == 201
    assert resp.data["shipping_method"] == "speedy_address"
    # Speedy isn't actually charged for right now (confirmed with the
    # client) - the mock quote still runs (see calculate_price being
    # called in create_order) but the result is discarded, not charged.
    assert float(resp.data["shipping_cost_bgn"]) == 0
    # total = (items + shipping) * (1 + VAT_RATE_PERCENT/100), snapshotted on the order.
    taxable = float(resp.data["shipping_cost_bgn"]) + 1.35 * 1
    expected_total = round(
        taxable * (1 + float(resp.data["vat_rate_percent"]) / 100), 2
    )
    assert round(float(resp.data["total_bgn"]), 2) == expected_total


@pytest.mark.django_db
def test_order_checkout_broffice_single_free_text_address(api_client, sample_product):
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
            "shipping_method": "speedy_address",
            "delivery_address_line": "Пловдив, ул. Тест 1, вх. Б",
        },
        format="json",
    )
    assert resp.status_code == 201
    order = Order.objects.get(number=resp.data["number"])
    assert order.delivery_city == ""
    assert order.delivery_address_display == "Пловдив, ул. Тест 1, вх. Б"


@pytest.mark.django_db
def test_order_checkout_accepts_bank_transfer_payment_method(
    api_client, sample_product
):
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "customer_phone": "0888123456",
            "items": [{"product_external_id": "272", "quantity": 1}],
            "payment_method": "bank_transfer",
        },
        format="json",
    )
    assert resp.status_code == 201
    assert resp.data["payment_method"] == "bank_transfer"


@pytest.mark.django_db
def test_order_checkout_speedy_address_missing_fields(api_client, sample_product):
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
            "shipping_method": "speedy_address",
        },
        format="json",
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_order_checkout_speedy_address_autosaves_address_for_logged_in_customer(
    api_client, sample_product
):
    from accounts.models import Address

    user = User.objects.create_user(username="addr-buyer", password="pass12345")
    api_client.force_authenticate(user=user)

    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "customer_name": "Иван Иванов",
            "customer_phone": "0888123456",
            "items": [{"product_external_id": "272", "quantity": 1}],
            "shipping_method": "speedy_address",
            "delivery_address_line": "ul. Test 1",
            "delivery_city": "Пловдив",
            "delivery_post_code": "4000",
        },
        format="json",
    )
    assert resp.status_code == 201
    addresses = Address.objects.filter(user=user)
    assert addresses.count() == 1
    address = addresses.first()
    assert address.label == "Адрес 1"
    assert address.is_default is True
    assert address.address_line == "ul. Test 1"

    # A second order with a genuinely different address adds a second one.
    resp2 = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "customer_name": "Иван Иванов",
            "customer_phone": "0888123456",
            "items": [{"product_external_id": "272", "quantity": 1}],
            "shipping_method": "speedy_address",
            "delivery_address_line": "ul. Different 2",
            "delivery_city": "Варна",
        },
        format="json",
    )
    assert resp2.status_code == 201
    assert Address.objects.filter(user=user).count() == 2
    new_address = Address.objects.get(user=user, address_line="ul. Different 2")
    assert new_address.label == "Адрес 2"
    assert new_address.is_default is False

    # Re-using the exact same first address again doesn't create a duplicate.
    resp3 = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "customer_name": "Иван Иванов",
            "customer_phone": "0888123456",
            "items": [{"product_external_id": "272", "quantity": 1}],
            "shipping_method": "speedy_address",
            "delivery_address_line": "ul. Test 1",
            "delivery_city": "Пловдив",
            "delivery_post_code": "4000",
        },
        format="json",
    )
    assert resp3.status_code == 201
    assert Address.objects.filter(user=user).count() == 2


@pytest.mark.django_db
def test_order_checkout_speedy_address_autosaves_company_info(
    api_client, sample_product
):
    from accounts.models import Address

    user = User.objects.create_user(username="company-buyer", password="pass12345")
    api_client.force_authenticate(user=user)

    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "customer_name": "Иван Иванов",
            "customer_phone": "0888123456",
            "items": [{"product_external_id": "272", "quantity": 1}],
            "shipping_method": "speedy_address",
            "delivery_address_line": "ul. Test 1",
            "delivery_city": "Пловдив",
            "is_company_order": True,
            "company_name": "Тест ЕООД",
            "company_eik": "123456789",
            "company_vat_number": "BG123456789",
            "company_address": "ул. Регистрация 1",
            "company_mol": "Петър Петров",
        },
        format="json",
    )
    assert resp.status_code == 201
    address = Address.objects.get(user=user)
    assert address.is_company is True
    assert address.company_name == "Тест ЕООД"
    assert address.company_eik == "123456789"
    assert address.company_mol == "Петър Петров"

    # A later non-company order re-using the same address must not wipe the
    # saved company info - only a company order overwrites it.
    resp2 = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "customer_name": "Иван Иванов",
            "customer_phone": "0888123456",
            "items": [{"product_external_id": "272", "quantity": 1}],
            "shipping_method": "speedy_address",
            "delivery_address_line": "ul. Test 1",
            "delivery_city": "Пловдив",
        },
        format="json",
    )
    assert resp2.status_code == 201
    address.refresh_from_db()
    assert address.is_company is True
    assert address.company_name == "Тест ЕООД"


@pytest.mark.django_db
def test_order_checkout_speedy_office(api_client, sample_product):
    from shipping.models import SpeedyOffice

    office = SpeedyOffice.objects.create(
        external_id="OFF-1", name="Test office", city="Пловдив", address="ул. Тест 1"
    )
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
            "shipping_method": "speedy_office",
            "speedy_office_id": office.external_id,
        },
        format="json",
    )
    assert resp.status_code == 201
    assert resp.data["speedy_office_name"] == "Test office"


@pytest.mark.django_db
def test_order_checkout_speedy_office_unknown(api_client, sample_product):
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
            "shipping_method": "speedy_office",
            "speedy_office_id": "does-not-exist",
        },
        format="json",
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_order_checkout_pigeon_express_office(api_client, sample_product, settings):
    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    with mock_pigeon_express_client(
        get_office={"id": "125", "name": "Офис Пловдив"},
        calculate_shipping_cost={"total_price": "5.00", "currency": "BGN"},
    ):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "125",
                "prices_include_vat": True,
            },
            format="json",
        )
    assert resp.status_code == 201
    assert resp.data["pigeon_express_office_name"] == "Офис Пловдив"
    # Shipping isn't charged: the customer pays Pigeon on delivery, so the
    # total is just the products + their VAT (ordered "с ДДС" here).
    assert resp.data["shipping_cost_bgn"] == "0.00"
    order = Order.objects.get(number=resp.data["number"])
    assert order.shipping_paid_on_delivery
    assert order.vat_amount_bgn == (order.subtotal_bgn * Decimal("0.2")).quantize(
        Decimal("0.01")
    )
    assert order.total_bgn == order.subtotal_bgn + order.vat_amount_bgn


@pytest.mark.django_db
def test_order_checkout_pigeon_express_office_unknown(api_client, sample_product):
    with mock_pigeon_express_client(get_office=None):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "does-not-exist",
            },
            format="json",
        )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_order_checkout_pigeon_express_address(api_client, sample_product, settings):
    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    with mock_pigeon_express_client(
        get_city={"id": "68134", "name": "София"},
        calculate_shipping_cost={"total_price": "5.00", "currency": "BGN"},
    ):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
                "shipping_method": "pigeon_express_address",
                "pigeon_express_city_id": "68134",
                "pigeon_express_additional_info": "до входа",
            },
            format="json",
        )
    assert resp.status_code == 201
    assert resp.data["pigeon_express_city_name"] == "София"


@pytest.mark.django_db
def test_pigeon_express_weight_estimate_from_product_specs(api_client, settings):
    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    cat = Category.objects.create(external_id="2", slug="weighted-cat", name="Cat")
    Product.objects.create(
        external_id="500",
        slug="weighted-product",
        name="Weighted Product",
        category=cat,
        price_bgn="1.35",
        client_price="1.35",
        specifications={"Тегло (кг)": "2.5"},
    )
    with mock_pigeon_express_client(
        get_office={"id": "125", "name": "Офис Пловдив"},
        calculate_shipping_cost={"total_price": "5.00", "currency": "BGN"},
    ):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "500", "quantity": 2}],
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "125",
            },
            format="json",
        )
    assert resp.status_code == 201
    # 2.5kg per unit x 2 units — a hint only, not written anywhere yet.
    assert resp.data["pigeon_express_suggested_weight_kg"] == "5.00"
    assert resp.data["pigeon_express_package_weight_kg"] is None


@pytest.mark.django_db
def test_admin_pigeon_express_package_update(
    api_client, admin_user, sample_product, settings
):
    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    with mock_pigeon_express_client(
        get_office={"id": "125", "name": "Офис Пловдив"},
        calculate_shipping_cost={"total_price": "5.00", "currency": "BGN"},
    ):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "125",
            },
            format="json",
        )
    number = resp.data["number"]

    api_client.force_authenticate(user=admin_user)
    package_resp = api_client.post(
        f"/api/v1/admin/orders/{number}/pigeon-express-package/",
        {"weight_kg": "3.5", "length_cm": "30", "width_cm": "20", "height_cm": "15"},
        format="json",
    )
    api_client.force_authenticate(user=None)

    assert package_resp.status_code == 200
    assert package_resp.data["pigeon_express_package_weight_kg"] == "3.50"
    order = Order.objects.get(number=number)
    assert order.pigeon_express_package_length_cm == Decimal("30.00")


@pytest.mark.django_db
def test_admin_pigeon_express_package_frozen_after_shipment(
    api_client, admin_user, sample_product, settings
):
    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    with mock_pigeon_express_client(
        get_office={"id": "125", "name": "Офис Пловдив"},
        calculate_shipping_cost={"total_price": "5.00", "currency": "BGN"},
    ):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "125",
            },
            format="json",
        )
    number = resp.data["number"]

    api_client.force_authenticate(user=admin_user)
    with mock_pigeon_express_client(
        create_shipment={"reference_number": "459073686609", "label_pdf": None}
    ):
        api_client.post(f"/api/v1/admin/orders/{number}/confirm/")

    package_resp = api_client.post(
        f"/api/v1/admin/orders/{number}/pigeon-express-package/",
        {"weight_kg": "3.5"},
        format="json",
    )
    api_client.force_authenticate(user=None)
    assert package_resp.status_code == 400


@pytest.mark.django_db
def test_admin_order_confirm_creates_pigeon_express_shipment(
    api_client, admin_user, sample_product, settings, mailoutbox
):
    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    with mock_pigeon_express_client(
        get_office={"id": "125", "name": "Офис Пловдив"},
        calculate_shipping_cost={"total_price": "5.00", "currency": "BGN"},
    ):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "125",
            },
            format="json",
        )
    number = resp.data["number"]

    api_client.force_authenticate(user=admin_user)
    with mock_pigeon_express_client(
        create_shipment={
            "reference_number": "459073686609",
            "label_pdf": "SGVsbG8=",  # base64 "Hello"
            "label_content_type": "application/pdf",
        }
    ) as client:
        confirm_resp = api_client.post(f"/api/v1/admin/orders/{number}/confirm/")
    api_client.force_authenticate(user=None)

    assert confirm_resp.status_code == 200
    # Shipping isn't in the order total — Pigeon collects it from the customer.
    shipment_kwargs = client.create_shipment.call_args.kwargs
    assert shipment_kwargs["who_pays"] == "receiver"
    order = Order.objects.get(number=number)
    # Cash on delivery (the default payment method): the courier also
    # collects the order total, in EUR.
    assert shipment_kwargs["service_codes"] == {
        "cod_amount": float(bgn_to_eur(order.total_bgn))
    }
    assert order.pigeon_express_reference_number == "459073686609"
    assert order.pigeon_express_label_pdf.name
    # Shipment is created before the customer email, so it carries the link.
    customer_email = next(m for m in mailoutbox if m.to == ["buyer@example.com"])
    tracking_url = "https://track.pigeonexpress.com/?tracking_number=459073686609"
    assert tracking_url in customer_email.body
    # Real delivery method + office name, not the internal method code.
    html = customer_email.alternatives[0][0]
    assert "До офис на Pigeon Express — Офис Пловдив" in html
    assert "pigeon_express_office" not in html
    assert "Офис: Офис Пловдив" in customer_email.body
    assert "Доставката се заплаща на куриера при получаване." in html
    assert "Доставката се заплаща на куриера при получаване." in customer_email.body


@pytest.mark.django_db
def test_pigeon_express_price_table(api_client, settings):
    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    settings.PIGEON_EXPRESS_PRICE_TABLE_KG = ["1", "6", "10"]

    def quote(*, pickup, delivery, packages):
        weight = packages[0]["weight"]
        if weight == 10:
            raise PigeonExpressAPIError("Too heavy", status_code=422)
        return {"total_price": str(weight + 3), "currency": "BGN"}

    with mock_pigeon_express_client() as client:
        client.calculate_shipping_cost.side_effect = quote
        resp = api_client.post(
            "/api/v1/shipping/pigeon-express/price-table/",
            {
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "1",
            },
            format="json",
        )
    assert resp.status_code == 200
    # Each bracket priced at its upper weight; the one Pigeon rejects is left out.
    assert resp.data["results"] == [
        {"from_kg": "0", "to_kg": "1", "price_bgn": "4.00"},
        {"from_kg": "1", "to_kg": "6", "price_bgn": "9.00"},
    ]


@pytest.mark.django_db
def test_pigeon_express_price_table_all_brackets_fail(api_client, settings):
    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    with mock_pigeon_express_client() as client:
        client.calculate_shipping_cost.side_effect = PigeonExpressAPIError(
            "Down", status_code=500
        )
        resp = api_client.post(
            "/api/v1/shipping/pigeon-express/price-table/",
            {
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "1",
            },
            format="json",
        )
    assert resp.status_code == 502


@pytest.mark.django_db
def test_admin_pigeon_express_label_download_404_before_shipment(
    api_client, admin_user, sample_product
):
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]

    api_client.force_authenticate(user=admin_user)
    label_resp = api_client.get(f"/api/v1/admin/orders/{number}/pigeon-express-label/")
    api_client.force_authenticate(user=None)
    assert label_resp.status_code == 404


@pytest.mark.django_db
def test_admin_order_confirm_creates_speedy_shipment(
    api_client, admin_user, sample_product, settings
):
    from unittest import mock

    from shipping.models import SpeedyOffice

    settings.SHIPPING_SPEEDY_CLIENT = "shipping.speedy.SpeedyRestClient"
    settings.SPEEDY_USERNAME = "u"
    settings.SPEEDY_PASSWORD = "p"
    SpeedyOffice.objects.create(
        external_id="77", name="Офис Тест", city="Пловдив", address="ул. 1"
    )
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "customer_phone": "0888123456",
            "items": [{"product_external_id": "272", "quantity": 1}],
            "shipping_method": "speedy_office",
            "speedy_office_id": "77",
        },
        format="json",
    )
    assert resp.status_code == 201
    number = resp.data["number"]

    def fake_post(url, json, timeout):
        reply = mock.Mock(ok=True)
        if url.endswith("/print/"):
            reply.headers = {"content-type": "application/pdf"}
            reply.content = b"%PDF-1.5"
        else:
            reply.headers = {"content-type": "application/json"}
            reply.json.return_value = {"id": "63791513102"}
        return reply

    api_client.force_authenticate(user=admin_user)
    with mock.patch("shipping.speedy.requests.post", side_effect=fake_post) as post:
        confirm_resp = api_client.post(f"/api/v1/admin/orders/{number}/confirm/")
        label_resp = api_client.get(f"/api/v1/admin/orders/{number}/speedy-label/")
    api_client.force_authenticate(user=None)

    assert confirm_resp.status_code == 200
    shipment = post.call_args_list[0].kwargs["json"]
    assert shipment["recipient"]["pickupOfficeId"] == 77
    assert shipment["ref1"] == number
    assert Order.objects.get(number=number).speedy_waybill_number == "63791513102"
    assert label_resp.status_code == 200
    assert label_resp.content == b"%PDF-1.5"


@pytest.mark.django_db
def test_favorites_require_auth(api_client, sample_product):
    resp = api_client.post("/api/v1/favorites/", {"product_id": sample_product.id})
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_favorites_add_list_remove(api_client, sample_product):
    user = User.objects.create_user(username="fan", password="fanpass")
    api_client.force_authenticate(user=user)

    resp = api_client.post("/api/v1/favorites/", {"product_id": sample_product.id})
    assert resp.status_code == 201
    assert resp.data["product"]["external_id"] == "272"

    listed = api_client.get("/api/v1/favorites/")
    assert len(listed.data["results"]) == 1

    fav_id = resp.data["id"]
    resp = api_client.delete(f"/api/v1/favorites/{fav_id}/")
    assert resp.status_code == 204
    listed = api_client.get("/api/v1/favorites/")
    assert len(listed.data["results"]) == 0


@pytest.mark.django_db
def test_favorites_are_per_user(api_client, sample_product):
    owner = User.objects.create_user(username="owner", password="ownerpass")
    stranger = User.objects.create_user(username="stranger", password="strangerpass")

    api_client.force_authenticate(user=owner)
    api_client.post("/api/v1/favorites/", {"product_id": sample_product.id})

    api_client.force_authenticate(user=stranger)
    listed = api_client.get("/api/v1/favorites/")
    assert len(listed.data["results"]) == 0


@pytest.mark.django_db
def test_favorites_toggle(api_client, sample_product):
    user = User.objects.create_user(username="toggler", password="togglepass")
    api_client.force_authenticate(user=user)

    resp = api_client.post(
        "/api/v1/favorites/toggle/", {"product_id": sample_product.id}
    )
    assert resp.status_code == 200
    assert resp.data["favorited"] is True

    resp = api_client.post(
        "/api/v1/favorites/toggle/", {"product_id": sample_product.id}
    )
    assert resp.data["favorited"] is False


@pytest.mark.django_db
def test_activity_tracking_requires_auth(api_client, sample_product):
    resp = api_client.post("/api/v1/activity/track/", {"product_id": sample_product.id})
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_activity_tracking_increments_view_count(api_client, sample_product):
    user = User.objects.create_user(username="viewer", password="viewerpass")
    api_client.force_authenticate(user=user)

    resp = api_client.post("/api/v1/activity/track/", {"product_id": sample_product.id})
    assert resp.status_code == 200
    assert resp.data["view_count"] == 1

    resp = api_client.post("/api/v1/activity/track/", {"product_id": sample_product.id})
    assert resp.data["view_count"] == 2


@pytest.mark.django_db
def test_admin_customer_activity_requires_admin(api_client, sample_product):
    user = User.objects.create_user(username="viewer2", password="viewerpass")
    api_client.force_authenticate(user=user)
    api_client.post("/api/v1/activity/track/", {"product_id": sample_product.id})

    resp = api_client.get(f"/api/v1/admin/customers/{user.id}/activity/")
    assert resp.status_code == 403


@pytest.mark.django_db
def test_admin_dashboard_stats_requires_admin(api_client):
    resp = api_client.get("/api/v1/admin/dashboard/stats/")
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_admin_dashboard_stats(api_client, admin_user, sample_product):
    User.objects.create_user(username="cust-a", password="pass12345")
    api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )

    api_client.force_authenticate(user=admin_user)
    resp = api_client.get("/api/v1/admin/dashboard/stats/")
    assert resp.status_code == 200
    assert resp.data["pending_orders"] == 1
    assert resp.data["total_customers"] == 1
    assert resp.data["total_products"] == 1


@pytest.mark.django_db
def test_admin_customer_activity_visible_to_admin(
    api_client, admin_user, sample_product
):
    sample_product.supplier_id = "13037"
    sample_product.save(update_fields=["supplier_id"])
    user = User.objects.create_user(username="viewer3", password="viewerpass")
    api_client.force_authenticate(user=user)
    api_client.post("/api/v1/activity/track/", {"product_id": sample_product.id})

    api_client.force_authenticate(user=admin_user)
    resp = api_client.get(f"/api/v1/admin/customers/{user.id}/activity/")
    assert resp.status_code == 200
    assert len(resp.data) == 1
    assert resp.data[0]["product_name"] == sample_product.name
    assert resp.data[0]["product_number"] == "13037"


@pytest.mark.django_db
def test_admin_customers_list_requires_admin(api_client):
    resp = api_client.get("/api/v1/admin/customers/")
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_admin_customers_list_counts(api_client, admin_user, sample_product):
    customer = User.objects.create_user(username="listed", password="pass12345")
    from promotions.models import Promotion

    Promotion.objects.create(
        name="For listed",
        discount_type="percent",
        value="5.00",
        scope="user",
        user=customer,
    )

    api_client.force_authenticate(user=admin_user)
    resp = api_client.get("/api/v1/admin/customers/")
    assert resp.status_code == 200
    row = next(c for c in resp.data["results"] if c["id"] == customer.id)
    assert row["promotion_count"] == 1
    assert row["cart_item_count"] == 0


@pytest.mark.django_db
def test_admin_can_delete_customer(api_client, admin_user):
    customer = User.objects.create_user(username="to-delete", password="pass12345")
    api_client.force_authenticate(user=admin_user)

    resp = api_client.delete(f"/api/v1/admin/customers/{customer.id}/")
    assert resp.status_code == 204
    assert not User.objects.filter(id=customer.id).exists()


@pytest.mark.django_db
def test_admin_delete_customer_requires_admin(api_client):
    customer = User.objects.create_user(username="protected", password="pass12345")
    resp = api_client.delete(f"/api/v1/admin/customers/{customer.id}/")
    assert resp.status_code in (401, 403)
    assert User.objects.filter(id=customer.id).exists()


@pytest.mark.django_db
def test_admin_cannot_delete_staff_via_customers_endpoint(api_client, admin_user):
    other_staff = User.objects.create_user(
        username="other-staff", password="pass12345", is_staff=True
    )
    api_client.force_authenticate(user=admin_user)

    resp = api_client.delete(f"/api/v1/admin/customers/{other_staff.id}/")
    assert resp.status_code == 404
    assert User.objects.filter(id=other_staff.id).exists()


@pytest.mark.django_db
def test_deleting_customer_preserves_their_orders(
    api_client, admin_user, sample_product
):
    customer = User.objects.create_user(username="had-orders", password="pass12345")
    api_client.force_authenticate(user=customer)
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "had-orders@example.com",
            "items": [{"product_external_id": "272", "quantity": 1}],
        },
        format="json",
    )
    number = resp.data["number"]

    api_client.force_authenticate(user=admin_user)
    api_client.delete(f"/api/v1/admin/customers/{customer.id}/")

    order = Order.objects.get(number=number)
    assert order.user_id is None
    assert order.customer_email == "had-orders@example.com"


@pytest.mark.django_db
def test_admin_customer_cart_management(api_client, admin_user, sample_product):
    customer = User.objects.create_user(username="cart-owner", password="pass12345")

    api_client.force_authenticate(user=admin_user)
    resp = api_client.get(f"/api/v1/admin/customers/{customer.id}/cart/")
    assert resp.status_code == 200
    assert resp.data["items"] == []

    resp = api_client.post(
        f"/api/v1/admin/customers/{customer.id}/cart/items/",
        {"product_id": sample_product.id, "quantity": 2},
    )
    assert resp.status_code == 201
    assert len(resp.data["items"]) == 1
    item = resp.data["items"][0]
    assert item["quantity"] == 2
    assert item["unit_price"] == "1.35"
    assert resp.data["subtotal_bgn"] == "2.70"
    item_id = item["item_id"]

    resp = api_client.patch(
        f"/api/v1/admin/customers/{customer.id}/cart/items/{item_id}/",
        {"quantity": 5},
    )
    assert resp.status_code == 200
    assert resp.data["items"][0]["quantity"] == 5

    resp = api_client.delete(
        f"/api/v1/admin/customers/{customer.id}/cart/items/{item_id}/"
    )
    assert resp.status_code == 200
    assert resp.data["items"] == []


@pytest.mark.django_db
def test_admin_customer_cart_uses_individual_price(
    api_client, admin_user, sample_product
):
    """The cart's price must come from the same centralized pricing engine
    used at checkout, never a stored/frontend-supplied number."""
    from pricing.models import AdminPriceOverride

    customer = User.objects.create_user(username="vip-cart", password="pass12345")
    # Above sample_product's admin_price (1.00), so the reseller-cost floor
    # doesn't interfere with what this test actually checks.
    AdminPriceOverride.objects.create(
        product=sample_product, user=customer, client_price="1.10"
    )

    api_client.force_authenticate(user=admin_user)
    api_client.post(
        f"/api/v1/admin/customers/{customer.id}/cart/items/",
        {"product_id": sample_product.id, "quantity": 1},
    )
    resp = api_client.get(f"/api/v1/admin/customers/{customer.id}/cart/")
    assert resp.data["items"][0]["unit_price"] == "1.10"
    assert resp.data["items"][0]["price_source"] == "Индивидуална цена"


@pytest.mark.django_db
def test_password_reset_request_always_returns_200(api_client):
    User.objects.create_user(
        username="reset-me", password="oldpass123", email="reset@example.com"
    )
    resp = api_client.post(
        "/api/v1/auth/password-reset/", {"email": "reset@example.com"}
    )
    assert resp.status_code == 200
    # Non-existent email must look identical — no account enumeration.
    resp = api_client.post(
        "/api/v1/auth/password-reset/", {"email": "nobody@example.com"}
    )
    assert resp.status_code == 200


@pytest.mark.django_db
def test_password_reset_confirm_flow(api_client):
    from django.contrib.auth.tokens import default_token_generator
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    user = User.objects.create_user(username="reset-flow", password="oldpass123")
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)

    resp = api_client.post(
        "/api/v1/auth/password-reset/confirm/",
        {"uid": uid, "token": token, "new_password": "brandnewpass456"},
    )
    assert resp.status_code == 200

    user.refresh_from_db()
    assert user.check_password("brandnewpass456")

    # The same token must not work twice — check_token ties it to the
    # password hash, which just changed.
    resp = api_client.post(
        "/api/v1/auth/password-reset/confirm/",
        {"uid": uid, "token": token, "new_password": "anotherpass789"},
    )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_password_reset_confirm_rejects_bad_token(api_client):
    user = User.objects.create_user(username="reset-bad", password="oldpass123")
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    uid = urlsafe_base64_encode(force_bytes(user.pk))
    resp = api_client.post(
        "/api/v1/auth/password-reset/confirm/",
        {"uid": uid, "token": "not-a-real-token", "new_password": "brandnewpass456"},
    )
    assert resp.status_code == 400
    user.refresh_from_db()
    assert user.check_password("oldpass123")


@pytest.mark.django_db
def test_admin_customer_cart_requires_admin(api_client, sample_product):
    other = User.objects.create_user(username="not-admin", password="pass12345")
    api_client.force_authenticate(user=other)
    resp = api_client.get(f"/api/v1/admin/customers/{other.id}/cart/")
    assert resp.status_code == 403


@pytest.mark.django_db
def test_my_cart_requires_auth(api_client):
    resp = api_client.get("/api/v1/cart/")
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_my_cart_add_update_remove(api_client, sample_product):
    user = User.objects.create_user(username="cart-self", password="pass12345")
    api_client.force_authenticate(user=user)

    resp = api_client.get("/api/v1/cart/")
    assert resp.status_code == 200
    assert resp.data["items"] == []

    resp = api_client.post(
        "/api/v1/cart/items/", {"product_id": sample_product.id, "quantity": 2}
    )
    assert resp.status_code == 201
    item = resp.data["items"][0]
    assert item["quantity"] == 2
    assert item["unit_price"] == "1.35"
    assert item["product_slug"] == sample_product.slug
    item_id = item["item_id"]

    resp = api_client.patch(f"/api/v1/cart/items/{item_id}/", {"quantity": 5})
    assert resp.status_code == 200
    assert resp.data["items"][0]["quantity"] == 5

    resp = api_client.delete(f"/api/v1/cart/items/{item_id}/")
    assert resp.status_code == 200
    assert resp.data["items"] == []


@pytest.mark.django_db
def test_my_cart_isolated_per_customer(api_client, sample_product):
    owner = User.objects.create_user(username="cart-owner-2", password="pass12345")
    stranger = User.objects.create_user(
        username="cart-stranger-2", password="pass12345"
    )

    api_client.force_authenticate(user=owner)
    resp = api_client.post(
        "/api/v1/cart/items/", {"product_id": sample_product.id, "quantity": 1}
    )
    item_id = resp.data["items"][0]["item_id"]

    api_client.force_authenticate(user=stranger)
    empty = api_client.get("/api/v1/cart/")
    assert empty.data["items"] == []

    # A stranger must never be able to mutate someone else's cart item, even
    # by guessing/reusing another cart's item id.
    resp = api_client.patch(f"/api/v1/cart/items/{item_id}/", {"quantity": 9})
    assert resp.status_code == 404
    resp = api_client.delete(f"/api/v1/cart/items/{item_id}/")
    assert resp.status_code == 404

    api_client.force_authenticate(user=owner)
    still_there = api_client.get("/api/v1/cart/")
    assert still_there.data["items"][0]["quantity"] == 1


@pytest.mark.django_db
def test_customer_and_admin_cart_share_one_source_of_truth(
    api_client, admin_user, sample_product
):
    """The critical guarantee: whatever the customer adds via their own
    storefront cart endpoint is exactly what admin sees for that customer,
    and whatever admin adds/changes is exactly what the customer sees when
    they fetch their own cart — because both read/write the same Cart row."""
    customer = User.objects.create_user(
        username="shared-cart-cust", password="pass12345"
    )
    other_product = Product.objects.create(
        external_id="900",
        slug="other-shared-product",
        name="Other Shared Product",
        price_bgn="9.00",
        client_price="9.00",
    )

    # Customer adds a product via their OWN storefront cart endpoint.
    api_client.force_authenticate(user=customer)
    api_client.post(
        "/api/v1/cart/items/", {"product_id": sample_product.id, "quantity": 1}
    )

    # Admin opens that same customer and must see exactly that item.
    api_client.force_authenticate(user=admin_user)
    admin_view = api_client.get(f"/api/v1/admin/customers/{customer.id}/cart/")
    assert len(admin_view.data["items"]) == 1
    assert admin_view.data["items"][0]["product_id"] == sample_product.id

    # Admin adds a second product and bumps the first item's quantity.
    first_item_id = admin_view.data["items"][0]["item_id"]
    api_client.patch(
        f"/api/v1/admin/customers/{customer.id}/cart/items/{first_item_id}/",
        {"quantity": 4},
    )
    api_client.post(
        f"/api/v1/admin/customers/{customer.id}/cart/items/",
        {"product_id": other_product.id, "quantity": 3},
    )

    # Customer fetching their OWN cart must see both admin-made changes.
    api_client.force_authenticate(user=customer)
    mine = api_client.get("/api/v1/cart/")
    assert len(mine.data["items"]) == 2
    by_product = {i["product_id"]: i for i in mine.data["items"]}
    assert by_product[sample_product.id]["quantity"] == 4
    assert by_product[other_product.id]["quantity"] == 3

    # Customer removes an item themselves; admin must see it gone too.
    removed_item_id = by_product[other_product.id]["item_id"]
    api_client.delete(f"/api/v1/cart/items/{removed_item_id}/")

    api_client.force_authenticate(user=admin_user)
    admin_view_2 = api_client.get(f"/api/v1/admin/customers/{customer.id}/cart/")
    assert len(admin_view_2.data["items"]) == 1
    assert admin_view_2.data["items"][0]["product_id"] == sample_product.id


@pytest.mark.django_db
def test_admin_portal_user_without_staff_can_access_admin_api(api_client):
    """The frontend's route guard (AdminRoute.tsx) lets a user into /admin/*
    based on profile.is_admin_portal, not is_staff — the API must honor the
    same rule (IsAdminPortalUser in api/views.py), or a portal-only admin
    would get past the frontend gate and then have every API call 403."""
    from accounts.models import Profile

    portal_user = User.objects.create_user(username="portal-only", password="pass12345")
    Profile.objects.update_or_create(
        user=portal_user, defaults={"is_admin_portal": True}
    )

    api_client.force_authenticate(user=portal_user)
    resp = api_client.get("/api/v1/admin/products/")
    assert resp.status_code == 200


@pytest.mark.django_db
def test_non_admin_user_cannot_access_admin_api(api_client):
    plain_user = User.objects.create_user(username="plain", password="pass12345")
    api_client.force_authenticate(user=plain_user)
    resp = api_client.get("/api/v1/admin/products/")
    assert resp.status_code == 403


@pytest.mark.django_db
def test_login_endpoint_is_rate_limited(api_client):
    for _ in range(10):
        resp = api_client.post(
            "/api/v1/auth/login/", {"username": "nobody", "password": "wrong"}
        )
        assert resp.status_code == 400
    # 11th attempt within the same minute -> throttled, not a normal
    # "invalid credentials" response.
    resp = api_client.post(
        "/api/v1/auth/login/", {"username": "nobody", "password": "wrong"}
    )
    assert resp.status_code == 429


@pytest.mark.django_db
def test_order_client_cannot_drop_vat(api_client, sample_product, settings):
    # prices_include_vat=False used to place a 0%-VAT order (20% cheaper,
    # invoice without VAT). Now it's ignored: VAT is always charged.
    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    with mock_pigeon_express_client(
        get_office={"id": "125", "name": "Офис Пловдив"},
        calculate_shipping_cost={"total_price": "5.00", "currency": "BGN"},
    ):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "125",
                "prices_include_vat": False,
            },
            format="json",
        )
    assert resp.status_code == 201
    order = Order.objects.get(number=resp.data["number"])
    assert order.vat_rate_percent == settings.VAT_RATE_PERCENT
    assert order.vat_amount_bgn > 0
    assert order.total_bgn > order.subtotal_bgn


@pytest.mark.django_db
def test_order_without_vat_choice_still_charges_vat(
    api_client, sample_product, settings
):
    # No flag sent: VAT regardless of the site's display default.
    for default in (False, True):
        settings.PRICES_INCLUDE_VAT = default
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
            },
            format="json",
        )
        assert resp.status_code == 201
        order = Order.objects.get(number=resp.data["number"])
        assert order.vat_rate_percent == settings.VAT_RATE_PERCENT


def _create_pigeon_express_order(api_client, reference_number):
    with mock_pigeon_express_client(
        get_office={"id": "125", "name": "Офис Пловдив"},
        calculate_shipping_cost={"total_price": "5.00", "currency": "BGN"},
    ):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
                "shipping_method": "pigeon_express_office",
                "pigeon_express_office_id": "125",
            },
            format="json",
        )
    Order.objects.filter(number=resp.data["number"]).update(
        pigeon_express_reference_number=reference_number
    )
    return Order.objects.get(number=resp.data["number"])


@pytest.mark.django_db
def test_refresh_pigeon_express_tracking_stores_status_and_delivery(
    api_client, sample_product, settings
):
    from api.serializers import OrderSerializer
    from orders.services import refresh_pigeon_express_tracking

    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    in_transit = _create_pigeon_express_order(api_client, "111")
    delivered = _create_pigeon_express_order(api_client, "222")

    with mock_pigeon_express_client(
        bulk_track_shipments={
            "111": {
                "found": True,
                "status": "В доставка",
                "status_code": "shipment_in_delivery",
                "expected_delivery_date": "2026-09-30T00:00:00+03:00",
                "delivery_date": None,
                "tracking": [
                    {
                        "status": "Регистрирана пратка",
                        "status_code": "shipment_registered",
                        "created_at": "2026-09-29T10:00:00+03:00",
                    }
                ],
            },
            "222": {
                "found": True,
                "status": "Доставена",
                "status_code": "shipment_delivered",
                "delivery_date": "2026-09-29T15:30:00+03:00",
                "tracking": [],
            },
        }
    ) as client:
        assert refresh_pigeon_express_tracking() == 2
    assert sorted(client.bulk_track_shipments.call_args.args[0]) == ["111", "222"]

    in_transit.refresh_from_db()
    assert in_transit.pigeon_express_status == "В доставка"
    assert in_transit.pigeon_express_delivered_at is None
    assert in_transit.pigeon_express_expected_delivery_at is not None
    assert in_transit.pigeon_express_tracking[0]["status_code"] == "shipment_registered"
    delivered.refresh_from_db()
    assert delivered.pigeon_express_delivered_at is not None

    # Delivered shipments are no longer polled.
    with mock_pigeon_express_client(bulk_track_shipments={}) as client:
        refresh_pigeon_express_tracking()
    assert client.bulk_track_shipments.call_args.args[0] == ["111"]

    data = OrderSerializer(in_transit).data
    assert data["pigeon_express_status"] == "В доставка"
    assert data["pigeon_express_tracking"][0]["status"] == "Регистрирана пратка"


@pytest.mark.django_db
def test_refresh_pigeon_express_tracking_skips_api_when_nothing_to_track(settings):
    from orders.services import refresh_pigeon_express_tracking

    settings.PIGEON_EXPRESS_BASE_URL = ""
    # Would raise PigeonExpressNotConfigured if it built a client.
    assert refresh_pigeon_express_tracking() == 0


@pytest.mark.django_db
def test_refresh_pigeon_express_tracking_ignores_unknown_references(
    api_client, sample_product, settings
):
    from orders.services import refresh_pigeon_express_tracking

    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    order = _create_pigeon_express_order(api_client, "333")
    with mock_pigeon_express_client(
        bulk_track_shipments={"333": {"found": False, "error": "Not found"}}
    ):
        assert refresh_pigeon_express_tracking() == 0
    order.refresh_from_db()
    assert order.pigeon_express_status == ""


@pytest.mark.django_db
def test_invoice_pdf_shows_pigeon_express_delivery_method_and_address(
    api_client, sample_product, settings
):
    import orders.pdf
    from orders.models import Invoice

    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    order = _create_pigeon_express_order(api_client, "777")
    invoice = Invoice.objects.create(order=order, number="INV-TEST")

    texts = []
    real_paragraph = orders.pdf.Paragraph

    def recording_paragraph(text, *args, **kwargs):
        texts.append(text)
        return real_paragraph(text, *args, **kwargs)

    with patch("orders.pdf.Paragraph", recording_paragraph):
        orders.pdf.generate_invoice_pdf(invoice)
    assert "Доставка: До офис на Pigeon Express — Офис Пловдив" in texts


def test_order_delivery_destination_display_for_pigeon_express_address():
    order = Order(
        shipping_method=Order.SHIPPING_PIGEON_EXPRESS_ADDRESS,
        pigeon_express_street_name="ЛУКА КАСЪРОВ",
        pigeon_express_street_number="16",
        pigeon_express_city_name="Пловдив",
    )
    assert order.delivery_destination_display == "ЛУКА КАСЪРОВ 16, Пловдив"
    # Additional info (block, entrance, floor…) is shown with the street too.
    order.pigeon_express_additional_info = "вх. Б, ет. 3"
    assert (
        order.delivery_destination_display == "ЛУКА КАСЪРОВ 16, вх. Б, ет. 3, Пловдив"
    )
    # No street picked — the free-text address details are used instead.
    order.pigeon_express_street_name = ""
    order.pigeon_express_street_number = ""
    order.pigeon_express_additional_info = "бл. 229, вх. А"
    assert order.delivery_destination_display == "бл. 229, вх. А, Пловдив"


def _tracking_info(status_code, *codes, delivery_date=None):
    return {
        "found": True,
        "status": status_code,
        "status_code": status_code,
        "delivery_date": delivery_date,
        "tracking": [
            {"status": code, "status_code": code, "created_at": ""} for code in codes
        ],
    }


@pytest.mark.django_db
def test_pigeon_express_shipping_update_emails_sent_once_per_stage(
    api_client, sample_product, settings, mailoutbox
):
    from orders.services import refresh_pigeon_express_tracking

    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    order = _create_pigeon_express_order(api_client, "444")
    mailoutbox.clear()

    def poll(info):
        with mock_pigeon_express_client(bulk_track_shipments={"444": info}):
            refresh_pigeon_express_tracking()

    # Only registered: nothing to tell the customer yet.
    poll(_tracking_info("shipment_registered", "shipment_registered"))
    assert mailoutbox == []

    accepted = ("shipment_registered", "shipment_accepted_in_office")
    poll(_tracking_info("shipment_accepted_in_office", *accepted))
    poll(_tracking_info("shipment_accepted_in_office", *accepted))
    assert [m.subject for m in mailoutbox] == [f"Поръчка {order.number} е изпратена"]
    assert mailoutbox[0].to == ["buyer@example.com"]
    assert "tracking_number=444" in mailoutbox[0].body

    in_delivery = (*accepted, "shipment_in_delivery")
    poll(_tracking_info("shipment_in_delivery", *in_delivery))
    poll(
        _tracking_info(
            "shipment_delivered",
            *in_delivery,
            delivery_date="2026-09-30T12:00:00+03:00",
        )
    )
    assert [m.subject for m in mailoutbox[1:]] == [
        f"Поръчка {order.number} пътува към вас",
        f"Поръчка {order.number} е доставена",
    ]


@pytest.mark.django_db
def test_pigeon_express_shipping_update_skips_to_latest_stage_and_ignores_problems(
    api_client, sample_product, settings, mailoutbox
):
    from orders.services import refresh_pigeon_express_tracking

    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    delivered = _create_pigeon_express_order(api_client, "555")
    returned = _create_pigeon_express_order(api_client, "666")
    mailoutbox.clear()

    with mock_pigeon_express_client(
        bulk_track_shipments={
            "555": _tracking_info(
                "shipment_delivered",
                "shipment_accepted_in_office",
                "shipment_in_delivery",
                delivery_date="2026-09-30T12:00:00+03:00",
            ),
            "666": _tracking_info(
                "shipment_returning_to_sender",
                "shipment_accepted_in_office",
                "shipment_in_delivery",
                "shipment_returning_to_sender",
            ),
        }
    ):
        refresh_pigeon_express_tracking()

    # One "delivered" email, not three; nothing for the returned parcel.
    assert [m.subject for m in mailoutbox] == [
        f"Поръчка {delivered.number} е доставена"
    ]
    returned.refresh_from_db()
    assert returned.pigeon_express_notified_stage == ""


def _pdf_texts(generate, *args):
    """Runs a PDF generator, recording the text of every Paragraph in it."""
    import orders.pdf  # noqa: F401 — pricing.pdf reuses its fonts
    import pricing.pdf

    texts = []
    real_paragraph = pricing.pdf.Paragraph

    def recording_paragraph(text, *a, **kw):
        texts.append(text)
        return real_paragraph(text, *a, **kw)

    with patch("pricing.pdf.Paragraph", recording_paragraph):
        pdf = generate(*args)
    assert pdf.startswith(b"%PDF")
    return texts


@pytest.mark.django_db
def test_admin_customer_prices_pdf(api_client, admin_user, sample_product):
    from accounts.models import Profile
    from pricing.models import AdminPriceOverride
    from pricing.pdf import generate_customer_prices_pdf

    customer = User.objects.create_user(username="client", email="c@example.com")
    Profile.objects.create(user=customer, company="Фирма & Ко")
    # Below the reseller cost (admin_price 1.00) — the PDF shows the floored
    # price the client is actually charged.
    AdminPriceOverride.objects.create(
        product=sample_product, user=customer, client_price="0.80"
    )

    texts = _pdf_texts(generate_customer_prices_pdf, customer)
    assert "Индивидуални цени" in texts
    assert any("Фирма &amp; Ко" in t for t in texts)
    assert "Test Product" in texts
    assert format_eur(Decimal("1.35")) in texts
    assert format_eur(Decimal("1.00")) in texts

    resp = api_client.get(f"/api/v1/admin/customers/{customer.id}/prices-pdf/")
    assert resp.status_code in (401, 403)
    api_client.force_authenticate(user=admin_user)
    resp = api_client.get(f"/api/v1/admin/customers/{customer.id}/prices-pdf/")
    api_client.force_authenticate(user=None)
    assert resp.status_code == 200
    assert resp["Content-Type"] == "application/pdf"


@pytest.mark.django_db
def test_admin_customer_promotions_pdf_lists_only_current_client_promotions(
    api_client, admin_user, sample_product
):
    from datetime import timedelta

    from django.utils import timezone

    from pricing.pdf import generate_customer_promotions_pdf
    from promotions.models import Promotion

    customer = User.objects.create_user(username="client", email="c@example.com")
    other = User.objects.create_user(username="other", email="o@example.com")
    Promotion.objects.create(
        name="Хартия -10%",
        discount_type=Promotion.TYPE_PERCENT,
        value="10",
        scope=Promotion.SCOPE_PRODUCT,
        product=sample_product,
        user=customer,
        max_quantity=20,
    )
    Promotion.objects.create(
        name="Изтекла",
        value="5",
        scope=Promotion.SCOPE_GLOBAL,
        user=customer,
        ends_at=timezone.now() - timedelta(days=1),
    )
    Promotion.objects.create(
        name="Чужда", value="5", scope=Promotion.SCOPE_GLOBAL, user=other
    )

    texts = _pdf_texts(generate_customer_promotions_pdf, customer)
    assert "Хартия -10%" in texts
    assert "-10% (до 20 бр.)" in texts
    # 1.35 - 10% = 1.215, floored at the reseller cost 1.00 → 1.22.
    assert format_eur(Decimal("1.22")) in texts
    assert "Изтекла" not in texts
    assert "Чужда" not in texts

    api_client.force_authenticate(user=admin_user)
    resp = api_client.get(f"/api/v1/admin/customers/{customer.id}/promotions-pdf/")
    api_client.force_authenticate(user=None)
    assert resp.status_code == 200
    assert resp["Content-Type"] == "application/pdf"


@pytest.mark.django_db
def test_admin_notifications_filter_by_order_status(
    api_client, admin_user, sample_product
):
    numbers = []
    for _ in range(2):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
            },
            format="json",
        )
        numbers.append(resp.data["number"])
    api_client.force_authenticate(user=admin_user)
    api_client.post(f"/api/v1/admin/orders/{numbers[0]}/confirm/")

    pending = api_client.get("/api/v1/admin/notifications/", {"status": "pending"})
    assert [n["order"]["number"] for n in pending.data["results"]] == [numbers[1]]
    confirmed = api_client.get("/api/v1/admin/notifications/", {"status": "confirmed"})
    assert {n["order"]["number"] for n in confirmed.data["results"]} == {numbers[0]}
    everything = api_client.get("/api/v1/admin/notifications/")
    assert {n["order"]["number"] for n in everything.data["results"]} == set(numbers)


@pytest.mark.django_db
def test_confirm_and_reject_mark_order_notifications_read(
    api_client, admin_user, sample_product, settings
):
    from orders.models import OrderNotification

    numbers = []
    for _ in range(2):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
            },
            format="json",
        )
        numbers.append(resp.data["number"])
    api_client.force_authenticate(user=admin_user)
    api_client.post(f"/api/v1/admin/orders/{numbers[0]}/reject/", {"reason": "x"})
    api_client.post(f"/api/v1/admin/orders/{numbers[1]}/confirm/")

    # No separate "mark read" request needed — the server does it.
    assert not OrderNotification.objects.filter(is_read=False).exists()


@pytest.mark.django_db
def test_confirm_keeps_pigeon_failure_warning_unread(
    api_client, admin_user, sample_product, settings
):
    from orders.models import OrderNotification

    settings.PIGEON_EXPRESS_PICKUP_OFFICE_ID = "1001"
    order = _create_pigeon_express_order(api_client, "")
    api_client.force_authenticate(user=admin_user)
    with mock_pigeon_express_client() as client:
        client.create_shipment.side_effect = PigeonExpressAPIError(
            "Down", status_code=500
        )
        api_client.post(f"/api/v1/admin/orders/{order.number}/confirm/")
    unread = OrderNotification.objects.filter(order=order, is_read=False)
    assert [n.message[:1] for n in unread] == ["⚠"]


@pytest.mark.django_db
def test_migration_clears_stuck_notifications_on_handled_orders(
    api_client, sample_product
):
    from importlib import import_module

    from django.apps import apps

    from orders.models import OrderNotification

    numbers = []
    for _ in range(2):
        resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "items": [{"product_external_id": "272", "quantity": 1}],
            },
            format="json",
        )
        numbers.append(resp.data["number"])
    # Order 0 rejected without its notification being marked read (the bug).
    Order.objects.filter(number=numbers[0]).update(status=Order.STATUS_REJECTED)
    rejected = Order.objects.get(number=numbers[0])
    OrderNotification.objects.create(order=rejected, message="⚠ Pigeon Express: x")

    migration = import_module(
        "orders.migrations.0017_mark_handled_order_notifications_read"
    )
    migration.mark_handled_notifications_read(apps, None)

    unread = set(
        OrderNotification.objects.filter(is_read=False).values_list(
            "order__number", "message"
        )
    )
    # The pending order and the Pigeon warning stay; the stuck one is cleared.
    assert unread == {
        (numbers[1], f"Нова поръчка {numbers[1]}"),
        (numbers[0], "⚠ Pigeon Express: x"),
    }


@pytest.mark.django_db
def test_admin_can_preview_shop_as_client(api_client, admin_user):
    """Admin "Преглед като клиента": with X-Preview-As-User an admin sees
    the client's own personal promotions and prices, and none of the
    admin-only fields - exactly what the client sees."""
    from promotions.models import Promotion

    category = Category.objects.create(
        external_id="pv-cat", slug="pv-cat", name="Preview Category"
    )
    Product.objects.create(
        external_id="pv-product",
        slug="pv-product",
        name="Preview Product",
        category=category,
        client_price="50.00",
        admin_price="30.00",
    )
    client = User.objects.create_user(username="pv-client", password="pass12345")
    Promotion.objects.create(
        name="Personal",
        discount_type="percent",
        value="20.00",
        scope="category",
        category=category,
        user=client,
    )
    url = "/api/v1/products/?on_promotion=1"

    api_client.force_authenticate(user=admin_user)
    assert api_client.get(url).data["results"] == []

    rows = api_client.get(url, HTTP_X_PREVIEW_AS_USER=str(client.pk)).data["results"]
    assert [row["external_id"] for row in rows] == ["pv-product"]
    assert rows[0]["promo_price_bgn"] == "40.00"
    assert rows[0]["admin_price"] is None

    home = api_client.get(
        "/api/v1/home-sections/", HTTP_X_PREVIEW_AS_USER=str(client.pk)
    )
    assert [row["external_id"] for row in home.data["promotions"]] == ["pv-product"]


@pytest.mark.django_db
def test_non_admin_cannot_preview_as_another_client(api_client):
    from promotions.models import Promotion

    category = Category.objects.create(
        external_id="pv2-cat", slug="pv2-cat", name="Preview Category 2"
    )
    Product.objects.create(
        external_id="pv2-product",
        slug="pv2-product",
        name="Preview Product 2",
        category=category,
        client_price="50.00",
    )
    target = User.objects.create_user(username="pv2-target", password="pass12345")
    snoop = User.objects.create_user(username="pv2-snoop", password="pass12345")
    Promotion.objects.create(
        name="Personal",
        discount_type="percent",
        value="20.00",
        scope="category",
        category=category,
        user=target,
    )

    api_client.force_authenticate(user=snoop)
    rows = api_client.get(
        "/api/v1/products/?on_promotion=1", HTTP_X_PREVIEW_AS_USER=str(target.pk)
    ).data["results"]
    assert rows == []


def test_speedy_phone_normalisation():
    from shipping.speedy import _speedy_phone

    assert _speedy_phone("+359 (88) 944-5566") == "+359889445566"
    assert _speedy_phone("00359889445566") == "+359889445566"
    assert _speedy_phone("0889 445 566") == "0889445566"


def test_speedy_cities_and_offices_by_site(db, client, settings):
    from unittest.mock import patch

    settings.SHIPPING_SPEEDY_CLIENT = "shipping.speedy.SpeedyRestClient"
    settings.SPEEDY_USERNAME = settings.SPEEDY_PASSWORD = "x"
    sites = {
        "sites": [
            {
                "id": 10135,
                "type": "гр.",
                "name": "Варна",
                "municipality": "Варна",
                "region": "Варна",
            }
        ]
    }
    offices = {
        "offices": [
            {
                "id": 4,
                "name": "ВАРНА - СКЛАД",
                "address": {"siteName": "Варна", "fullAddressString": "ул. 1"},
            }
        ]
    }

    def fake_post(self, path, **body):
        return sites if path == "location/site/" else offices

    with patch("shipping.speedy.SpeedyRestClient._post", fake_post):
        cities = client.get("/api/v1/shipping/speedy/cities/?q=Вар").json()
        found = client.get("/api/v1/shipping/speedy/offices/?site_id=10135").json()
    assert cities[0]["id"] == "10135" and "Варна" in cities[0]["label"]
    assert found[0]["external_id"] == "4"


def test_speedy_courier_address_streets_price_table_and_order(
    api_client, admin_user, sample_product, settings
):
    from unittest import mock

    settings.SHIPPING_SPEEDY_CLIENT = "shipping.speedy.SpeedyRestClient"
    settings.SPEEDY_USERNAME = settings.SPEEDY_PASSWORD = "x"
    settings.PIGEON_EXPRESS_PRICE_TABLE_KG = ["1", "3"]
    bodies = []

    def fake_post(url, json, timeout):
        bodies.append((url, json))
        reply = mock.Mock(ok=True)
        reply.headers = {"content-type": "application/json"}
        if url.endswith("/location/street/"):
            reply.json.return_value = {
                "streets": [{"id": 12795, "type": "ул.", "name": "Ген. Гурко"}]
            }
        elif url.endswith("/calculate/"):
            reply.json.return_value = {"calculations": [{"price": {"total": 1.95583}}]}
        elif url.endswith("/print/"):
            reply.headers = {"content-type": "application/pdf"}
            reply.content = b"%PDF-1.5"
        else:
            reply.json.return_value = {"id": "63791513102"}
        return reply

    with mock.patch("shipping.speedy.requests.post", side_effect=fake_post):
        streets = api_client.get(
            "/api/v1/shipping/speedy/streets/?site_id=10135&q=Гурко"
        ).json()
        table = api_client.post(
            "/api/v1/shipping/speedy/price-table/",
            {"shipping_method": "speedy_courier_address", "speedy_site_id": "10135"},
            format="json",
        ).json()
        bad = api_client.post(
            "/api/v1/shipping/speedy/price-table/",
            {"shipping_method": "speedy_courier_address"},
            format="json",
        )
        order_resp = api_client.post(
            "/api/v1/orders/",
            {
                "customer_email": "buyer@example.com",
                "customer_phone": "0888123456",
                "items": [{"product_external_id": "272", "quantity": 1}],
                "shipping_method": "speedy_courier_address",
                "speedy_site_id": "10135",
                "speedy_site_name": "Варна",
                "speedy_street_id": "12795",
                "speedy_street_name": "ул. Ген. Гурко",
                "speedy_street_number": "5",
                "speedy_additional_info": "ет.2",
            },
            format="json",
        )
        number = order_resp.data["number"]
        api_client.force_authenticate(user=admin_user)
        confirm = api_client.post(f"/api/v1/admin/orders/{number}/confirm/")
        api_client.force_authenticate(user=None)

    assert streets == [{"id": "12795", "name": "ул. Ген. Гурко"}]
    assert [(r["from_kg"], r["to_kg"], r["price_bgn"]) for r in table["results"]] == [
        ("0", "1", "3.83"),
        ("1", "3", "3.83"),
    ]
    assert bad.status_code == 400
    assert order_resp.status_code == 201
    assert confirm.status_code == 200
    shipment = next(b for u, b in bodies if u.endswith("/shipment/"))
    assert shipment["recipient"]["address"] == {
        "siteId": 10135,
        "streetId": 12795,
        "streetNo": "5",
        "addressNote": "ет.2",
    }
    assert "pickupOfficeId" not in shipment["recipient"]


@pytest.mark.django_db
def test_storefront_design_defaults_to_classic(api_client):
    resp = api_client.get("/api/v1/design/")
    assert resp.status_code == 200
    assert resp.data == {"design": "classic", "features": {}}


@pytest.mark.django_db
def test_admin_can_make_a_design_live(api_client, admin_user):
    api_client.force_authenticate(user=admin_user)
    resp = api_client.put("/api/v1/admin/design/", {"design": "fresh"}, format="json")
    assert resp.status_code == 200
    assert resp.data["design"] == "fresh"
    assert {"value": "fresh", "label": "BRoffice 2026"} in resp.data["choices"]
    api_client.force_authenticate(user=None)
    assert api_client.get("/api/v1/design/").data["design"] == "fresh"


@pytest.mark.django_db
def test_admin_design_rejects_unknown_design(api_client, admin_user):
    api_client.force_authenticate(user=admin_user)
    resp = api_client.put("/api/v1/admin/design/", {"design": "nope"}, format="json")
    assert resp.status_code == 400
    assert not SiteSettings.objects.exists()


@pytest.mark.django_db
def test_admin_design_requires_admin(api_client):
    customer = User.objects.create_user(username="client", password="clientpass")
    resp = api_client.put("/api/v1/admin/design/", {"design": "fresh"}, format="json")
    assert resp.status_code in (401, 403)
    api_client.force_authenticate(user=customer)
    resp = api_client.put("/api/v1/admin/design/", {"design": "fresh"}, format="json")
    assert resp.status_code == 403


@pytest.mark.django_db
def test_category_brand_filter_facets_and_sort(api_client):
    from brands.models import Brand

    parent = Category.objects.create(external_id="c-p", slug="paper", name="Хартия")
    child = Category.objects.create(
        external_id="c-c", slug="a4", name="A4", parent=parent
    )
    other = Category.objects.create(external_id="c-o", slug="other", name="Друго")
    hp = Brand.objects.create(external_id="b-hp", slug="hp", name="HP")
    nav = Brand.objects.create(external_id="b-nav", slug="navigator", name="Navigator")
    acme = Brand.objects.create(external_id="b-acme", slug="acme", name="Acme")
    for i, (cat, brand) in enumerate(
        [(child, nav), (child, nav), (parent, hp), (other, acme)]
    ):
        Product.objects.create(
            external_id=f"p{i}",
            slug=f"p{i}",
            name=f"Продукт {i}",
            category=cat,
            brand=brand,
            price_bgn="1.00",
            status=Product.STATUS_PUBLISHED,
        )

    resp = api_client.get("/api/v1/products/brands/", {"category__slug": "paper"})
    assert resp.status_code == 200
    assert resp.data == [
        {"slug": "hp", "name": "HP", "count": 1},
        {"slug": "navigator", "name": "Navigator", "count": 2},
    ]

    resp = api_client.get(
        "/api/v1/products/", {"category__slug": "paper", "brands": "navigator"}
    )
    assert {p["slug"] for p in resp.data["results"]} == {"p0", "p1"}

    resp = api_client.get(
        "/api/v1/products/",
        {"category__slug": "paper", "ordering": "-brand__name,name"},
    )
    assert [p["brand_name"] for p in resp.data["results"]] == [
        "Navigator",
        "Navigator",
        "HP",
    ]


@pytest.mark.django_db
def test_pigeon_express_offices_include_map_coordinates(api_client):
    office = {"id": "1", "name": "A", "type": "office", "city": {"name": "Пловдив"}}
    with mock_pigeon_express_client(
        search_offices={
            "results": [
                {**office, "latitude": "42.15", "longitude": "24.75"},
                {**office, "id": "2", "location": {"lat": 42.1, "lng": 24.7}},
                {**office, "id": "3"},
            ],
            "meta": {},
        }
    ) as client:
        resp = api_client.get(
            "/api/v1/shipping/pigeon-express/offices/", {"city_id": "7"}
        )
    rows = resp.data["results"]
    assert (rows[0]["latitude"], rows[0]["longitude"]) == (42.15, 24.75)
    assert (rows[1]["latitude"], rows[1]["longitude"]) == (42.1, 24.7)
    assert (rows[2]["latitude"], rows[2]["longitude"]) == (None, None)
    # A whole city is fetched for the map.
    assert client.search_offices.call_args.kwargs["per_page"] == 100


@pytest.mark.django_db
def test_speedy_offices_store_map_coordinates(settings):
    from shipping.speedy import SpeedyRestClient

    client = SpeedyRestClient()
    response = {
        "offices": [
            {
                "id": 77,
                "name": "Пловдив Тракия",
                "address": {
                    "siteName": "ПЛОВДИВ",
                    "fullAddressString": "ул. Тест 1",
                    "x": 24.78,
                    "y": 42.13,
                },
            }
        ]
    }
    with patch.object(SpeedyRestClient, "_post", return_value=response):
        offices = client.search_offices("", site_id="1")
    assert (offices[0].latitude, offices[0].longitude) == (42.13, 24.78)


@pytest.mark.django_db
def test_quick_order_lookup_uses_the_number_customers_see(api_client):
    def make(slug, **kw):
        return Product.objects.create(
            external_id=f"x-{slug}",
            slug=slug,
            name=slug,
            price_bgn="1.00",
            status=Product.STATUS_PUBLISHED,
            **kw,
        )

    make("clips", supplier_id="646", item_number=113)  # shown as №646
    make("wanted", supplier_id="113", item_number=900)  # shown as №113
    make("toner", supplier_id="11359", supplier_code="CF283A", item_number=624)
    make("manual", supplier_id="", item_number=777)  # shown as №777

    resp = api_client.get(
        "/api/v1/products/lookup/", {"codes": "113,cf283a,777,646 ,nope"}
    )
    assert resp.status_code == 200
    assert resp.data["113"]["slug"] == "wanted"
    assert resp.data["cf283a"]["slug"] == "toner"
    assert resp.data["777"]["slug"] == "manual"
    assert resp.data["646"]["slug"] == "clips"
    assert resp.data["nope"] is None


@pytest.mark.django_db
def test_admin_design_features_per_design(api_client, admin_user):
    api_client.force_authenticate(user=admin_user)
    resp = api_client.put(
        "/api/v1/admin/design/",
        {"features": {"bold": {"numbers": False, "bogus": True}, "nope": {"x": 1}}},
        format="json",
    )
    assert resp.status_code == 200
    assert resp.data["features"] == {"bold": {"numbers": False}}
    # Another design's switches don't touch bold's.
    resp = api_client.put(
        "/api/v1/admin/design/",
        {"features": {"fresh": {"quick_order": False}}},
        format="json",
    )
    assert resp.data["features"] == {
        "bold": {"numbers": False},
        "fresh": {"quick_order": False},
    }
    # Replacing bold's switches drops the old ones.
    resp = api_client.put(
        "/api/v1/admin/design/", {"features": {"bold": {}}}, format="json"
    )
    assert resp.data["features"] == {"fresh": {"quick_order": False}}
    api_client.force_authenticate(user=None)
    public = api_client.get("/api/v1/design/").data
    assert public["features"] == {"fresh": {"quick_order": False}}
    assert public["design"] == "classic"


@pytest.mark.django_db
def test_my_order_items_carry_the_product_number(api_client, sample_product):
    """ "Поръчай отново" in the quick order table refills it from an order's
    lines by the № the site shows (supplier id, else item number)."""
    owner = User.objects.create_user(username="reorder-owner", password="pass12345")
    Product.objects.filter(pk=sample_product.pk).update(supplier_id="SUP-77")
    api_client.force_authenticate(user=owner)
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "owner@example.com",
            "items": [{"product_external_id": "272", "quantity": 3}],
        },
        format="json",
    )
    number = resp.data["number"]

    item = api_client.get(f"/api/v1/my-orders/{number}/").data["items"][0]
    assert item["product_number"] == "SUP-77"
    assert item["quantity"] == 3


def test_christmas_gift_is_marked_opened_once_per_account(api_client, admin_user):
    api_client.force_authenticate(admin_user)
    assert api_client.get("/api/v1/me/").json()["christmas_gift_opened"] is False

    first = api_client.post("/api/v1/me/christmas-gift/")
    assert first.status_code == 200
    assert first.json()["christmas_gift_opened"] is True
    opened_at = User.objects.get(pk=admin_user.pk).profile.christmas_gift_opened_at
    assert opened_at is not None

    # Opening it again (another device) keeps the first time.
    api_client.post("/api/v1/me/christmas-gift/")
    profile = User.objects.get(pk=admin_user.pk).profile
    assert profile.christmas_gift_opened_at == opened_at
    assert api_client.get("/api/v1/me/").json()["christmas_gift_opened"] is True


def test_christmas_gift_endpoint_needs_login(api_client, db):
    assert api_client.post("/api/v1/me/christmas-gift/").status_code in (401, 403)


def _pending_order_with_one_item(api_client, quantity=2):
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_external_id": "272", "quantity": quantity}],
        },
        format="json",
    )
    return resp.data["number"], resp.data["items"][0]


@pytest.mark.django_db
def test_admin_changes_item_quantity_on_pending_order(
    api_client, admin_user, sample_product
):
    number, item = _pending_order_with_one_item(api_client, quantity=2)
    unit = Decimal(item["unit_price"])

    api_client.force_authenticate(user=admin_user)
    for quantity in (5, 1):
        resp = api_client.patch(
            f"/api/v1/admin/orders/{number}/items/{item['id']}/",
            {"quantity": quantity},
            format="json",
        )
        assert resp.status_code == 200
        line = resp.data["items"][0]
        assert line["quantity"] == quantity
        assert Decimal(line["unit_price"]) == unit
        assert Decimal(line["line_total"]) == unit * quantity
        assert Decimal(resp.data["subtotal_bgn"]) == unit * quantity


@pytest.mark.django_db
def test_admin_item_quantity_rejects_zero_and_non_pending(
    api_client, admin_user, sample_product
):
    number, item = _pending_order_with_one_item(api_client)
    url = f"/api/v1/admin/orders/{number}/items/{item['id']}/"
    api_client.force_authenticate(user=admin_user)

    assert api_client.patch(url, {"quantity": 0}, format="json").status_code == 400
    assert api_client.patch(url, {"quantity": "x"}, format="json").status_code == 400

    api_client.post(f"/api/v1/admin/orders/{number}/confirm/")
    assert api_client.patch(url, {"quantity": 3}, format="json").status_code == 400


@pytest.mark.django_db
def test_admin_item_quantity_needs_admin(api_client, sample_product):
    number, item = _pending_order_with_one_item(api_client)
    resp = api_client.patch(
        f"/api/v1/admin/orders/{number}/items/{item['id']}/",
        {"quantity": 9},
        format="json",
    )
    assert resp.status_code in (401, 403)


def _brand_products():
    from brands.models import Brand

    bic = Brand.objects.create(external_id="bic", slug="bic", name="Bic")
    mas = Brand.objects.create(external_id="mas", slug="mas", name="Mas")
    category = Category.objects.create(external_id="pens", slug="pens", name="Pens")
    Product.objects.create(
        external_id="bic-pen",
        slug="bic-pen",
        name="Bic Pen",
        category=category,
        brand=bic,
        client_price="10.00",
    )
    Product.objects.create(
        external_id="mas-clip",
        slug="mas-clip",
        name="Mas Clip",
        category=category,
        brand=mas,
        client_price="10.00",
    )
    return bic


@pytest.mark.django_db
def test_brand_promotion_for_everyone_covers_only_that_brand(api_client):
    from promotions.models import Promotion

    bic = _brand_products()
    Promotion.objects.create(
        name="Bic -10%",
        discount_type="percent",
        value="10.00",
        scope="brand",
        brand=bic,
    )

    by_id = {
        p["external_id"]: p for p in api_client.get("/api/v1/products/").data["results"]
    }
    assert by_id["bic-pen"]["promo_price_bgn"] == "9.00"
    assert by_id["mas-clip"]["promo_price_bgn"] is None

    on_promo = {
        p["external_id"]
        for p in api_client.get("/api/v1/products/?on_promotion=1").data["results"]
    }
    assert on_promo == {"bic-pen"}


@pytest.mark.django_db
def test_brand_promotion_for_one_client_only(api_client):
    from promotions.models import Promotion

    bic = _brand_products()
    client = User.objects.create_user(username="bicfan", password="pass12345")
    other = User.objects.create_user(username="notbicfan", password="pass12345")
    Promotion.objects.create(
        name="Bic -20% for bicfan",
        discount_type="percent",
        value="20.00",
        scope="brand",
        brand=bic,
        user=client,
    )

    def bic_price():
        results = api_client.get("/api/v1/products/").data["results"]
        return next(p for p in results if p["external_id"] == "bic-pen")[
            "promo_price_bgn"
        ]

    assert bic_price() is None
    api_client.force_authenticate(user=other)
    assert bic_price() is None
    api_client.force_authenticate(user=client)
    assert bic_price() == "8.00"


@pytest.mark.django_db
def test_admin_creates_brand_promotion_and_brand_is_required(api_client, admin_user):
    bic = _brand_products()
    api_client.force_authenticate(user=admin_user)

    missing = api_client.post(
        "/api/v1/admin/promotions/",
        {
            "name": "No brand",
            "discount_type": "percent",
            "value": "5",
            "scope": "brand",
        },
        format="json",
    )
    assert missing.status_code == 400
    assert "brand" in missing.data

    created = api_client.post(
        "/api/v1/admin/promotions/",
        {
            "name": "Bic -5%",
            "discount_type": "percent",
            "value": "5",
            "scope": "brand",
            "brand": str(bic.id),
        },
        format="json",
    )
    assert created.status_code == 201, created.data
    assert created.data["brand_name"] == "Bic"


@pytest.mark.django_db
def test_brand_promotion_limited_to_a_category_and_its_subcategories(
    api_client, admin_user
):
    from brands.models import Brand

    bic = Brand.objects.create(external_id="bic2", slug="bic2", name="Bic")
    mas = Brand.objects.create(external_id="mas2", slug="mas2", name="Mas")
    office = Category.objects.create(external_id="office", slug="office", name="Office")
    pens = Category.objects.create(
        external_id="pens2", slug="pens2", name="Pens", parent=office
    )
    gel = Category.objects.create(
        external_id="gel", slug="gel", name="Gel pens", parent=pens
    )
    lighters = Category.objects.create(
        external_id="lighters", slug="lighters", name="Lighters", parent=office
    )
    for ext, category, brand in (
        ("bic-pen", pens, bic),
        ("bic-gel", gel, bic),
        ("bic-lighter", lighters, bic),
        ("mas-pen", pens, mas),
    ):
        Product.objects.create(
            external_id=ext,
            slug=ext,
            name=ext,
            category=category,
            brand=brand,
            client_price="10.00",
        )

    api_client.force_authenticate(user=admin_user)
    created = api_client.post(
        "/api/v1/admin/promotions/",
        {
            "name": "Bic pens -10%",
            "discount_type": "percent",
            "value": "10",
            "scope": "brand",
            "brand": str(bic.id),
            "category": str(pens.id),
        },
        format="json",
    )
    assert created.status_code == 201, created.data
    assert created.data["brand_name"] == "Bic"
    assert created.data["category_name"] == "Pens"
    api_client.force_authenticate(user=None)

    by_id = {
        p["external_id"]: p["promo_price_bgn"]
        for p in api_client.get("/api/v1/products/").data["results"]
    }
    assert by_id["bic-pen"] == "9.00"
    assert by_id["bic-gel"] == "9.00"  # subcategory of Pens
    assert by_id["bic-lighter"] is None  # Bic, but not in Pens
    assert by_id["mas-pen"] is None  # in Pens, but not Bic

    on_promo = {
        p["external_id"]
        for p in api_client.get("/api/v1/products/?on_promotion=1").data["results"]
    }
    assert on_promo == {"bic-pen", "bic-gel"}


def _png_upload(name="banner.png", size=(800, 450)):
    import io

    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 30, 40)).save(buffer, format="PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


@pytest.mark.django_db
def test_christmas_banner_is_migrated_in_as_the_active_hero_banner(api_client):
    data = api_client.get("/api/v1/hero-banner/").json()["banner"]
    assert data["image_path"] == "hero-banners/christmas-banner.jpg"
    assert (data["width"], data["height"]) == (1672, 941)
    assert [s["url"] for s in data["hotspots"]] == [
        "/promotions",
        "/promotions",
        "/contact",
        "/contact",
    ]


@pytest.mark.django_db
def test_admin_uploads_activates_and_deletes_hero_banner(
    api_client, admin_user, settings
):
    import os

    from banners.models import HeroBanner

    api_client.force_authenticate(user=admin_user)
    created = api_client.post(
        "/api/v1/admin/hero-banners/",
        {"image": _png_upload(), "title": "Пролет"},
        format="multipart",
    )
    assert created.status_code == 201, created.data
    banner = created.data
    assert (banner["width"], banner["height"]) == (800, 450)
    assert banner["is_active"] is False
    stored = os.path.join(settings.MEDIA_ROOT, banner["image_path"])
    assert os.path.exists(stored)

    updated = api_client.patch(
        f"/api/v1/admin/hero-banners/{banner['id']}/",
        {
            "is_active": True,
            "hotspots": [
                {
                    "left": 5,
                    "top": 60,
                    "width": 30,
                    "height": 12,
                    "url": "/promotions",
                    "label": "Към промоциите",
                }
            ],
        },
        format="json",
    )
    assert updated.status_code == 200, updated.data
    # Only one is shown: the migrated Christmas banner is switched off.
    active_ids = HeroBanner.objects.filter(is_active=True).values_list("id", flat=True)
    assert [str(i) for i in active_ids] == [str(updated.data["id"])]
    api_client.force_authenticate(user=None)
    public = api_client.get("/api/v1/hero-banner/").json()["banner"]
    assert public["title"] == "Пролет"
    assert public["hotspots"][0]["url"] == "/promotions"

    api_client.force_authenticate(user=admin_user)
    assert (
        api_client.delete(f"/api/v1/admin/hero-banners/{banner['id']}/").status_code
        == 204
    )
    assert not os.path.exists(stored)
    api_client.force_authenticate(user=None)
    # None active any more -> the storefront falls back to its default hero.
    assert api_client.get("/api/v1/hero-banner/").json() == {"banner": None}


@pytest.mark.django_db
def test_hero_banner_upload_and_hotspots_are_validated(api_client, admin_user):
    from django.core.files.uploadedfile import SimpleUploadedFile

    api_client.force_authenticate(user=admin_user)
    not_image = api_client.post(
        "/api/v1/admin/hero-banners/",
        {"image": SimpleUploadedFile("x.jpg", b"not an image", "image/jpeg")},
        format="multipart",
    )
    assert not_image.status_code == 400

    banner_id = api_client.post(
        "/api/v1/admin/hero-banners/", {"image": _png_upload()}, format="multipart"
    ).data["id"]
    url = f"/api/v1/admin/hero-banners/{banner_id}/"
    spot = {"left": 5, "top": 5, "width": 20, "height": 10, "label": "Купи"}
    for bad in (
        {**spot, "url": "javascript:alert(1)"},
        {**spot, "url": "//evil.example"},
        {**spot, "url": "/promotions", "left": 90, "width": 20},
        {**spot, "url": "/promotions", "label": ""},
    ):
        resp = api_client.patch(url, {"hotspots": [bad]}, format="json")
        assert resp.status_code == 400, bad
    ok = api_client.patch(
        url, {"hotspots": [{**spot, "url": "https://example.com/x"}]}, format="json"
    )
    assert ok.status_code == 200


@pytest.mark.django_db
def test_hero_banner_admin_endpoints_need_admin(api_client):
    customer = User.objects.create_user(username="plain", password="pass12345")
    api_client.force_authenticate(user=customer)
    assert api_client.get("/api/v1/admin/hero-banners/").status_code == 403
    assert (
        api_client.post(
            "/api/v1/admin/hero-banners/", {"image": _png_upload()}, format="multipart"
        ).status_code
        == 403
    )


@pytest.mark.django_db
def test_products_without_a_price_are_hidden_from_customers(
    api_client, admin_user, sample_product
):
    """A product with no price (null or 0) showed as 0,00 in the shop and
    could be ordered for free. Customers no longer see it anywhere; the
    admin product list still does (its "no price" filter is how it gets
    fixed)."""
    from promotions.models import Promotion

    missing = Product.objects.create(
        external_id="nop1",
        slug="no-price",
        name="Безценен продукт",
        category=sample_product.category,
        supplier_id="nop1",
    )
    zero = Product.objects.create(
        external_id="nop2",
        slug="zero-price",
        name="Безценен нулев",
        category=sample_product.category,
        supplier_id="nop2",
        price_bgn="0.00",
        client_price="0.00",
    )
    sample_product.supplier_id = "sp1"
    sample_product.save(update_fields=["supplier_id"])
    hidden = {str(missing.id), str(zero.id)}
    Promotion.objects.create(
        name="Promo on a no-price product",
        discount_type="percent",
        value="10.00",
        scope="product",
        product=missing,
    )

    ids = {p["id"] for p in api_client.get("/api/v1/products/").data["results"]}
    assert str(sample_product.id) in ids
    assert not ids & hidden

    assert api_client.get("/api/v1/products/no-price/").status_code == 404
    assert api_client.get("/api/v1/products/zero-price/").status_code == 404

    found = api_client.get("/api/v1/products/lookup/", {"codes": "sp1,nop1,nop2"}).data
    assert found["sp1"] is not None
    assert found.get("nop1") is None and found.get("nop2") is None

    results = api_client.get("/api/v1/search/", {"q": "Безценен"}).data["results"]
    assert results == []

    sections = api_client.get("/api/v1/home-sections/").data
    for key in ("new_products", "promotions", "best_sellers"):
        assert not {p["id"] for p in sections[key]} & hidden

    # An old cart or a direct API call can't order it at 0,00 either.
    resp = api_client.post(
        "/api/v1/orders/",
        {
            "customer_email": "buyer@example.com",
            "items": [{"product_id": str(missing.id), "quantity": 1}],
        },
        format="json",
    )
    assert resp.status_code == 400
    assert "няма цена" in resp.data["detail"]
    assert not Order.objects.exists()

    api_client.force_authenticate(user=admin_user)
    resp = api_client.post(
        "/api/v1/cart/items/", {"product_id": str(zero.id)}, format="json"
    )
    assert resp.status_code == 404

    resp = api_client.get("/api/v1/admin/products/", {"zero_price": "1"})
    assert {p["id"] for p in resp.data["results"]} == hidden
