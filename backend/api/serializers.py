import uuid
from decimal import ROUND_DOWN, Decimal

from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.urls import reverse
from django.utils.text import slugify
from rest_framework import serializers

from accounts.models import Address
from activity.models import ProductView
from banners.models import HeroBanner
from brands.models import Brand
from categories.models import Category
from coupons.models import Coupon
from favorites.models import Favorite
from navigation.models import Menu, MenuItem
from orders.models import Invoice, Order, OrderItem, OrderNotification
from orders.services import estimate_pigeon_express_weight_kg
from pages.models import Page
from pages.services import render_page_body
from pricing.models import AdminPriceOverride
from pricing.services import get_base_price, get_effective_price
from products.models import Product, ProductImage, next_item_number
from promotions.models import Promotion
from shipping.models import SpeedyOffice
from shipping.pigeon_express import PigeonExpressAPIError, get_pigeon_express_client
from shipping.services import get_speedy_client


def is_admin_user(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_staff:
        return True
    profile = getattr(user, "profile", None)
    return bool(profile and profile.is_admin_portal)


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()


class PasswordResetConfirmSerializer(serializers.Serializer):
    uid = serializers.CharField()
    token = serializers.CharField()
    new_password = serializers.CharField()

    def validate_new_password(self, value):
        validate_password(value)
        return value


class RegisterSerializer(serializers.Serializer):
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    email = serializers.EmailField()
    phone = serializers.CharField(max_length=64)
    password = serializers.CharField()
    password_confirm = serializers.CharField()
    # Required True — not preselected/defaulted — so consent is always an
    # explicit customer action, never assumed.
    terms_accepted = serializers.BooleanField()

    def validate_email(self, value):
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("Вече съществува акаунт с този имейл.")
        return value

    def validate_terms_accepted(self, value):
        if not value:
            raise serializers.ValidationError(
                "Трябва да приемете Общите условия и Политиката за поверителност."
            )
        return value

    def validate(self, attrs):
        if attrs["password"] != attrs.get("password_confirm"):
            raise serializers.ValidationError(
                {"password_confirm": "Паролите не съвпадат."}
            )
        validate_password(attrs["password"])
        return attrs


class ProfileUpdateSerializer(serializers.Serializer):
    first_name = serializers.CharField(max_length=150, required=False)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    email = serializers.EmailField(required=False)
    phone = serializers.CharField(max_length=64, required=False, allow_blank=True)

    def validate_email(self, value):
        qs = User.objects.filter(email__iexact=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("Вече съществува акаунт с този имейл.")
        return value


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField()
    new_password = serializers.CharField()
    new_password_confirm = serializers.CharField()

    def validate(self, attrs):
        if attrs["new_password"] != attrs.get("new_password_confirm"):
            raise serializers.ValidationError(
                {"new_password_confirm": "Новите пароли не съвпадат."}
            )
        validate_password(attrs["new_password"])
        return attrs


class PageSerializer(serializers.ModelSerializer):
    body = serializers.SerializerMethodField()
    seo = serializers.SerializerMethodField()

    class Meta:
        model = Page
        fields = ("id", "slug", "title", "body", "updated_at", "seo")

    def get_body(self, obj):
        return render_page_body(obj.body)

    def get_seo(self, obj):
        from seo.services import build_page_seo

        return build_page_seo(obj)


class ContactMessageSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    email = serializers.EmailField()
    phone = serializers.CharField(max_length=64, required=False, allow_blank=True)
    subject = serializers.CharField(max_length=255, required=False, allow_blank=True)
    message = serializers.CharField(max_length=5000)


class AddressSerializer(serializers.ModelSerializer):
    class Meta:
        model = Address
        fields = (
            "id",
            "label",
            "full_name",
            "phone",
            "city",
            "post_code",
            "address_line",
            "is_default",
            "is_company",
            "company_name",
            "company_eik",
            "company_vat_number",
            "company_address",
            "company_mol",
        )


class SpeedyOfficeSerializer(serializers.ModelSerializer):
    class Meta:
        model = SpeedyOffice
        fields = (
            "id",
            "external_id",
            "name",
            "city",
            "address",
            "phone",
            "latitude",
            "longitude",
        )


class PigeonExpressCitySerializer(serializers.Serializer):
    # Plain Serializer over dicts from PigeonExpressClient — no backing
    # model, this is a live proxy of their own API response shape.
    id = serializers.CharField()
    name = serializers.CharField()
    name_en = serializers.CharField(required=False, allow_blank=True)
    postal_code = serializers.CharField(required=False, allow_blank=True)
    municipality = serializers.CharField(required=False, allow_blank=True)
    district = serializers.CharField(required=False, allow_blank=True)


class PigeonExpressStreetSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()


class PigeonExpressOfficeSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    code = serializers.CharField(required=False, allow_blank=True)
    type = serializers.CharField()
    address = serializers.CharField(required=False, allow_blank=True)
    city_name = serializers.SerializerMethodField()
    postal_code = serializers.CharField(required=False, allow_blank=True)
    phone = serializers.CharField(required=False, allow_blank=True)

    latitude = serializers.SerializerMethodField()
    longitude = serializers.SerializerMethodField()

    def get_city_name(self, obj):
        city = obj.get("city") or {}
        return city.get("name", "")

    @staticmethod
    def _coordinates(obj):
        """Pigeon's office payload, for the checkout map. Accepts the usual
        spellings (top-level or under location/coordinates/geo) so a field
        rename on their side just hides the pin instead of breaking."""
        for source in (
            obj,
            obj.get("location") or {},
            obj.get("coordinates") or {},
            obj.get("geo") or {},
        ):
            if not isinstance(source, dict):
                continue
            lat = source.get("latitude", source.get("lat"))
            lng = source.get("longitude", source.get("lng", source.get("lon")))
            try:
                lat, lng = float(lat), float(lng)
            except (TypeError, ValueError):
                continue
            if lat and lng:
                return lat, lng
        return None, None

    def get_latitude(self, obj):
        return self._coordinates(obj)[0]

    def get_longitude(self, obj):
        return self._coordinates(obj)[1]


class BrandSerializer(serializers.ModelSerializer):
    class Meta:
        model = Brand
        fields = ("id", "external_id", "slug", "name", "logo_path")


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = (
            "id",
            "external_id",
            "slug",
            "name",
            "parent",
            "image_path",
            "sort_order",
        )


class CategoryDetailSerializer(CategorySerializer):
    """Adds `children` (this category's own subcategories) — only used for
    the single-category retrieve, never the paginated list, so listing all
    ~379 categories never pays a per-row extra query for a field nothing
    there needs (see CategoryViewSet.get_serializer_class)."""

    children = serializers.SerializerMethodField()
    seo = serializers.SerializerMethodField()

    class Meta(CategorySerializer.Meta):
        fields = CategorySerializer.Meta.fields + ("children", "seo")

    def get_children(self, obj):
        children = obj.children.filter(status=Category.STATUS_PUBLISHED).order_by(
            "sort_order", "name"
        )
        return CategorySerializer(children, many=True).data

    def get_seo(self, obj):
        from seo.services import build_category_seo

        return build_category_seo(obj)


class ProductImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductImage
        fields = ("id", "path", "alt_text", "sort_order", "thumbnail_path", "webp_path")


class ProductListSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(
        source="category.name", read_only=True, default=None
    )
    category_slug = serializers.SlugField(
        source="category.slug", read_only=True, default=None
    )
    brand_name = serializers.CharField(
        source="brand.name", read_only=True, default=None
    )
    primary_image = serializers.SerializerMethodField()
    admin_price = serializers.SerializerMethodField()
    promo_price_bgn = serializers.SerializerMethodField()
    is_favorited = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = (
            "id",
            "external_id",
            "item_number",
            "supplier_id",
            "slug",
            "name",
            "category",
            "category_name",
            "category_slug",
            "brand",
            "brand_name",
            "price_bgn",
            "price_eur",
            "old_price_bgn",
            "old_price_eur",
            "client_price",
            "admin_price",
            "currency",
            "availability",
            "primary_image",
            "promo_price_bgn",
            "is_favorited",
        )

    def get_is_favorited(self, obj):
        favorited_ids = self.context.get("favorite_product_ids")
        if favorited_ids is None:
            return False
        return obj.id in favorited_ids

    def get_admin_price(self, obj):
        # Reseller-only pricing — must never reach a non-admin response, even
        # though this serializer is otherwise shared with the public endpoints.
        # str() to match every other decimal field's serialized shape.
        if is_admin_user(self._viewer()) and obj.admin_price is not None:
            return str(obj.admin_price)
        return None

    def _viewer(self):
        # The client an admin is previewing the shop as, if any (see
        # api.views.get_pricing_user), else whoever is making the request.
        if "pricing_user" in self.context:
            return self.context["pricing_user"]
        request = self.context.get("request")
        return getattr(request, "user", None) if request else None

    def get_promo_price_bgn(self, obj):
        # `active_promotions`/`user_overrides`/`category_descendant_map` are
        # each computed once per request (not per-product) by the view and
        # passed through context — avoids an N+1 (or worse: N x M recursive
        # category-tree query) cost per row.
        promotions = self.context.get("active_promotions")
        overrides = self.context.get("user_overrides")
        category_descendant_map = self.context.get("category_descendant_map")
        result = get_effective_price(
            obj,
            self._viewer(),
            promotions if promotions is not None else [],
            overrides if overrides is not None else {},
            category_descendant_map,
        )
        if result is None or result.source == "base":
            return None
        return str(result.price)

    def get_primary_image(self, obj):
        # obj.images.all() reuses the prefetch_related("images") cache (already
        # ordered by ProductImage.Meta.ordering) instead of issuing a new query.
        images = list(obj.images.all())
        return images[0].path if images else None


class ProductDetailSerializer(ProductListSerializer):
    images = ProductImageSerializer(many=True, read_only=True)
    specifications = serializers.JSONField()
    seo = serializers.SerializerMethodField()

    class Meta(ProductListSerializer.Meta):
        fields = ProductListSerializer.Meta.fields + (
            "description",
            "short_description",
            "pack_quantity",
            "specifications",
            "images",
            "seo",
        )

    def get_seo(self, obj):
        from seo.services import build_product_seo

        return build_product_seo(obj)


class FavoriteSerializer(serializers.ModelSerializer):
    product = ProductListSerializer(read_only=True)
    product_id = serializers.PrimaryKeyRelatedField(
        source="product", queryset=Product.objects.all(), write_only=True
    )

    class Meta:
        model = Favorite
        fields = ("id", "product", "product_id", "created_at")


class AdminCustomerSerializer(serializers.Serializer):
    """Summary row for the admin customers table (spec #3) — counts only,
    not nested data, so the list endpoint stays one cheap query per metric
    instead of serializing every customer's full order/cart history."""

    id = serializers.IntegerField()
    username = serializers.CharField()
    email = serializers.EmailField()
    date_joined = serializers.DateTimeField()
    is_active = serializers.BooleanField()
    order_count = serializers.IntegerField()
    cart_item_count = serializers.IntegerField()
    promotion_count = serializers.IntegerField()
    price_override_count = serializers.IntegerField()
    activity_count = serializers.IntegerField()


class ProductViewSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.name", read_only=True)
    product_slug = serializers.CharField(source="product.slug", read_only=True)
    product_image = serializers.SerializerMethodField()
    category_name = serializers.CharField(
        source="category.name", read_only=True, default=None
    )
    price_bgn = serializers.SerializerMethodField()
    effective_price_bgn = serializers.SerializerMethodField()
    price_source = serializers.SerializerMethodField()
    product_number = serializers.SerializerMethodField()

    def get_product_image(self, obj):
        images = list(obj.product.images.all()[:1])
        return images[0].path if images else None

    def get_price_bgn(self, obj):
        base = get_base_price(obj.product)
        return str(base) if base is not None else None

    def _effective(self, obj):
        return get_effective_price(
            obj.product,
            self.context.get("pricing_user"),
            self.context.get("active_promotions"),
            self.context.get("user_overrides"),
            self.context.get("category_descendant_map"),
        )

    def get_effective_price_bgn(self, obj):
        result = self._effective(obj)
        return str(result.price) if result else None

    def get_price_source(self, obj):
        result = self._effective(obj)
        return result.label if result and result.source != "base" else None

    def get_product_number(self, obj):
        # Same code the admin cart tab shows (carts/services.py).
        return obj.product.supplier_id or str(obj.product.item_number or "")

    class Meta:
        model = ProductView
        fields = (
            "id",
            "product",
            "product_name",
            "product_number",
            "product_slug",
            "product_image",
            "category",
            "category_name",
            "view_count",
            "last_viewed_at",
            "price_bgn",
            "effective_price_bgn",
            "price_source",
        )


class AdminPriceOverrideSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.name", read_only=True)
    product_number = serializers.SerializerMethodField()
    username = serializers.CharField(source="user.username", read_only=True)

    def get_product_number(self, obj):
        # Same "one number everywhere" concept as elsewhere (supplier_id,
        # falling back to item_number) - lets the admin tell products with
        # similar names apart in this client's individual-prices list.
        return obj.product.supplier_id or (
            str(obj.product.item_number) if obj.product.item_number else None
        )

    def validate(self, attrs):
        # Same reseller-cost floor as a product-scoped promotion (see
        # PromotionSerializer.validate) - an individual price for one
        # client is still a discount, not a subsidy paid out of the
        # reseller's own margin, silently clamped rather than rejected so
        # the admin doesn't lose their place mid-edit.
        product = attrs.get("product", getattr(self.instance, "product", None))
        client_price = attrs.get(
            "client_price", getattr(self.instance, "client_price", None)
        )
        if (
            product is not None
            and client_price is not None
            and product.admin_price is not None
            and client_price < product.admin_price
        ):
            attrs["client_price"] = product.admin_price
        return attrs

    class Meta:
        model = AdminPriceOverride
        fields = (
            "id",
            "product",
            "product_name",
            "product_number",
            "user",
            "username",
            "client_price",
            "admin_price",
            "notes",
            "created_at",
        )


class ProductPricingSerializer(serializers.ModelSerializer):
    class Meta:
        model = Product
        fields = (
            "id",
            "external_id",
            "name",
            "client_price",
            "admin_price",
            "price_bgn",
            "price_eur",
        )


class AdminProductWriteSerializer(serializers.ModelSerializer):
    """Create/update for the admin product management page.

    `external_id`/`slug` are auto-generated when omitted — admin-created
    products have no legacy HTTrack id to reuse, unlike imported ones.
    """

    external_id = serializers.CharField(required=False)
    slug = serializers.SlugField(required=False)

    class Meta:
        model = Product
        fields = (
            "id",
            "external_id",
            "item_number",
            "slug",
            "name",
            "description",
            "short_description",
            "brand",
            "category",
            "price_bgn",
            "price_eur",
            "old_price_bgn",
            "old_price_eur",
            "client_price",
            "admin_price",
            "currency",
            "availability",
            "pack_quantity",
            "specifications",
            "status",
        )
        read_only_fields = ("id", "item_number")

    def validate(self, attrs):
        name = attrs.get("name") or getattr(self.instance, "name", "")
        if not attrs.get("slug"):
            # allow_unicode=True — Bulgarian product names are the norm here
            # (see CLAUDE.md: never translate/transliterate), and a plain
            # ASCII-only slugify() silently collapses every Cyrillic name to
            # "" (falling back to the generic "product").
            attrs["slug"] = self._unique_slug(
                slugify(name, allow_unicode=True) or "product"
            )
        if not attrs.get("external_id") and self.instance is None:
            attrs["external_id"] = f"manual-{uuid.uuid4().hex[:12]}"
        return attrs

    def create(self, validated_data):
        validated_data["item_number"] = next_item_number()
        return super().create(validated_data)

    def _unique_slug(self, base: str) -> str:
        slug = base
        suffix = 1
        qs = Product.objects.all()
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        while qs.filter(slug=slug).exists():
            suffix += 1
            slug = f"{base}-{suffix}"
        return slug


class OrderItemSerializer(serializers.ModelSerializer):
    product_image = serializers.SerializerMethodField()
    product_slug = serializers.CharField(
        source="product.slug", read_only=True, default=None
    )
    profit_bgn = serializers.SerializerMethodField()
    product_number = serializers.SerializerMethodField()

    class Meta:
        model = OrderItem
        fields = (
            "id",
            "product",
            "product_name",
            "product_number",
            "product_external_id",
            "product_sku",
            "product_slug",
            "product_image",
            "quantity",
            "original_unit_price",
            "unit_price",
            "line_total",
            "discount_label",
            "profit_bgn",
        )

    def get_product_number(self, obj):
        """The "№" the site shows for this product today (supplier id, else
        the shop's own item number) - what the quick order table looks
        products up by, so "Поръчай отново" can refill it from an order.
        Empty when the product no longer exists."""
        product = obj.product
        if product is None:
            return ""
        return product.supplier_id or (
            str(product.item_number) if product.item_number else ""
        )

    def get_profit_bgn(self, obj):
        # Reseller-cost-derived — admin-eyes-only, same gating as
        # ProductListSerializer.get_admin_price.
        request = self.context.get("request")
        if request and is_admin_user(request.user) and obj.profit_bgn is not None:
            return str(obj.profit_bgn)
        return None

    def get_product_image(self, obj):
        # `product` is nullable (SET_NULL if hard-deleted) — a historical
        # order must still render even if the product it once pointed to is
        # gone. Not a price/name fact, so showing the *current* image (if
        # the product still exists) is fine — unlike money fields, this
        # isn't something that needs a frozen-at-order-time snapshot.
        if obj.product_id is None:
            return None
        images = list(obj.product.images.all()[:1])
        return images[0].path if images else None


class OrderItemCreateSerializer(serializers.Serializer):
    product_id = serializers.UUIDField(required=False)
    product_external_id = serializers.CharField(required=False, allow_blank=True)
    quantity = serializers.IntegerField(min_value=1, default=1)


class OrderCreateSerializer(serializers.Serializer):
    customer_email = serializers.EmailField()
    customer_name = serializers.CharField(required=False, allow_blank=True, default="")
    customer_phone = serializers.CharField(required=False, allow_blank=True, default="")
    notes = serializers.CharField(required=False, allow_blank=True, default="")
    items = OrderItemCreateSerializer(many=True)

    address_id = serializers.UUIDField(required=False, allow_null=True)
    shipping_method = serializers.ChoiceField(
        choices=Order.SHIPPING_METHOD_CHOICES,
        required=False,
        allow_blank=True,
        default="",
    )
    delivery_address_line = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    # Still accepted (the checkout sends it) but ignored: every order is
    # charged VAT server-side, so a client can't drop it (see create_order).
    prices_include_vat = serializers.BooleanField(required=False)
    delivery_city = serializers.CharField(required=False, allow_blank=True, default="")
    delivery_post_code = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    speedy_office_id = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    # Names are display snapshots from the frontend's own search results
    # (Speedy has no cheap by-id lookup); the ids are what Speedy receives.
    speedy_site_id = serializers.CharField(required=False, allow_blank=True, default="")
    speedy_site_name = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    speedy_street_id = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    speedy_street_name = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    speedy_street_number = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    speedy_additional_info = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    pigeon_express_city_id = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    pigeon_express_street_id = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    # No "get street by id" endpoint exists on Pigeon Express's API (only a
    # per-city search list) — unlike city_name/office_name below, this can't
    # be resolved server-side, so it's taken as given from the frontend's
    # own search result (a display snapshot only; street_id is what's
    # actually sent to Pigeon Express for pricing/shipment creation).
    pigeon_express_street_name = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    pigeon_express_street_number = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    pigeon_express_additional_info = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    pigeon_express_office_id = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    payment_method = serializers.ChoiceField(
        choices=Order.PAYMENT_METHOD_CHOICES, default=Order.PAYMENT_CASH_ON_DELIVERY
    )
    coupon_code = serializers.CharField(required=False, allow_blank=True, default="")

    is_company_order = serializers.BooleanField(required=False, default=False)
    company_name = serializers.CharField(required=False, allow_blank=True, default="")
    company_eik = serializers.CharField(required=False, allow_blank=True, default="")
    company_vat_number = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    company_address = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    company_mol = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        method = attrs.get("shipping_method")
        if method == Order.SHIPPING_SPEEDY_ADDRESS:
            # BRoffice delivery is shipped by hand from a single free-text
            # address box, so the city is optional (it's typed inside the
            # address itself).
            if not attrs.get("delivery_address_line"):
                raise serializers.ValidationError(
                    "delivery_address_line is required for speedy_address"
                )
        elif method == Order.SHIPPING_SPEEDY_OFFICE:
            office_id = attrs.get("speedy_office_id")
            if not office_id:
                raise serializers.ValidationError(
                    "speedy_office_id is required for speedy_office"
                )
            if not get_speedy_client().get_office(office_id):
                raise serializers.ValidationError("Unknown speedy_office_id")
        elif method == Order.SHIPPING_SPEEDY_COURIER_ADDRESS:
            if not attrs.get("speedy_site_id"):
                raise serializers.ValidationError(
                    "speedy_site_id is required for speedy_courier_address"
                )
            if (
                not attrs.get("speedy_street_id")
                and len(attrs.get("speedy_additional_info") or "") < 3
            ):
                raise serializers.ValidationError(
                    "speedy_street_id or speedy_additional_info (min 3 chars) "
                    "is required for speedy_courier_address"
                )
        elif method == Order.SHIPPING_PIGEON_EXPRESS_ADDRESS:
            if not attrs.get("pigeon_express_city_id"):
                raise serializers.ValidationError(
                    "pigeon_express_city_id is required for pigeon_express_address"
                )
            if (
                not attrs.get("pigeon_express_street_id")
                and len(attrs.get("pigeon_express_additional_info") or "") < 3
            ):
                raise serializers.ValidationError(
                    "pigeon_express_street_id or pigeon_express_additional_info "
                    "(min 3 chars) is required for pigeon_express_address"
                )
        elif method in (
            Order.SHIPPING_PIGEON_EXPRESS_OFFICE,
            Order.SHIPPING_PIGEON_EXPRESS_LOCKER,
        ):
            office_id = attrs.get("pigeon_express_office_id")
            if not office_id:
                raise serializers.ValidationError(
                    "pigeon_express_office_id is required for "
                    "pigeon_express_office/pigeon_express_locker"
                )
            try:
                office = get_pigeon_express_client().get_office(office_id)
            except PigeonExpressAPIError as exc:
                raise serializers.ValidationError(f"Pigeon Express: {exc.message}")
            if not office:
                raise serializers.ValidationError("Unknown pigeon_express_office_id")
        if attrs.get("is_company_order") and (
            not attrs.get("company_name") or not attrs.get("company_eik")
        ):
            raise serializers.ValidationError(
                "company_name and company_eik are required for a company order"
            )
        return attrs


class InvoiceSerializer(serializers.ModelSerializer):
    # The PDF sits in private storage (no public URL), so this points at the
    # view that checks who is asking; admins get their own (profit) variant.
    pdf_file = serializers.SerializerMethodField()

    def get_pdf_file(self, obj):
        request = self.context.get("request")
        admin = request is not None and is_admin_user(request.user)
        name = "admin-order-invoice" if admin else "my-order-invoice"
        return reverse(name, kwargs={"number": obj.order.number})

    class Meta:
        model = Invoice
        fields = ("id", "number", "issued_at", "pdf_file")


class OrderSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    invoice = InvoiceSerializer(read_only=True)
    # `customer_name`/`customer_email` are whatever was typed at checkout
    # (guest or logged-in) — this is separately "was this a registered
    # account, and which one," so admin can tell which real customer placed
    # a guest-looking order and jump to their customer page.
    user = serializers.IntegerField(source="user_id", read_only=True)
    username = serializers.SerializerMethodField()
    total_profit_bgn = serializers.SerializerMethodField()
    pigeon_express_suggested_weight_kg = serializers.SerializerMethodField()
    # Labels sit in private storage: admins get the download endpoint,
    # everyone else nothing (there is no customer label endpoint).
    speedy_label_pdf = serializers.SerializerMethodField()
    pigeon_express_label_pdf = serializers.SerializerMethodField()

    def _admin_label_url(self, obj, label, url_name):
        request = self.context.get("request")
        if label and request is not None and is_admin_user(request.user):
            return reverse(url_name, kwargs={"number": obj.number})
        return None

    def get_speedy_label_pdf(self, obj):
        return self._admin_label_url(
            obj, obj.speedy_label_pdf, "admin-order-speedy-label"
        )

    def get_pigeon_express_label_pdf(self, obj):
        return self._admin_label_url(
            obj, obj.pigeon_express_label_pdf, "admin-order-pigeon-express-label"
        )

    def get_username(self, obj):
        return obj.user.username if obj.user_id else None

    def get_pigeon_express_suggested_weight_kg(self, obj):
        # Best-effort hint only (see estimate_pigeon_express_weight_kg) — an
        # admin still reviews/corrects it via pigeon_express_package before
        # a real shipment is created, never trusted automatically.
        weight = estimate_pigeon_express_weight_kg(obj)
        return str(weight) if weight is not None else None

    def get_total_profit_bgn(self, obj):
        # Reseller-cost-derived — admin-eyes-only, same gating as
        # ProductListSerializer.get_admin_price.
        request = self.context.get("request")
        if request and is_admin_user(request.user) and obj.total_profit_bgn is not None:
            return str(obj.total_profit_bgn)
        return None

    class Meta:
        model = Order
        fields = (
            "id",
            "number",
            "user",
            "username",
            "customer_email",
            "customer_name",
            "customer_phone",
            "is_company_order",
            "company_name",
            "company_eik",
            "company_vat_number",
            "company_address",
            "company_mol",
            "status",
            "shipping_method",
            "payment_method",
            "delivery_address_line",
            "delivery_city",
            "delivery_post_code",
            "speedy_office_id",
            "speedy_office_name",
            "speedy_site_id",
            "speedy_site_name",
            "speedy_street_id",
            "speedy_street_name",
            "speedy_street_number",
            "speedy_additional_info",
            "speedy_waybill_number",
            "speedy_label_pdf",
            "pigeon_express_city_id",
            "pigeon_express_city_name",
            "pigeon_express_street_id",
            "pigeon_express_street_name",
            "pigeon_express_street_number",
            "pigeon_express_additional_info",
            "pigeon_express_office_id",
            "pigeon_express_office_name",
            "pigeon_express_reference_number",
            "pigeon_express_status",
            "pigeon_express_status_code",
            "pigeon_express_expected_delivery_at",
            "pigeon_express_delivered_at",
            "pigeon_express_tracking",
            "pigeon_express_tracking_updated_at",
            "pigeon_express_label_pdf",
            "pigeon_express_package_weight_kg",
            "pigeon_express_package_length_cm",
            "pigeon_express_package_width_cm",
            "pigeon_express_package_height_cm",
            "pigeon_express_suggested_weight_kg",
            "shipping_cost_bgn",
            "subtotal_bgn",
            "coupon_code",
            "coupon_discount_bgn",
            "vat_rate_percent",
            "vat_amount_bgn",
            "total_bgn",
            "notes",
            "reject_reason",
            "items",
            "invoice",
            "total_profit_bgn",
            "created_at",
        )


class OrderNotificationSerializer(serializers.ModelSerializer):
    order = OrderSerializer(read_only=True)

    class Meta:
        model = OrderNotification
        fields = ("id", "order", "is_read", "message", "created_at")


HOTSPOT_LIMIT = 20


class HeroBannerSerializer(serializers.ModelSerializer):
    """Home-page hero banner. The image itself is uploaded separately (see
    AdminHeroBannerViewSet.create); title, hotspots and is_active are
    editable here."""

    class Meta:
        model = HeroBanner
        fields = (
            "id",
            "title",
            "image_path",
            "width",
            "height",
            "hotspots",
            "is_active",
            "created_at",
        )
        read_only_fields = ("image_path", "width", "height", "created_at")

    def validate_hotspots(self, value):
        """Each clickable area: left/top/width/height in percent of the image
        (inside 0-100), a link that is a site path ("/promotions") or a full
        http(s) URL, and a short label. Anything else is refused rather than
        stored, since the storefront renders these as real links."""
        if not isinstance(value, list):
            raise serializers.ValidationError("Трябва да е списък.")
        if len(value) > HOTSPOT_LIMIT:
            raise serializers.ValidationError(
                f"Най-много {HOTSPOT_LIMIT} бутона на банер."
            )
        cleaned = []
        for index, spot in enumerate(value, start=1):
            if not isinstance(spot, dict):
                raise serializers.ValidationError(f"Бутон {index}: невалиден.")
            try:
                box = {
                    key: round(float(spot.get(key)), 2)
                    for key in ("left", "top", "width", "height")
                }
            except (TypeError, ValueError):
                raise serializers.ValidationError(
                    f"Бутон {index}: невалидни размери."
                ) from None
            if (
                box["left"] < 0
                or box["top"] < 0
                or box["width"] <= 0
                or box["height"] <= 0
                or box["left"] + box["width"] > 100.01
                or box["top"] + box["height"] > 100.01
            ):
                raise serializers.ValidationError(
                    f"Бутон {index}: излиза извън картинката."
                )
            url = str(spot.get("url") or "").strip()
            if not (
                (url.startswith("/") and not url.startswith("//"))
                or url.startswith(("https://", "http://"))
            ):
                raise serializers.ValidationError(
                    f"Бутон {index}: връзката трябва да започва с / или https://"
                )
            label = str(spot.get("label") or "").strip()[:120]
            if not label:
                raise serializers.ValidationError(
                    f"Бутон {index}: напишете какво пише на бутона."
                )
            cleaned.append({**box, "url": url[:500], "label": label})
        return cleaned


class PromotionSerializer(serializers.ModelSerializer):
    # Display-only convenience for the admin list (which client, product, or
    # category, if any) — the plain `user`/`product`/`category` fields above
    # stay the writable ids.
    username = serializers.CharField(
        source="user.username", read_only=True, default=None
    )
    product_name = serializers.CharField(
        source="product.name", read_only=True, default=None
    )
    product_number = serializers.SerializerMethodField()
    category_name = serializers.CharField(
        source="category.name", read_only=True, default=None
    )
    brand_name = serializers.CharField(
        source="brand.name", read_only=True, default=None
    )

    def get_product_number(self, obj):
        # Same "one number everywhere" concept as product cards/cart/orders
        # (supplier_id for API-synced products, item_number as a fallback
        # for manually-added ones) - lets the admin tell products with
        # similar names apart in the client's promotions list.
        if not obj.product_id:
            return None
        return obj.product.supplier_id or (
            str(obj.product.item_number) if obj.product.item_number else None
        )

    def validate(self, attrs):
        # Product-scoped promos never get discounted below that product's
        # own reseller/cost price - silently clamped (not rejected) so the
        # admin doesn't lose their place mid-edit, and the stored value
        # itself reflects what's actually applied ("set to 80% but that's
        # below cost, so it's really 62%"), not just a value that gets
        # capped invisibly at checkout time. Category/global promos can't
        # be clamped this way (one % covers many products with different
        # costs) - those are protected at price-resolution time instead,
        # see pricing.services.compute_promo_price.
        scope = attrs.get("scope", getattr(self.instance, "scope", None))
        product = attrs.get("product", getattr(self.instance, "product", None))
        discount_type = attrs.get(
            "discount_type", getattr(self.instance, "discount_type", None)
        )
        value = attrs.get("value", getattr(self.instance, "value", None))
        brand = attrs.get("brand", getattr(self.instance, "brand", None))
        if scope == Promotion.SCOPE_BRAND and brand is None:
            raise serializers.ValidationError({"brand": "Изберете марка."})
        if discount_type == Promotion.TYPE_COST_PLUS:
            # A markup on cost can't go below cost, so nothing to clamp;
            # only a negative markup makes no sense.
            if value is not None and value < 0:
                raise serializers.ValidationError(
                    {"value": "Надценката не може да е отрицателна."}
                )
            return attrs
        if (
            scope == Promotion.SCOPE_PRODUCT
            and product is not None
            and value is not None
            and product.admin_price is not None
        ):
            admin_price = product.admin_price
            if discount_type == Promotion.TYPE_FLAT:
                if value < admin_price:
                    attrs["value"] = admin_price
            elif discount_type == Promotion.TYPE_PERCENT:
                base_price = get_base_price(product)
                if base_price and base_price > 0:
                    max_percent = max(
                        Decimal(0),
                        (Decimal(1) - admin_price / base_price) * Decimal(100),
                    )
                    if value > max_percent:
                        attrs["value"] = max_percent.quantize(
                            Decimal("0.01"), rounding=ROUND_DOWN
                        )
        return attrs

    class Meta:
        model = Promotion
        fields = (
            "id",
            "name",
            "discount_type",
            "value",
            "scope",
            "user",
            "username",
            "product",
            "product_name",
            "product_number",
            "category",
            "category_name",
            "brand",
            "brand_name",
            "active",
            "starts_at",
            "ends_at",
            "status",
            "max_quantity",
        )


class CouponSerializer(serializers.ModelSerializer):
    username = serializers.CharField(
        source="user.username", read_only=True, default=None
    )
    redeemed_by_username = serializers.CharField(
        source="redeemed_by.username", read_only=True, default=None
    )
    redeemed_order_number = serializers.CharField(
        source="redeemed_order.number", read_only=True, default=None
    )
    is_redeemed = serializers.BooleanField(read_only=True)

    class Meta:
        model = Coupon
        fields = (
            "id",
            "code",
            "discount_type",
            "value",
            "min_order_amount",
            "user",
            "username",
            "active",
            "is_redeemed",
            "redeemed_at",
            "redeemed_by_username",
            "redeemed_order_number",
            "created_at",
        )
        read_only_fields = (
            "id",
            "is_redeemed",
            "redeemed_at",
            "redeemed_by_username",
            "redeemed_order_number",
            "created_at",
        )


class MenuItemSerializer(serializers.ModelSerializer):
    children = serializers.SerializerMethodField()

    class Meta:
        model = MenuItem
        fields = ("id", "label", "url", "category", "sort_order", "children")

    def get_children(self, obj):
        qs = obj.children.all()
        return MenuItemSerializer(qs, many=True).data


class MenuSerializer(serializers.ModelSerializer):
    items = serializers.SerializerMethodField()

    class Meta:
        model = Menu
        fields = ("id", "name", "location", "items")

    def get_items(self, obj):
        roots = obj.items.filter(parent__isnull=True)
        return MenuItemSerializer(roots, many=True).data
