from decimal import Decimal

import pytest
from django.test import Client

from categories.models import Category
from products.models import Product
from seo.services import build_category_seo, build_product_seo


@pytest.fixture
def tree(db):
    parent = Category.objects.create(external_id="p", slug="parent", name="Parent")
    child = Category.objects.create(
        external_id="c", slug="child", name="Child", parent=parent
    )
    product = Product.objects.create(
        external_id="x",
        slug="prod",
        name="Prod",
        price_bgn=Decimal("19.56"),
        category=child,
        status=Product.STATUS_PUBLISHED,
    )
    return parent, child, product


def test_product_offer_is_eur(tree, settings):
    settings.FRONTEND_BASE_URL = "https://shop.test"
    ld = build_product_seo(tree[2])["json_ld"]
    offer = ld[0]["offers"]
    assert offer["priceCurrency"] == "EUR"
    assert offer["price"] == "10.00"  # 19.56 / 1.95583
    assert offer["itemCondition"] == "https://schema.org/NewCondition"
    crumbs = ld[1]["itemListElement"]
    assert [c["name"] for c in crumbs] == ["Начало", "Parent", "Child", "Prod"]
    assert crumbs[1]["item"] == "https://shop.test/category/parent"
    assert [c["position"] for c in crumbs] == [1, 2, 3, 4]


def test_category_breadcrumb(tree):
    ld = build_category_seo(tree[1])["json_ld"]
    assert ld[1]["@type"] == "BreadcrumbList"
    assert [c["name"] for c in ld[1]["itemListElement"]] == [
        "Начало",
        "Parent",
        "Child",
    ]


def test_sitemap_static_routes_have_no_lastmod(tree):
    xml = Client().get("/sitemap.xml").content.decode()
    static, _, dynamic = xml.partition("/category/")
    assert "<lastmod>" not in static
    assert "<lastmod>" in dynamic


def test_robots_allows_search_crawl(db):
    body = Client().get("/robots.txt").content.decode()
    assert "Disallow: /search" not in body
    assert "Disallow: /cart" in body
