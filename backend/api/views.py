import uuid
from decimal import Decimal, InvalidOperation
from html import escape

import requests
from django.conf import settings
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.models import User
from django.core.files.storage import default_storage
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import Case, Count, F, IntegerField, Max, Q, Sum, Value, When
from django.http import HttpResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.http import content_disposition_header
from PIL import Image as PILImage
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Address, Profile
from accounts.services import confirm_password_reset, request_password_reset
from activity.models import ProductView
from activity.services import (
    get_recommended_products,
    get_similar_products,
    track_product_view,
)
from banners.models import HeroBanner
from brands.models import Brand
from carts.models import CartItem
from carts.services import (
    add_item as cart_add_item,
)
from carts.services import (
    get_or_create_cart,
    price_cart,
)
from carts.services import (
    remove_item as cart_remove_item,
)
from carts.services import (
    set_item_quantity as cart_set_item_quantity,
)
from categories.models import Category
from categories.services import get_descendant_category_ids
from common.emails import BORDER, BRAND_BLUE, MUTED, logo_header_html
from common.pagination import LargePageNumberPagination
from core.models import (
    DEFAULT_STOREFRONT_DESIGN,
    STOREFRONT_DESIGN_CHOICES,
    STOREFRONT_FEATURE_KEYS,
    SiteSettings,
)
from coupons.emails import send_coupon_email
from coupons.models import Coupon
from coupons.services import CouponError, check_min_order_amount, get_valid_coupon
from favorites.models import Favorite
from favorites.services import get_favorited_product_ids
from navigation.models import Menu
from orders.models import Order, OrderItem, OrderNotification
from orders.services import (
    UnpricedProductError,
    add_item_to_pending_order,
    apply_current_discounts_to_pending_order,
    calculate_pigeon_express_price_table,
    calculate_pigeon_express_quote,
    calculate_speedy_price_table,
    create_order,
    create_pigeon_express_shipment_for_order,
    create_speedy_shipment_for_order,
    deactivate_used_item_promotions,
    get_admin_invoice_pdf_bytes,
    get_invoice_pdf_bytes,
    get_pigeon_express_pickup_office_id,
    issue_invoice_for_order,
    remove_item_from_pending_order,
    reprice_pending_order,
    send_admin_confirmation_email,
    send_customer_invoice_email,
    send_customer_rejection_email,
    set_pending_order_item_quantity,
)
from pages.models import Page as PageModel
from pricing.models import AdminPriceOverride
from pricing.pdf import generate_customer_prices_pdf, generate_customer_promotions_pdf
from pricing.services import get_user_overrides, sellable_q
from products.management.commands.sync_supplier_catalog import (
    Command as SyncSupplierCatalogCommand,
)
from products.models import Product, ProductImage
from promotions.models import Promotion
from promotions.services import (
    build_promo_category_descendant_map,
    get_active_promotions,
    promoted_products_q,
)
from shipping.pigeon_express import PigeonExpressAPIError, get_pigeon_express_client
from shipping.services import get_speedy_client
from shipping.speedy import SpeedyAPIError

from .serializers import (
    AddressSerializer,
    AdminCustomerSerializer,
    AdminPriceOverrideSerializer,
    AdminProductWriteSerializer,
    BrandSerializer,
    CategoryDetailSerializer,
    CategorySerializer,
    ChangePasswordSerializer,
    ContactMessageSerializer,
    CouponSerializer,
    FavoriteSerializer,
    HeroBannerSerializer,
    MenuSerializer,
    OrderCreateSerializer,
    OrderNotificationSerializer,
    OrderSerializer,
    PageSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    PigeonExpressCitySerializer,
    PigeonExpressOfficeSerializer,
    PigeonExpressStreetSerializer,
    ProductDetailSerializer,
    ProductImageSerializer,
    ProductListSerializer,
    ProductPricingSerializer,
    ProductViewSerializer,
    ProfileUpdateSerializer,
    PromotionSerializer,
    RegisterSerializer,
    SpeedyOfficeSerializer,
    is_admin_user,
)


class IsAdminPortalUser(BasePermission):
    """Gates every /admin/* API endpoint — deliberately *not* DRF's built-in
    IsAdminUser, which only checks `is_staff`. This app's real admin concept
    is `is_admin_user()` (is_staff OR profile.is_admin_portal — see
    accounts.Profile), which lets a superuser grant access to this app's own
    admin portal without full Django-admin (/django-admin/) staff rights.
    The frontend's route guard (AdminRoute.tsx) already checks
    `is_admin_portal`, not `is_staff` — using DRF's IsAdminUser here would
    silently 403 every request from a portal-only (non-staff) admin who the
    frontend had otherwise already let in."""

    def has_permission(self, request, view):
        return is_admin_user(request.user)


PREVIEW_AS_USER_HEADER = "X-Preview-As-User"


def get_pricing_user(request):
    """Whose prices/promotions a storefront read is computed for. Normally
    the visitor themselves; an admin can send X-Preview-As-User: <client id>
    ("Преглед като клиента" in the admin customer page) to see the shop
    exactly as that client does - their individual prices, their personal
    promotions, no admin-only fields. Ignored for anyone who isn't an admin,
    so a client can never read another client's prices with it."""
    cached = getattr(request, "_pricing_user", None)
    if cached is not None:
        return cached
    user = request.user
    raw = request.headers.get(PREVIEW_AS_USER_HEADER, "")
    if raw.isdigit() and is_admin_user(user):
        user = User.objects.filter(pk=int(raw), is_active=True).first() or user
    request._pricing_user = user
    return user


class IsDeveloperUser(BasePermission):
    """Gates the backups endpoints — deliberately narrower than
    IsAdminPortalUser. Any admin can manage products/orders, but restoring
    the database replaces everything currently live, so it's restricted to
    settings.DEVELOPER_USERNAMES (whoever's actually operating this
    deployment), not every admin account — e.g. not the client's own.
    Also requires is_superuser, so a username match alone (e.g. someone
    registering a free storefront account under that name) is never enough."""

    def has_permission(self, request, view):
        return is_developer_user(request.user)


def is_developer_user(user) -> bool:
    return bool(
        user
        and user.is_authenticated
        and user.is_superuser
        and user.username in settings.DEVELOPER_USERNAMES
    )


class PublicConfigView(APIView):
    """Central VAT + company config exposed read-only so the frontend never
    hardcodes a rate or a company fact — one source of truth in
    config/settings.py. `company_vat_number` is deliberately omitted/empty
    whenever COMPANY_VAT_NUMBER isn't set — never a placeholder or invented
    value, so the frontend can render "no VAT number configured" correctly
    by just checking for an empty string."""

    permission_classes = [AllowAny]

    def get(self, request):
        return Response(
            {
                "vat_rate_percent": str(settings.VAT_RATE_PERCENT),
                "prices_include_vat": settings.PRICES_INCLUDE_VAT,
                "company_name": settings.COMPANY_NAME,
                "company_eik": settings.COMPANY_EIK,
                "company_vat_number": settings.COMPANY_VAT_NUMBER,
                "company_address": settings.COMPANY_ADDRESS,
                "company_email": settings.COMPANY_EMAIL,
                "company_phone": settings.COMPANY_PHONE,
                "company_working_hours": settings.COMPANY_WORKING_HOURS,
            }
        )


def _current_design():
    site_settings = SiteSettings.objects.first()
    return (
        site_settings.storefront_design if site_settings else DEFAULT_STOREFRONT_DESIGN
    )


def _clean_features(raw) -> dict:
    """{"design": {"feature": bool}} with only known designs/features."""
    designs = dict(STOREFRONT_DESIGN_CHOICES)
    cleaned = {}
    if not isinstance(raw, dict):
        return cleaned
    for design, flags in raw.items():
        if design not in designs or not isinstance(flags, dict):
            continue
        kept = {
            key: bool(value)
            for key, value in flags.items()
            if key in STOREFRONT_FEATURE_KEYS
        }
        if kept:
            cleaned[design] = kept
    return cleaned


def _current_features() -> dict:
    site_settings = SiteSettings.objects.first()
    return _clean_features(site_settings.storefront_features) if site_settings else {}


class StorefrontDesignView(APIView):
    """Which design every visitor gets, plus the per-design feature
    switches. Public and tiny, so the SPA can apply it before anything
    else renders."""

    permission_classes = [AllowAny]

    def get(self, request):
        return Response({"design": _current_design(), "features": _current_features()})


class AdminStorefrontDesignView(APIView):
    """Admin panel "Дизайн": lists the designs and switches the live one.
    Previewing a design never calls this; it only lives in the admin's
    own browser tab until they press "Направи активен"."""

    permission_classes = [IsAdminPortalUser]

    def _response(self):
        return Response(
            {
                "design": _current_design(),
                "features": _current_features(),
                "choices": [
                    {"value": value, "label": label}
                    for value, label in STOREFRONT_DESIGN_CHOICES
                ],
            }
        )

    def get(self, request):
        return self._response()

    def put(self, request):
        """Either or both of `design` (make it live) and `features`
        ({"bold": {"numbers": false}}, replaces that design's overrides)."""
        site_settings = SiteSettings.objects.first() or SiteSettings()
        if "design" in request.data:
            design = str(request.data.get("design") or "").strip()
            if design not in dict(STOREFRONT_DESIGN_CHOICES):
                return Response(
                    {"detail": "Unknown design."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            site_settings.storefront_design = design
        if "features" in request.data:
            incoming = _clean_features(request.data.get("features"))
            current = _clean_features(site_settings.storefront_features)
            # Designs mentioned in the request get replaced wholesale.
            if isinstance(request.data.get("features"), dict):
                for design in request.data["features"]:
                    if design in dict(STOREFRONT_DESIGN_CHOICES):
                        current.pop(design, None)
            current.update(incoming)
            site_settings.storefront_features = current
        site_settings.save()
        return self._response()


class CsrfView(APIView):
    """Forces the csrftoken cookie to be set so the SPA can read it before any POST."""

    permission_classes = [AllowAny]

    def get(self, request):
        get_token(request)
        return Response({"detail": "ok"})


class ProductViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = (
        Product.objects.select_related("category", "brand")
        .prefetch_related("images")
        .filter(sellable_q(), status=Product.STATUS_PUBLISHED)
    )
    lookup_field = "slug"
    search_fields = ("name", "slug", "external_id", "supplier_id", "item_number")
    filterset_fields = {
        "brand__slug": ["exact"],
        "category__external_id": ["exact"],
        "price_bgn": ["gte", "lte"],
    }
    ordering_fields = ("name", "price_bgn", "created_at", "brand__name")

    def _category_scoped(self, qs):
        # Handled manually rather than via filterset_fields: a category page
        # must show every product in that category's subtree (children,
        # grandchildren, ...), not just products assigned directly to it -
        # a plain filterset_fields exact match left mid-level categories
        # (anything with only grandchildren-level products) showing nothing
        # until a visitor drilled into one exact leaf.
        category_slug = self.request.query_params.get("category__slug")
        if category_slug:
            category = Category.objects.filter(slug=category_slug).first()
            if category is None:
                return qs.none()
            qs = qs.filter(category_id__in=get_descendant_category_ids(category))
        return qs

    def get_queryset(self):
        qs = self._category_scoped(super().get_queryset())
        # `brands=slug1,slug2`: any of the ticked brands in the category
        # sidebar (the single-brand `brand__slug` filter still works too).
        brand_slugs = [
            slug.strip()
            for slug in self.request.query_params.get("brands", "").split(",")
            if slug.strip()
        ]
        if brand_slugs:
            qs = qs.filter(brand__slug__in=brand_slugs)
        if self.request.query_params.get("on_promotion"):
            promo_q = promoted_products_q(
                get_active_promotions(), get_pricing_user(self.request)
            )
            qs = qs.filter(promo_q).distinct() if promo_q is not None else qs.none()
        return qs

    def get_serializer_class(self):
        if self.action == "retrieve":
            return ProductDetailSerializer
        return ProductListSerializer

    @action(detail=False, methods=["get"])
    def lookup(self, request):
        """Quick order ("Бърза поръчка"): exact product per typed code, never
        a fuzzy search. `codes=113,CF283A` -> {"113": {...} | null, ...}.

        The number customers see on the site is "№<supplier_id>" (falling
        back to item_number only for products without one), so that wins;
        then the supplier/manufacturer code (e.g. CF283A); the internal
        item_number only counts for products that show it as their №."""
        codes = []
        for raw in request.query_params.get("codes", "").split(","):
            code = raw.strip()
            if code and code not in codes:
                codes.append(code)
        codes = codes[:100]
        published = super().get_queryset()
        result = {}
        for code in codes:
            product = (
                published.filter(supplier_id__iexact=code).first()
                or published.filter(supplier_code__iexact=code).first()
                or (
                    published.filter(supplier_id="", item_number=int(code)).first()
                    if code.isdigit()
                    else None
                )
            )
            result[code] = (
                ProductListSerializer(
                    product, context=self.get_serializer_context()
                ).data
                if product
                else None
            )
        return Response(result)

    @action(detail=False, methods=["get"])
    def brands(self, request):
        """Brands present in a category (incl. its subcategories) with how
        many products each has - the brand filter in the category sidebar.
        Deliberately ignores the brand filter itself so ticking one brand
        doesn't hide the others."""
        qs = self._category_scoped(
            Product.objects.filter(
                sellable_q(), status=Product.STATUS_PUBLISHED, brand__isnull=False
            )
        )
        rows = (
            qs.values("brand__slug", "brand__name")
            .annotate(count=Count("id"))
            .order_by("brand__name")
        )
        return Response(
            [
                {
                    "slug": row["brand__slug"],
                    "name": row["brand__name"],
                    "count": row["count"],
                }
                for row in rows
            ]
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["active_promotions"] = get_active_promotions()
        context["category_descendant_map"] = build_promo_category_descendant_map(
            context["active_promotions"]
        )
        pricing_user = get_pricing_user(self.request)
        context["pricing_user"] = pricing_user
        context["user_overrides"] = get_user_overrides(pricing_user)
        context["favorite_product_ids"] = get_favorited_product_ids(pricing_user)
        return context

    @action(detail=True, methods=["get"])
    def similar(self, request, slug=None):
        product = self.get_object()
        products = get_similar_products(product, limit=8)
        return Response(
            ProductListSerializer(
                products, many=True, context=self.get_serializer_context()
            ).data
        )

    @action(detail=True, methods=["get"])
    def recommended(self, request, slug=None):
        product = self.get_object()
        products = get_recommended_products(
            get_pricing_user(request), exclude_product_id=product.id, limit=8
        )
        return Response(
            ProductListSerializer(
                products, many=True, context=self.get_serializer_context()
            ).data
        )


class CategoryViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Category.objects.filter(status=Category.STATUS_PUBLISHED)
    serializer_class = CategorySerializer
    lookup_field = "slug"
    search_fields = ("name", "slug", "external_id")
    pagination_class = LargePageNumberPagination

    def get_serializer_class(self):
        if self.action == "retrieve":
            return CategoryDetailSerializer
        return CategorySerializer

    @action(detail=False, methods=["get"])
    def tree(self, request):
        categories = list(
            Category.objects.filter(status=Category.STATUS_PUBLISHED).order_by(
                "sort_order", "name"
            )
        )
        by_parent = {}
        for category in categories:
            by_parent.setdefault(category.parent_id, []).append(category)

        def serialize(category):
            return {
                "id": str(category.id),
                "external_id": category.external_id,
                "slug": category.slug,
                "name": category.name,
                "children": [
                    serialize(child) for child in by_parent.get(category.id, [])
                ],
            }

        roots = by_parent.get(None, [])
        return Response([serialize(root) for root in roots])


class BrandViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Brand.objects.filter(status=Brand.STATUS_PUBLISHED)
    serializer_class = BrandSerializer
    lookup_field = "slug"
    pagination_class = LargePageNumberPagination


class NavigationView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        menus = Menu.objects.prefetch_related("items__children").all()
        return Response(MenuSerializer(menus, many=True).data)


class PageViewSet(viewsets.ReadOnlyModelViewSet):
    """About Us / Privacy / Cookie Policy / Terms content (spec #16/#17/#27-29)
    — reuses the pre-existing `Page` model instead of hardcoding this content
    into React components, so the client can edit it later via Django admin
    without a code change."""

    permission_classes = [AllowAny]
    queryset = PageModel.objects.filter(status=PageModel.STATUS_PUBLISHED)
    serializer_class = PageSerializer
    lookup_field = "slug"


class ContactView(APIView):
    """Contact form submission (spec #16) — validated, emailed to the
    company's own inbox. No storage of the message beyond the email itself;
    there's no admin "contact messages" list to keep in sync/secure."""

    permission_classes = [AllowAny]
    throttle_scope = "contact"

    def post(self, request):
        ser = ContactMessageSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        subject = f"Запитване от сайта: {data.get('subject') or 'без тема'}"
        text_body = (
            f"Име: {data['name']}\n"
            f"Имейл: {data['email']}\n"
            f"Телефон: {data.get('phone') or '-'}\n\n"
            f"{data['message']}"
        )
        logo_html, logo_image = logo_header_html(settings.COMPANY_NAME)
        # Visitor-typed values are escaped: this HTML lands in the company's
        # own inbox, so raw input could inject links/markup there.
        name, email = escape(data["name"]), escape(data["email"])
        phone = escape(data.get("phone") or "-")
        message_html = escape(data["message"]).replace("\n", "<br>")
        html_body = f"""
        <div style="font-family:Arial,Helvetica,sans-serif;max-width:560px;margin:0 auto;background:#ffffff;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;">
            <tr>
              <td style="background:#ffffff;padding:20px 24px;border:1px solid {BORDER};
                border-bottom:3px solid {BRAND_BLUE};border-radius:8px 8px 0 0;">
                {logo_html}
              </td>
            </tr>
            <tr>
              <td style="padding:24px;border:1px solid {BORDER};border-top:none;border-radius:0 0 8px 8px;">
                <h1 style="margin:0 0 16px;font-size:18px;color:#0f172a;">Ново запитване от сайта</h1>
                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:14px;margin-bottom:16px;">
                  <tr><td style="padding:4px 0;color:{MUTED};width:90px;">Име</td><td style="padding:4px 0;color:#0f172a;">{name}</td></tr>
                  <tr><td style="padding:4px 0;color:{MUTED};">Имейл</td><td style="padding:4px 0;color:#0f172a;">{email}</td></tr>
                  <tr><td style="padding:4px 0;color:{MUTED};">Телефон</td><td style="padding:4px 0;color:#0f172a;">{phone}</td></tr>
                  {f'<tr><td style="padding:4px 0;color:{MUTED};">Тема</td><td style="padding:4px 0;color:#0f172a;">{escape(data["subject"])}</td></tr>' if data.get('subject') else ''}
                </table>
                <p style="margin:0;padding:12px 16px;background:#f8fafc;border-radius:8px;color:#0f172a;white-space:pre-line;">{message_html}</p>
              </td>
            </tr>
          </table>
        </div>
        """
        message = EmailMultiAlternatives(
            subject,
            text_body,
            settings.DEFAULT_FROM_EMAIL,
            settings.ADMIN_NOTIFICATION_EMAILS,
            headers={"Reply-To": data["email"]},
        )
        message.attach_alternative(html_body, "text/html")
        if logo_image is not None:
            message.mixed_subtype = "related"
            message.attach(logo_image)
        message.send(fail_silently=False)
        return Response({"detail": "Съобщението е изпратено успешно."})


# Search page sort options -> order_by(). "relevance" (the default) keeps
# the ranking below; the others match the category page's sort dropdown.
SEARCH_ORDERINGS = {
    "name": ("name",),
    "-name": ("-name",),
    "price_bgn": ("price_bgn", "name"),
    "-price_bgn": ("-price_bgn", "name"),
    "brand__name": ("brand__name", "name"),
    "-brand__name": ("-brand__name", "name"),
}
SEARCH_PAGE_SIZE = 24


def _decimal_param(value):
    try:
        return Decimal(str(value).replace(",", "."))
    except (InvalidOperation, ValueError):
        return None


class SearchView(APIView):
    """Product search. Besides `q`, takes the same filters as the category
    page: `ordering`, `price_bgn__gte` / `price_bgn__lte`, `brands`
    (comma-separated slugs), `category` (slug, incl. its subcategories) and
    `page`. Returns `count` and brand/category facets for the filter
    sidebar; each facet ignores its own filter, so ticking one brand keeps
    the others listed."""

    permission_classes = [AllowAny]

    def _matches(self, q):
        qs = (
            Product.objects.select_related("category", "brand")
            .prefetch_related("images")
            .filter(sellable_q(), status=Product.STATUS_PUBLISHED)
        )
        # Match products where every word in the query appears in at least one
        # searchable field — not just a literal substring of `name` (a query
        # like "офис стол" previously only matched if that exact phrase, in
        # that exact order, appeared in the name).
        words = q.split()
        primary = qs
        for word in words:
            primary = primary.filter(
                Q(name__icontains=word)
                | Q(supplier_id__icontains=word)
                | Q(external_id__icontains=word)
                | Q(item_number__icontains=word)
                | Q(brand__name__icontains=word)
                | Q(category__name__icontains=word)
            )
        # Descriptions only as a fallback: a marker described as "за копирна
        # хартия" must not show up in a search for копирна хартия when real
        # paper products match by name/category.
        if words and not primary.exists():
            for word in words:
                qs = qs.filter(
                    Q(name__icontains=word)
                    | Q(description__icontains=word)
                    | Q(short_description__icontains=word)
                    | Q(brand__name__icontains=word)
                    | Q(category__name__icontains=word)
                )
        else:
            qs = primary
        if words:
            all_words_in_name = Q()
            for word in words:
                all_words_in_name &= Q(name__icontains=word)
            qs = qs.annotate(
                relevance=Case(
                    When(name__icontains=q, then=Value(2)),
                    When(all_words_in_name, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            ).order_by("-relevance", "name")
        return qs

    def get(self, request):
        params = request.query_params
        q = (params.get("q") or params.get("search") or "").strip()
        matches = self._matches(q)

        brand_slugs = [s for s in params.get("brands", "").split(",") if s.strip()]
        brand_q = Q(brand__slug__in=brand_slugs) if brand_slugs else Q()

        category_q = Q()
        category_slug = params.get("category", "").strip()
        if category_slug:
            category = Category.objects.filter(slug=category_slug).first()
            category_q = (
                Q(category_id__in=get_descendant_category_ids(category))
                if category
                else Q(pk__in=[])
            )

        price_q = Q()
        low = _decimal_param(params.get("price_bgn__gte", ""))
        high = _decimal_param(params.get("price_bgn__lte", ""))
        if params.get("price_bgn__gte") and low is not None:
            price_q &= Q(price_bgn__gte=low)
        if params.get("price_bgn__lte") and high is not None:
            price_q &= Q(price_bgn__lte=high)

        qs = matches.filter(brand_q & category_q & price_q)
        # "brand__name,name" (the category page's form) -> its first field.
        ordering = SEARCH_ORDERINGS.get(params.get("ordering", "").split(",")[0])
        if ordering:
            qs = qs.order_by(*ordering)

        count = qs.count()
        try:
            page_number = max(1, int(params.get("page", "1")))
        except ValueError:
            page_number = 1
        offset = (page_number - 1) * SEARCH_PAGE_SIZE
        page = list(qs[offset : offset + SEARCH_PAGE_SIZE])

        brand_rows = (
            matches.filter(category_q & price_q, brand__isnull=False)
            .order_by()
            .values("brand__slug", "brand__name")
            .annotate(count=Count("id"))
            .order_by("brand__name")
        )
        category_rows = (
            matches.filter(brand_q & price_q, category__isnull=False)
            .order_by()
            .values("category__slug", "category__name")
            .annotate(count=Count("id"))
            .order_by("-count", "category__name")[:15]
        )

        active_promotions = get_active_promotions()
        pricing_user = get_pricing_user(request)
        serializer = ProductListSerializer(
            page,
            many=True,
            context={
                "request": request,
                "pricing_user": pricing_user,
                "active_promotions": active_promotions,
                "category_descendant_map": build_promo_category_descendant_map(
                    active_promotions
                ),
                "user_overrides": get_user_overrides(pricing_user),
                "favorite_product_ids": get_favorited_product_ids(pricing_user),
            },
        )
        return Response(
            {
                "results": serializer.data,
                "query": q,
                "count": count,
                "page": page_number,
                "page_size": SEARCH_PAGE_SIZE,
                "brands": [
                    {
                        "slug": row["brand__slug"],
                        "name": row["brand__name"],
                        "count": row["count"],
                    }
                    for row in brand_rows
                ],
                "categories": [
                    {
                        "slug": row["category__slug"],
                        "name": row["category__name"],
                        "count": row["count"],
                    }
                    for row in category_rows
                ],
            }
        )


def _invoice_pdf_response(order: Order, *, include_profit: bool = False):
    invoice = getattr(order, "invoice", None)
    if invoice is None:
        return Response(
            {"detail": "This order has no invoice yet."},
            status=status.HTTP_404_NOT_FOUND,
        )
    # include_profit must only ever be True for the IsAdminPortalUser-gated
    # admin download action below — it deliberately bypasses the cached
    # Invoice.pdf_file (which the customer-facing OrderViewSet.invoice also
    # reuses) so a profit-bearing PDF can never be handed to a customer.
    pdf_bytes = (
        get_admin_invoice_pdf_bytes(invoice)
        if include_profit
        else get_invoice_pdf_bytes(invoice)
    )
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    # Named after the order the customer knows ("Поръчка 45"), not the
    # internal INV-… number; content_disposition_header encodes the Cyrillic.
    response["Content-Disposition"] = content_disposition_header(
        True, f"Поръчка {order.number}.pdf"
    )
    return response


def _customer_pdf_response(pdf_bytes: bytes, name: str, customer_id) -> HttpResponse:
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{name}-{customer_id}.pdf"'
    return response


def _pigeon_express_label_response(order: Order):
    if not order.pigeon_express_label_pdf:
        return Response(
            {"detail": "This order has no Pigeon Express label yet."},
            status=status.HTTP_404_NOT_FOUND,
        )
    order.pigeon_express_label_pdf.open("rb")
    try:
        pdf_bytes = order.pigeon_express_label_pdf.read()
    finally:
        order.pigeon_express_label_pdf.close()
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = (
        f'attachment; filename="{order.pigeon_express_reference_number}.pdf"'
    )
    return response


class CartView(APIView):
    """The customer's own cart — reads/writes the exact same `Cart` row the
    admin per-customer cart tool (`AdminCustomerViewSet.cart`) operates on.
    There is one `Cart` per user; this and the admin endpoints are two
    permission-scoped doors onto the same data, never two separate stores."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        cart = get_or_create_cart(request.user)
        return Response(price_cart(cart))


class CartItemsView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        # No adding a product with no price (hidden from the shop anyway).
        product = get_object_or_404(
            Product.objects.filter(sellable_q()), pk=request.data.get("product_id")
        )
        quantity = int(request.data.get("quantity") or 1)
        if quantity < 1:
            return Response(
                {"detail": "quantity must be >= 1"}, status=status.HTTP_400_BAD_REQUEST
            )
        cart = get_or_create_cart(request.user)
        cart_add_item(cart, product, quantity)
        return Response(price_cart(cart), status=status.HTTP_201_CREATED)


class CartItemDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, item_id=None):
        cart = get_or_create_cart(request.user)
        get_object_or_404(CartItem, id=item_id, cart=cart)
        try:
            quantity = int(request.data.get("quantity"))
        except (TypeError, ValueError):
            quantity = 0
        if quantity < 1:
            return Response(
                {"detail": "quantity must be >= 1"}, status=status.HTTP_400_BAD_REQUEST
            )
        cart_set_item_quantity(cart, item_id, quantity)
        return Response(price_cart(cart))

    def delete(self, request, item_id=None):
        cart = get_or_create_cart(request.user)
        get_object_or_404(CartItem, id=item_id, cart=cart)
        cart_remove_item(cart, item_id)
        return Response(price_cart(cart))


class MyOrderViewSet(viewsets.ReadOnlyModelViewSet):
    """My Orders / Invoices (spec #22/#23) — the same `OrderSerializer` used
    by the admin endpoint already nests `invoice` (number/issued_at/pdf_file),
    so the Invoices page is just this same data filtered to orders that have
    one, rather than a second endpoint duplicating order data."""

    permission_classes = [IsAuthenticated]
    serializer_class = OrderSerializer
    lookup_field = "number"

    def get_queryset(self):
        return Order.objects.filter(user=self.request.user).prefetch_related(
            "items__product__images"
        )

    @action(detail=True, methods=["get"], url_path="invoice")
    def invoice(self, request, number=None):
        return _invoice_pdf_response(self.get_object())


class HomeSectionsView(APIView):
    """Best Sellers / New Products / Promotions for the homepage (spec #18).

    Best Sellers is computed from real confirmed-order line items — never
    fake/random data. Promotions pulls from the same active-Promotion set the
    centralized pricing engine uses, not a separately hand-picked list.
    """

    permission_classes = [AllowAny]
    # 8 looked reasonable against a handful of legacy/test products; against
    # the real ~3300-product supplier catalog it left the homepage looking
    # almost empty (particularly since Best Sellers/Promotions need real
    # confirmed orders/active promotions to show anything at all).
    SECTION_SIZE = 20

    def get(self, request):
        active_promotions = get_active_promotions()
        pricing_user = get_pricing_user(request)
        context = {
            "request": request,
            "pricing_user": pricing_user,
            "active_promotions": active_promotions,
            "category_descendant_map": build_promo_category_descendant_map(
                active_promotions
            ),
            "user_overrides": get_user_overrides(pricing_user),
            "favorite_product_ids": get_favorited_product_ids(pricing_user),
        }

        best_seller_ids = (
            OrderItem.objects.filter(order__status=Order.STATUS_CONFIRMED)
            .values("product_id")
            .annotate(total_qty=Sum("quantity"))
            .order_by("-total_qty")
            .values_list("product_id", flat=True)[: self.SECTION_SIZE]
        )
        best_sellers_by_id = {
            p.id: p
            for p in Product.objects.filter(
                sellable_q(),
                id__in=list(best_seller_ids),
                status=Product.STATUS_PUBLISHED,
            ).select_related("category", "brand")
        }
        best_sellers = [
            best_sellers_by_id[pid]
            for pid in best_seller_ids
            if pid in best_sellers_by_id
        ]

        new_products = list(
            Product.objects.filter(sellable_q(), status=Product.STATUS_PUBLISHED)
            .select_related("category", "brand")
            .order_by("-created_at")[: self.SECTION_SIZE]
        )

        promo_q = promoted_products_q(context["active_promotions"], pricing_user)
        promo_qs = Product.objects.filter(
            sellable_q(), status=Product.STATUS_PUBLISHED
        ).select_related("category", "brand")
        if promo_q is not None:
            promoted_products = list(
                promo_qs.filter(promo_q)
                .distinct()
                .order_by("-created_at")[: self.SECTION_SIZE]
            )
        else:
            promoted_products = []

        # Empty for guests/no-activity users — the frontend hides the
        # section entirely then, same as it already does for Best
        # Sellers/Promotions when those come back empty.
        recommended = list(
            get_recommended_products(pricing_user, limit=self.SECTION_SIZE)
        )

        return Response(
            {
                "best_sellers": ProductListSerializer(
                    best_sellers, many=True, context=context
                ).data,
                "new_products": ProductListSerializer(
                    new_products, many=True, context=context
                ).data,
                "promotions": ProductListSerializer(
                    promoted_products, many=True, context=context
                ).data,
                "recommended": ProductListSerializer(
                    recommended, many=True, context=context
                ).data,
            }
        )


class OrderCreateView(APIView):
    permission_classes = [AllowAny]
    throttle_scope = "order_create"

    def post(self, request):
        ser = OrderCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        try:
            order = create_order(
                user=request.user,
                customer_email=data["customer_email"],
                customer_name=data.get("customer_name") or "",
                customer_phone=data.get("customer_phone") or "",
                notes=data.get("notes") or "",
                items=data["items"],
                address_id=data.get("address_id"),
                shipping_method=data.get("shipping_method") or "",
                delivery_address_line=data.get("delivery_address_line") or "",
                delivery_city=data.get("delivery_city") or "",
                delivery_post_code=data.get("delivery_post_code") or "",
                speedy_office_id=data.get("speedy_office_id") or "",
                speedy_site_id=data.get("speedy_site_id") or "",
                speedy_site_name=data.get("speedy_site_name") or "",
                speedy_street_id=data.get("speedy_street_id") or "",
                speedy_street_name=data.get("speedy_street_name") or "",
                speedy_street_number=data.get("speedy_street_number") or "",
                speedy_additional_info=data.get("speedy_additional_info") or "",
                pigeon_express_city_id=data.get("pigeon_express_city_id") or "",
                pigeon_express_street_id=data.get("pigeon_express_street_id") or "",
                pigeon_express_street_name=data.get("pigeon_express_street_name") or "",
                pigeon_express_street_number=data.get("pigeon_express_street_number")
                or "",
                pigeon_express_additional_info=data.get(
                    "pigeon_express_additional_info"
                )
                or "",
                pigeon_express_office_id=data.get("pigeon_express_office_id") or "",
                payment_method=data.get("payment_method")
                or Order.PAYMENT_CASH_ON_DELIVERY,
                coupon_code=data.get("coupon_code") or "",
                is_company_order=data.get("is_company_order") or False,
                company_name=data.get("company_name") or "",
                company_eik=data.get("company_eik") or "",
                company_vat_number=data.get("company_vat_number") or "",
                company_address=data.get("company_address") or "",
                company_mol=data.get("company_mol") or "",
            )
        except CouponError as exc:
            return Response(
                {"coupon_code": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST
            )
        except UnpricedProductError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except PigeonExpressAPIError as exc:
            return Response(
                {"detail": f"Pigeon Express: {exc.message}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response(OrderSerializer(order).data, status=status.HTTP_201_CREATED)


class AdminProductViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAdminPortalUser]
    queryset = (
        Product.objects.select_related("category", "brand")
        .prefetch_related("images")
        # profit isn't a stored column - annotated here so it's sortable
        # via ?ordering=profit the same way as any real field. Matches
        # the frontend's own computeProfitBgn (client_price - admin_price)
        # exactly, including staying NULL (sorts to one end) when either
        # price is unset, same as the "—" it shows in that case.
        .annotate(profit=F("client_price") - F("admin_price"))
        .all()
    )
    search_fields = ("name", "slug", "external_id", "supplier_id", "item_number")
    filterset_fields = ("category__external_id", "brand__external_id", "status")
    ordering_fields = (
        "external_id",
        "name",
        "price_bgn",
        "client_price",
        "admin_price",
        "profit",
    )

    def get_queryset(self):
        qs = super().get_queryset()
        # ?zero_price=1 powers the admin products page's "needs a real
        # price" quick-fix panel - client_price is set once from the
        # supplier feed at creation and never auto-corrected on resync (so a
        # manual price edit always survives), so a bad starting value (the
        # supplier had no price for that SKU yet) otherwise sits there
        # unnoticed until someone happens to open that exact product.
        if self.request.query_params.get("zero_price"):
            qs = qs.filter(Q(client_price__isnull=True) | Q(client_price=0))
        return qs

    def get_serializer_class(self):
        if self.action in ("create", "update", "partial_update"):
            return AdminProductWriteSerializer
        if self.action == "retrieve":
            return ProductDetailSerializer
        return ProductListSerializer

    def get_serializer_context(self):
        # Without this, ProductListSerializer.get_promo_price_bgn falls back
        # to an empty active_promotions list (its default when the key is
        # missing from context) and promo_price_bgn comes back None for
        # every product — the admin list/profit figures would silently
        # ignore active promotions entirely, showing full pre-discount
        # profit even on a product that's currently on sale.
        context = super().get_serializer_context()
        context["active_promotions"] = get_active_promotions()
        context["category_descendant_map"] = build_promo_category_descendant_map(
            context["active_promotions"]
        )
        context["user_overrides"] = get_user_overrides(self.request.user)
        return context

    @action(detail=True, methods=["get", "patch"], url_path="pricing")
    def pricing(self, request, pk=None):
        product = self.get_object()
        if request.method.lower() == "get":
            return Response(ProductPricingSerializer(product).data)
        ser = ProductPricingSerializer(product, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response(ser.data)

    @action(
        detail=True,
        methods=["post"],
        url_path="images",
        parser_classes=[MultiPartParser, FormParser],
    )
    def upload_images(self, request, pk=None):
        product = self.get_object()
        files = request.FILES.getlist("images") or request.FILES.getlist("image")
        if not files:
            return Response(
                {"detail": "No files provided (expected 'images' field)."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        start = (product.images.aggregate(m=Max("sort_order"))["m"] or 0) + 1
        created = []
        for offset, uploaded in enumerate(files):
            saved_path = default_storage.save(
                f"products/{product.id}/{uploaded.name}", uploaded
            )
            created.append(
                ProductImage.objects.create(
                    product=product,
                    path=saved_path,
                    file_size=uploaded.size,
                    sort_order=start + offset,
                )
            )
        return Response(
            ProductImageSerializer(created, many=True).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["delete"], url_path=r"images/(?P<image_id>[^/.]+)")
    def delete_image(self, request, pk=None, image_id=None):
        product = self.get_object()
        image = get_object_or_404(ProductImage, id=image_id, product=product)
        if image.path.startswith("products/"):
            default_storage.delete(image.path)
        image.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def destroy(self, request, *args, **kwargs):
        # Soft delete: archive instead of hard-deleting, so historical orders
        # that reference this product (OrderItem.product, SET_NULL on hard
        # delete) never lose their product link, and it simply disappears
        # from the public catalog (already filtered to status=published).
        product = self.get_object()
        product.status = Product.STATUS_ARCHIVED
        product.save(update_fields=["status", "updated_at"])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=["post"], url_path="sync")
    def sync(self, request):
        # Runs the sync inline (not via Celery) — the whole catalog is ~30
        # supplier pages, so this genuinely takes real time (a minute-plus),
        # not "a few dozen requests." Calls Command().handle() directly
        # rather than call_command()/manage.py: both of those route through
        # BaseCommand.execute(), which does `self.stdout.write(output)` on
        # whatever handle() returns — fine for a string, but crashes on the
        # (created, updated) tuple this command needs to hand back here.
        if not settings.SUPPLIER_CATALOG_API_KEY:
            return Response(
                {
                    "detail": "SUPPLIER_CATALOG_API_KEY не е зададен в .env — "
                    "синхронизацията не може да се стартира."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            sync_command = SyncSupplierCatalogCommand()
            sync_command.handle()
        except requests.RequestException as exc:
            return Response(
                {"detail": f"Грешка при връзка с доставчика: {exc}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response(
            {
                "created": sync_command.created_count,
                "updated": sync_command.updated_count,
            }
        )


class AdminNotificationViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    permission_classes = [IsAdminPortalUser]
    serializer_class = OrderNotificationSerializer
    queryset = OrderNotification.objects.select_related(
        "order", "order__user"
    ).prefetch_related("order__items__product__images")

    def get_queryset(self):
        # ?status=pending|confirmed|rejected — the admin orders page's
        # filter buttons, so an old still-pending order can't drop out of
        # sight behind newer ones on later pages.
        qs = super().get_queryset()
        order_status = self.request.query_params.get("status")
        if order_status in dict(Order.STATUS_CHOICES):
            qs = qs.filter(order__status=order_status)
        return qs

    @action(detail=True, methods=["post"])
    def mark_read(self, request, pk=None):
        note = self.get_object()
        note.is_read = True
        note.save(update_fields=["is_read", "updated_at"])
        return Response(OrderNotificationSerializer(note).data)


class AdminOrderViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAdminPortalUser]
    queryset = Order.objects.select_related("user").prefetch_related(
        "items__product__images"
    )
    serializer_class = OrderSerializer
    lookup_field = "number"
    filterset_fields = ("user", "status")

    @action(detail=True, methods=["get"], url_path="invoice")
    def invoice(self, request, number=None):
        return _invoice_pdf_response(self.get_object(), include_profit=True)

    @action(detail=True, methods=["get"], url_path="speedy-label")
    def speedy_label(self, request, number=None):
        order = self.get_object()
        if not order.speedy_label_pdf:
            return Response(
                {"detail": "This order has no Speedy label yet."},
                status=status.HTTP_404_NOT_FOUND,
            )
        with order.speedy_label_pdf.open("rb") as f:
            response = HttpResponse(f.read(), content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="{order.speedy_waybill_number}.pdf"'
        )
        return response

    @action(detail=True, methods=["get"], url_path="pigeon-express-label")
    def pigeon_express_label(self, request, number=None):
        return _pigeon_express_label_response(self.get_object())

    @action(detail=True, methods=["post"], url_path="pigeon-express-package")
    def pigeon_express_package(self, request, number=None):
        order = self.get_object()
        if order.shipping_method not in (
            Order.SHIPPING_PIGEON_EXPRESS_ADDRESS,
            Order.SHIPPING_PIGEON_EXPRESS_OFFICE,
            Order.SHIPPING_PIGEON_EXPRESS_LOCKER,
        ):
            return Response(
                {"detail": "This order isn't shipped via Pigeon Express."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if order.pigeon_express_reference_number:
            return Response(
                {"detail": "Shipment already registered — package details are frozen."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        fields = {
            "weight_kg": "pigeon_express_package_weight_kg",
            "length_cm": "pigeon_express_package_length_cm",
            "width_cm": "pigeon_express_package_width_cm",
            "height_cm": "pigeon_express_package_height_cm",
        }
        for request_key, model_field in fields.items():
            if request_key not in request.data:
                continue
            raw = request.data.get(request_key)
            if raw in (None, ""):
                setattr(order, model_field, None)
                continue
            try:
                setattr(order, model_field, Decimal(str(raw)))
            except InvalidOperation:
                return Response(
                    {request_key: ["Невалидна стойност."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        order.save(update_fields=[*fields.values(), "updated_at"])
        return Response(OrderSerializer(order, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def confirm(self, request, number=None):
        order = self.get_object()
        if order.status != Order.STATUS_PENDING:
            return Response(
                {"detail": "Order is not pending"}, status=status.HTTP_400_BAD_REQUEST
            )
        # Promotions/individual prices added for this client after the
        # order came in (e.g. while the admin was reviewing it) reach the
        # invoice - only where they make a line cheaper, never dearer.
        apply_current_discounts_to_pending_order(order)
        order.status = Order.STATUS_CONFIRMED
        order.save(update_fields=["status", "updated_at"])
        # Handled — done here, not in a separate request from the browser
        # that could be lost and leave it unread forever. Before the Pigeon
        # step below, so a shipment-failure warning stays unread.
        order.notifications.update(is_read=True)
        issue_invoice_for_order(order)
        deactivate_used_item_promotions(order)
        # Before the emails, so the customer's email can carry the tracking
        # link. Wrapped so a Pigeon Express outage never blocks the confirm
        # itself — surfaced via a notification instead, for an admin to
        # retry manually; the emails still go out, just without the link.
        try:
            create_pigeon_express_shipment_for_order(order)
        except PigeonExpressAPIError as exc:
            OrderNotification.objects.create(
                order=order,
                message=(
                    f"⚠ Pigeon Express: неуспешно създаване на пратка за "
                    f"поръчка {order.number} — {exc.message}"
                ),
            )
        try:
            create_speedy_shipment_for_order(order)
        except SpeedyAPIError as exc:
            OrderNotification.objects.create(
                order=order,
                message=(
                    f"⚠ Speedy: неуспешно създаване на пратка за "
                    f"поръчка {order.number} — {exc.message}"
                ),
            )
        send_customer_invoice_email(order)
        send_admin_confirmation_email(order)
        return Response(OrderSerializer(order, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def reprice(self, request, number=None):
        # Re-checks current promotions against a still-pending order before
        # it's confirmed — lets admin apply a promotion the customer missed,
        # or pick up one that started after the order came in, so the
        # invoice that goes out on confirm reflects the real, current price
        # rather than being permanently stuck at checkout-time pricing.
        order = self.get_object()
        try:
            reprice_pending_order(order)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(OrderSerializer(order, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="add-item")
    def add_item(self, request, number=None):
        # Lets admin add/swap a product to a still-pending order before
        # confirming or rejecting - e.g. a free gift (pass unit_price=0) or
        # a replacement for an out-of-stock item.
        order = self.get_object()
        product = Product.objects.filter(id=request.data.get("product_id")).first()
        if product is None:
            return Response(
                {"detail": "Продуктът не е намерен."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            quantity = int(request.data.get("quantity") or 1)
        except (TypeError, ValueError):
            return Response(
                {"detail": "Невалидно количество."}, status=status.HTTP_400_BAD_REQUEST
            )
        unit_price_raw = request.data.get("unit_price")
        unit_price = (
            Decimal(str(unit_price_raw)) if unit_price_raw not in (None, "") else None
        )
        try:
            add_item_to_pending_order(order, product, quantity, unit_price)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(OrderSerializer(order, context={"request": request}).data)

    @action(
        detail=True,
        methods=["patch", "delete"],
        url_path=r"items/(?P<item_id>[^/.]+)",
    )
    def item_detail(self, request, number=None, item_id=None):
        # PATCH {"quantity": n} changes a line's quantity, DELETE removes it;
        # both only on a still-pending order.
        order = self.get_object()
        try:
            if request.method == "DELETE":
                remove_item_from_pending_order(order, item_id)
            else:
                try:
                    quantity = int(request.data.get("quantity"))
                except (TypeError, ValueError):
                    return Response(
                        {"detail": "Невалидно количество."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                set_pending_order_item_quantity(order, item_id, quantity)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(OrderSerializer(order, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, number=None):
        order = self.get_object()
        if order.status != Order.STATUS_PENDING:
            return Response(
                {"detail": "Order is not pending"}, status=status.HTTP_400_BAD_REQUEST
            )
        reason = request.data.get("reason") or "Липса на продукт / отказана поръчка"
        order.status = Order.STATUS_REJECTED
        order.reject_reason = reason
        order.save(update_fields=["status", "reject_reason", "updated_at"])
        order.notifications.update(is_read=True)
        deactivate_used_item_promotions(order)
        send_customer_rejection_email(order)
        return Response(OrderSerializer(order, context={"request": request}).data)


class AdminPromotionViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAdminPortalUser]
    queryset = Promotion.objects.select_related("user", "product", "category")
    serializer_class = PromotionSerializer
    filterset_fields = ("scope", "active", "discount_type", "user", "product")
    search_fields = ("name",)


class AdminCouponViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAdminPortalUser]
    queryset = Coupon.objects.select_related(
        "user", "redeemed_by", "redeemed_order"
    ).all()
    serializer_class = CouponSerializer
    filterset_fields = ("active", "user")
    search_fields = ("code",)

    def perform_create(self, serializer):
        code = (serializer.validated_data.get("code") or "").strip().upper()
        serializer.save(code=code or Coupon.generate_code())

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        coupon = Coupon.objects.get(id=response.data["id"])
        email_sent = False
        email_error = None
        if coupon.user_id is not None:
            # A coupon-creation 201 must never be blocked by an email
            # provider hiccup — the code is real and usable either way; the
            # admin just also gets told directly whether the heads-up email
            # actually went out, rather than the response silently claiming
            # success on both.
            try:
                email_sent = send_coupon_email(coupon)
            except Exception as exc:  # noqa: BLE001
                email_error = str(exc)
        response.data["email_sent"] = email_sent
        if email_error:
            response.data["email_error"] = email_error
        return response


class CouponValidateView(APIView):
    """Customer-facing: checks a code at checkout before the order is
    actually submitted — a preview only, the real (and only enforced)
    validation happens again inside create_order at submit time, same
    "server never trusts a client-side check" rule as pricing everywhere
    else in this app."""

    permission_classes = [AllowAny]
    throttle_scope = "coupon"

    def post(self, request):
        code = (request.data.get("code") or "").strip()
        if not code:
            return Response(
                {"detail": "Въведете купон код."}, status=status.HTTP_400_BAD_REQUEST
            )
        try:
            coupon = get_valid_coupon(code, request.user)
            subtotal = request.data.get("subtotal")
            if subtotal is not None:
                check_min_order_amount(coupon, Decimal(str(subtotal)))
        except CouponError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {
                "code": coupon.code,
                "discount_type": coupon.discount_type,
                "value": str(coupon.value),
            }
        )


class AdminPriceOverrideViewSet(viewsets.ModelViewSet):
    """Per-customer individual pricing — see pricing/services.py for how this
    is applied (always beats promotions, never stacks)."""

    permission_classes = [IsAdminPortalUser]
    queryset = AdminPriceOverride.objects.select_related("product", "user").all()
    serializer_class = AdminPriceOverrideSerializer
    filterset_fields = ("product", "user")


class AdminDashboardStatsView(APIView):
    """One-call summary for the admin dashboard landing page — avoids the
    frontend firing off several paginated list requests just to read counts."""

    permission_classes = [IsAdminPortalUser]

    def get(self, request):
        return Response(
            {
                "pending_orders": Order.objects.filter(
                    status=Order.STATUS_PENDING
                ).count(),
                "unread_notifications": OrderNotification.objects.filter(
                    is_read=False
                ).count(),
                "total_customers": User.objects.filter(is_staff=False).count(),
                "total_products": Product.objects.filter(
                    status=Product.STATUS_PUBLISHED
                ).count(),
            }
        )


class AdminCustomerViewSet(mixins.DestroyModelMixin, viewsets.ReadOnlyModelViewSet):
    """The admin customers table (spec #3) — summary counts only; the detail
    page composes this with the already-existing admin/orders, admin/price-
    overrides and admin/promotions endpoints (each filterable by ?user=<id>)
    plus the activity endpoint, rather than duplicating that data here.

    Deletable (not just read-only) so admin can remove a customer account
    on request. Safe to actually delete the User row: Order.user is
    SET_NULL (orders/invoices are already denormalized with
    customer_name/email/phone, so real order history survives losing the
    account), and get_queryset already excludes staff — an admin account
    simply 404s here rather than being deletable through this endpoint."""

    permission_classes = [IsAdminPortalUser]
    serializer_class = AdminCustomerSerializer

    def get_queryset(self):
        qs = User.objects.filter(is_staff=False).annotate(
            order_count=Count("orders", distinct=True),
            cart_item_count=Count("cart__items", distinct=True),
            promotion_count=Count("promotions", distinct=True),
            price_override_count=Count("price_overrides", distinct=True),
            activity_count=Count("product_views", distinct=True),
        )
        q = (self.request.query_params.get("search") or "").strip()
        if q:
            qs = qs.filter(Q(username__icontains=q) | Q(email__icontains=q))
        return qs.order_by("-date_joined")

    @action(detail=True, methods=["get"], url_path="prices-pdf")
    def prices_pdf(self, request, pk=None):
        # Client-facing: the customer's individual prices, to hand to them.
        return _customer_pdf_response(
            generate_customer_prices_pdf(self.get_object()), "individualni-ceni", pk
        )

    @action(detail=True, methods=["get"], url_path="promotions-pdf")
    def promotions_pdf(self, request, pk=None):
        # Client-facing: the customer's current and upcoming promotions.
        return _customer_pdf_response(
            generate_customer_promotions_pdf(self.get_object()), "promocii", pk
        )

    @action(detail=True, methods=["get"], url_path="cart")
    def cart(self, request, pk=None):
        # Same Cart row a logged-in customer's own storefront cart reads from
        # (see CartView/CartItemView below) — admin is looking at the actual
        # customer cart, not a separate admin-only copy of it.
        customer = self.get_object()
        cart = get_or_create_cart(customer)
        return Response(price_cart(cart))

    @action(detail=True, methods=["post"], url_path="cart/items")
    def add_cart_item(self, request, pk=None):
        customer = self.get_object()
        product = get_object_or_404(Product, pk=request.data.get("product_id"))
        quantity = int(request.data.get("quantity") or 1)
        if quantity < 1:
            return Response(
                {"detail": "quantity must be >= 1"}, status=status.HTTP_400_BAD_REQUEST
            )
        cart = get_or_create_cart(customer)
        cart_add_item(cart, product, quantity)
        return Response(price_cart(cart), status=status.HTTP_201_CREATED)

    @action(
        detail=True,
        methods=["patch", "delete"],
        url_path=r"cart/items/(?P<item_id>[^/.]+)",
    )
    def cart_item_detail(self, request, pk=None, item_id=None):
        customer = self.get_object()
        cart = get_or_create_cart(customer)
        get_object_or_404(CartItem, id=item_id, cart=cart)
        if request.method == "DELETE":
            cart_remove_item(cart, item_id)
            return Response(price_cart(cart))
        quantity = request.data.get("quantity")
        try:
            quantity = int(quantity)
        except (TypeError, ValueError):
            quantity = 0
        if quantity < 1:
            return Response(
                {"detail": "quantity must be >= 1"}, status=status.HTTP_400_BAD_REQUEST
            )
        cart_set_item_quantity(cart, item_id, quantity)
        return Response(price_cart(cart))


class AdminUserListView(APIView):
    """Minimal user search for the promotions admin page's user picker."""

    permission_classes = [IsAdminPortalUser]

    def get(self, request):
        q = (request.query_params.get("search") or "").strip()
        qs = User.objects.all()
        if q:
            qs = qs.filter(Q(username__icontains=q) | Q(email__icontains=q))
        qs = qs.order_by("username")[:20]
        return Response(
            [{"id": u.id, "username": u.username, "email": u.email} for u in qs]
        )


def serialize_user(user):
    profile = getattr(user, "profile", None)
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "phone": profile.phone if profile else "",
        "is_staff": user.is_staff,
        "is_admin_portal": bool(profile and profile.is_admin_portal) or user.is_staff,
        "is_developer": is_developer_user(user),
        "christmas_gift_opened": bool(profile and profile.christmas_gift_opened_at),
    }


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(serialize_user(request.user))

    def patch(self, request):
        ser = ProfileUpdateSerializer(
            instance=request.user, data=request.data, partial=True
        )
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        user = request.user
        if "first_name" in data:
            user.first_name = data["first_name"]
        if "last_name" in data:
            user.last_name = data["last_name"]
        if "email" in data:
            user.email = data["email"]
            user.username = data["email"]
        user.save()
        if "phone" in data:
            profile, _ = Profile.objects.get_or_create(user=user)
            profile.phone = data["phone"]
            profile.save(update_fields=["phone", "updated_at"])
        return Response(serialize_user(user))


class MeChristmasGiftView(APIView):
    """Records that this user opened (or closed) the one-time Christmas
    gift, so it never shows again on any device. Idempotent: the first
    time is kept."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        profile, _ = Profile.objects.get_or_create(user=request.user)
        if profile.christmas_gift_opened_at is None:
            profile.christmas_gift_opened_at = timezone.now()
            profile.save(update_fields=["christmas_gift_opened_at", "updated_at"])
        return Response(serialize_user(request.user))


class RegisterView(APIView):
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        ser = RegisterSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        user = User.objects.create_user(
            username=data["email"],
            email=data["email"],
            password=data["password"],
            first_name=data["first_name"],
            last_name=data.get("last_name") or "",
        )
        Profile.objects.update_or_create(
            user=user,
            defaults={
                "phone": data["phone"],
                # Recorded, not assumed — an auditable timestamp that this
                # specific account explicitly accepted the current Terms/
                # Privacy Policy at signup.
                "terms_accepted_at": timezone.now(),
            },
        )
        login(request, user)
        return Response(serialize_user(user), status=status.HTTP_201_CREATED)


class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        username = request.data.get("username") or ""
        password = request.data.get("password") or ""
        user = authenticate(request, username=username, password=password)
        if user is None:
            return Response(
                {"detail": "Invalid credentials"}, status=status.HTTP_400_BAD_REQUEST
            )
        login(request, user)
        return Response(serialize_user(user))


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        logout(request)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_scope = "auth"

    def post(self, request):
        ser = ChangePasswordSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        if not request.user.check_password(data["current_password"]):
            return Response(
                {"detail": "Текущата парола е грешна."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        request.user.set_password(data["new_password"])
        request.user.save(update_fields=["password"])
        # Re-establish the session under the new password hash so the user
        # isn't unexpectedly logged out by their own password change.
        update_session_auth_hash(request, request.user)
        return Response({"detail": "Паролата е сменена успешно."})


class PasswordResetRequestView(APIView):
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        ser = PasswordResetRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        request_password_reset(ser.validated_data["email"])
        # Always the same response whether or not the email matched an
        # account — the request-side already guarantees no enumeration.
        return Response(
            {"detail": "Ако имейлът съществува, изпратихме линк за смяна на паролата."}
        )


class PasswordResetConfirmView(APIView):
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        ser = PasswordResetConfirmSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        ok = confirm_password_reset(
            ser.validated_data["uid"],
            ser.validated_data["token"],
            ser.validated_data["new_password"],
        )
        if not ok:
            return Response(
                {"detail": "Линкът е невалиден или изтекъл."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response({"detail": "Паролата е сменена успешно."})


class AddressViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = AddressSerializer

    def get_queryset(self):
        return Address.objects.filter(user=self.request.user)

    def _clear_other_defaults(self, exclude_pk=None):
        qs = Address.objects.filter(user=self.request.user, is_default=True)
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        qs.update(is_default=False)

    def perform_create(self, serializer):
        if serializer.validated_data.get("is_default"):
            self._clear_other_defaults()
        serializer.save(user=self.request.user)

    def perform_update(self, serializer):
        if serializer.validated_data.get("is_default"):
            self._clear_other_defaults(exclude_pk=serializer.instance.pk)
        serializer.save()


class FavoriteViewSet(viewsets.ModelViewSet):
    """Wishlist — persisted per logged-in user so it follows them across devices."""

    permission_classes = [IsAuthenticated]
    serializer_class = FavoriteSerializer
    http_method_names = ["get", "post", "delete", "head", "options"]

    def get_queryset(self):
        return (
            Favorite.objects.filter(user=self.request.user)
            .select_related("product__category", "product__brand")
            .prefetch_related("product__images")
        )

    def create(self, request, *args, **kwargs):
        product = get_object_or_404(
            Product, pk=request.data.get("product_id") or request.data.get("product")
        )
        favorite, _ = Favorite.objects.get_or_create(user=request.user, product=product)
        return Response(
            FavoriteSerializer(favorite, context=self.get_serializer_context()).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=False, methods=["post"])
    def toggle(self, request):
        # Lets the product-card heart icon flip state in one call instead of
        # the frontend having to look up the favorite's id first.
        product = get_object_or_404(
            Product, pk=request.data.get("product_id") or request.data.get("product")
        )
        favorite = Favorite.objects.filter(user=request.user, product=product).first()
        if favorite:
            favorite.delete()
            return Response({"favorited": False})
        Favorite.objects.create(user=request.user, product=product)
        return Response({"favorited": True})


class TrackProductViewView(APIView):
    """Records that the logged-in customer viewed a product.

    Authenticated-only by design (spec #26 privacy constraints) — anonymous
    browsing is never tracked, so there's no cookie/fingerprint tracking to
    consent-gate here.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        product = get_object_or_404(Product, pk=request.data.get("product_id"))
        view = track_product_view(request.user, product)
        return Response(ProductViewSerializer(view).data)


class AdminCustomerActivityView(APIView):
    """Per-customer viewed products/categories, for admin to inform individual
    promotions (spec #26). Scoped to one explicit customer id — an admin can
    never list all customers' activity in one undifferentiated feed."""

    permission_classes = [IsAdminPortalUser]

    def get(self, request, user_id=None):
        qs = (
            ProductView.objects.filter(user_id=user_id)
            .select_related("product", "category")
            .prefetch_related("product__images")
            .order_by("-last_viewed_at")
        )
        target_user = User.objects.filter(id=user_id).first()
        active_promotions = get_active_promotions()
        context = {
            # Same pricing engine every storefront/cart view uses — the
            # price shown here is exactly what this customer would actually
            # pay right now, e.g. immediately reflecting a promotion an
            # admin just added from this same tab.
            "active_promotions": active_promotions,
            "category_descendant_map": build_promo_category_descendant_map(
                active_promotions
            ),
            "user_overrides": get_user_overrides(target_user),
            "pricing_user": target_user,
        }
        return Response(ProductViewSerializer(qs, many=True, context=context).data)


class SpeedyOfficeListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        city = request.query_params.get("city") or ""
        query = request.query_params.get("q") or ""
        site_id = request.query_params.get("site_id") or ""
        try:
            offices = get_speedy_client().search_offices(city, query, site_id)
        except SpeedyAPIError as exc:
            return Response({"detail": exc.message}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(SpeedyOfficeSerializer(offices, many=True).data)


class SpeedyCityListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        try:
            cities = get_speedy_client().search_cities(
                request.query_params.get("q") or ""
            )
        except SpeedyAPIError as exc:
            return Response({"detail": exc.message}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(cities)


class SpeedyStreetListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        try:
            streets = get_speedy_client().search_streets(
                request.query_params.get("site_id") or "",
                request.query_params.get("q") or "",
            )
        except SpeedyAPIError as exc:
            return Response({"detail": exc.message}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(streets)


class SpeedyPriceTableView(APIView):
    """Speedy's price per weight bracket to the chosen office/city — the
    checkout shows this table; the customer pays the courier."""

    permission_classes = [AllowAny]

    def post(self, request):
        try:
            rows = calculate_speedy_price_table(request.data)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except SpeedyAPIError as exc:
            return Response({"detail": exc.message}, status=status.HTTP_502_BAD_GATEWAY)
        return Response({"results": rows})


class SpeedyQuoteView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        shipping_method = request.data.get("shipping_method") or ""
        if shipping_method not in (
            "speedy_address",
            "speedy_office",
            "speedy_courier_address",
        ):
            return Response(
                {"detail": "shipping_method must be a speedy_* method"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Never charged at checkout - the customer pays the courier.
        return Response({"shipping_cost_bgn": "0.00"})


class PigeonExpressCityListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        name = request.query_params.get("name") or ""
        postal_code = request.query_params.get("postal_code") or ""
        try:
            page = int(request.query_params.get("page") or 1)
        except ValueError:
            page = 1
        try:
            result = get_pigeon_express_client().search_cities(
                name=name, postal_code=postal_code, page=page
            )
        except PigeonExpressAPIError as exc:
            return Response({"detail": exc.message}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(
            {
                "results": PigeonExpressCitySerializer(
                    result["results"], many=True
                ).data,
                "meta": result["meta"],
            }
        )


class PigeonExpressStreetListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, city_id=None):
        name = request.query_params.get("name") or ""
        try:
            result = get_pigeon_express_client().search_streets(city_id, name=name)
        except PigeonExpressAPIError as exc:
            return Response({"detail": exc.message}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(
            {
                "results": PigeonExpressStreetSerializer(
                    result["results"], many=True
                ).data
            }
        )


class PigeonExpressOfficeListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        office_type = request.query_params.get("type") or "office"
        name = request.query_params.get("name") or ""
        city_id = request.query_params.get("city_id") or ""
        try:
            result = get_pigeon_express_client().search_offices(
                type=office_type,
                name=name,
                city_id=city_id,
                # A whole city for the map; a name search stays short.
                per_page=100 if city_id and not name else 20,
            )
        except PigeonExpressAPIError as exc:
            return Response({"detail": exc.message}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(
            {
                "results": PigeonExpressOfficeSerializer(
                    result["results"], many=True
                ).data
            }
        )


class PigeonExpressQuoteView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        # Delegates to the exact same service function create_order calls,
        # so the price shown at checkout can never drift from what actually
        # gets charged.
        try:
            quote = calculate_pigeon_express_quote(request.data)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except PigeonExpressAPIError as exc:
            return Response(
                {"detail": exc.message, "errors": exc.errors},
                status=(
                    status.HTTP_422_UNPROCESSABLE_ENTITY
                    if exc.status_code == 422
                    else status.HTTP_502_BAD_GATEWAY
                ),
            )
        return Response(quote)


class PigeonExpressPriceTableView(APIView):
    """Pigeon's shipping price per weight bracket to the chosen destination —
    the checkout shows this table; the customer pays the courier."""

    permission_classes = [AllowAny]

    def post(self, request):
        try:
            rows = calculate_pigeon_express_price_table(request.data)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except PigeonExpressAPIError as exc:
            return Response(
                {"detail": exc.message, "errors": exc.errors},
                status=(
                    status.HTTP_422_UNPROCESSABLE_ENTITY
                    if exc.status_code == 422
                    else status.HTTP_502_BAD_GATEWAY
                ),
            )
        return Response({"results": rows})


class AdminPigeonExpressPickupOfficeView(APIView):
    """The Pigeon Express office we drop parcels off at, picked from the
    admin panel instead of hand-copying an ID into .env."""

    permission_classes = [IsAdminPortalUser]

    def _response(self, site_settings):
        return Response(
            {
                "office_id": get_pigeon_express_pickup_office_id(),
                "office_name": (
                    site_settings.pigeon_express_pickup_office_name
                    if site_settings and site_settings.pigeon_express_pickup_office_id
                    else ""
                ),
            }
        )

    def get(self, request):
        return self._response(SiteSettings.objects.first())

    def put(self, request):
        office_id = str(request.data.get("office_id") or "").strip()
        if not office_id:
            return Response(
                {"detail": "office_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Confirms the ID against Pigeon itself, so a typo can never be
        # saved and silently break every checkout quote.
        try:
            office = get_pigeon_express_client().get_office(office_id)
        except PigeonExpressAPIError as exc:
            return Response(
                {"detail": f"Pigeon Express: {exc.message}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        if office is None:
            return Response(
                {"detail": "Pigeon Express has no office with this ID."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        site_settings = SiteSettings.objects.first() or SiteSettings()
        site_settings.pigeon_express_pickup_office_id = office_id
        site_settings.pigeon_express_pickup_office_name = " — ".join(
            part for part in (office.get("name"), office.get("address")) if part
        )[:255]
        site_settings.save()
        return self._response(site_settings)


class BackupListView(APIView):
    permission_classes = [IsDeveloperUser]

    def get(self, request):
        from backups.services import list_backups

        return Response(list_backups())


class BackupRestoreView(APIView):
    permission_classes = [IsDeveloperUser]

    def post(self, request, name):
        from backups.services import request_restore

        try:
            request_restore(name)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"detail": "Restore requested."})


class BackupRestoreStatusView(APIView):
    permission_classes = [IsDeveloperUser]

    def get(self, request):
        from backups.services import get_restore_status

        return Response(get_restore_status())


HERO_BANNER_MAX_BYTES = 10 * 1024 * 1024
HERO_BANNER_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}


class HeroBannerView(APIView):
    """{"banner": ...} - the home-page hero banner currently switched on in
    the admin, or null when none is (the storefront then shows its default
    hero)."""

    permission_classes = [AllowAny]

    def get(self, request):
        banner = HeroBanner.objects.filter(is_active=True).first()
        # Always an object, so "none active" is an explicit null rather than
        # an empty body.
        return Response(
            {"banner": HeroBannerSerializer(banner).data if banner else None}
        )


class AdminHeroBannerViewSet(viewsets.ModelViewSet):
    """Admin "Банери": upload a banner image (multipart `image`, optional
    `title`), then mark its buttons (`hotspots`) and switch it on. Switching
    one on switches every other one off - only one is shown at a time."""

    permission_classes = [IsAdminPortalUser]
    queryset = HeroBanner.objects.all()
    serializer_class = HeroBannerSerializer
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def create(self, request, *args, **kwargs):
        uploaded = request.FILES.get("image")
        if uploaded is None:
            return Response(
                {"detail": "Изберете картинка."}, status=status.HTTP_400_BAD_REQUEST
            )
        if uploaded.size > HERO_BANNER_MAX_BYTES:
            return Response(
                {"detail": "Картинката е по-голяма от 10 MB."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Check it really is an image (not just named like one) and read its
        # size - the storefront needs width/height to keep the hotspots in
        # place and to avoid the page jumping while it loads.
        try:
            with PILImage.open(uploaded) as image:
                image_format = image.format
                width, height = image.size
                image.verify()
        except (OSError, SyntaxError, ValueError, PILImage.DecompressionBombError):
            # UnidentifiedImageError is an OSError; truncated/corrupt files
            # raise OSError/SyntaxError; absurd pixel counts DecompressionBomb.
            return Response(
                {"detail": "Файлът не е картинка."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        extension = HERO_BANNER_FORMATS.get(image_format)
        if extension is None:
            return Response(
                {"detail": "Позволени са JPG, PNG и WebP."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        uploaded.seek(0)
        path = default_storage.save(
            f"hero-banners/{uuid.uuid4().hex}{extension}", uploaded
        )
        banner = HeroBanner.objects.create(
            title=(request.data.get("title") or "").strip()[:255],
            image_path=path,
            width=width,
            height=height,
        )
        return Response(
            HeroBannerSerializer(banner).data, status=status.HTTP_201_CREATED
        )

    def perform_update(self, serializer):
        with transaction.atomic():
            banner = serializer.save()
            if banner.is_active:
                HeroBanner.objects.exclude(pk=banner.pk).update(is_active=False)

    def perform_destroy(self, instance):
        path = instance.image_path
        instance.delete()
        if (
            path.startswith("hero-banners/")
            and not HeroBanner.objects.filter(image_path=path).exists()
        ):
            default_storage.delete(path)
