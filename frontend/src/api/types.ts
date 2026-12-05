export interface SeoData {
  title: string
  description: string
  keywords: string
  canonical: string
  robots: string
  open_graph: Record<string, string>
  /** A single object (possibly with @graph) or a list of objects. */
  json_ld: Record<string, unknown> | Record<string, unknown>[]
}

export interface Paginated<T> {
  count: number
  next: string | null
  previous: string | null
  results: T[]
}

export interface Brand {
  id: string
  external_id: string
  slug: string
  name: string
  logo_path: string
}

export interface Category {
  id: string
  external_id: string
  slug: string
  name: string
  parent: string | null
  image_path: string
  sort_order: number
  /** Only present on the single-category fetch (CategoryDetailSerializer),
   * never the paginated list — this category's own direct subcategories. */
  children?: Category[]
  /** Only present on the single-category fetch, same as `children`. */
  seo?: SeoData
}

export interface ProductImage {
  id: string
  path: string
  alt_text: string
  sort_order: number
  thumbnail_path: string
  webp_path: string
}

export interface ProductListItem {
  id: string
  external_id: string
  item_number: number | null
  /** The supplier's own numeric product id (blank for legacy/manually-added
   * products never synced from the supplier catalog). */
  supplier_id: string
  slug: string
  name: string
  category: string | null
  category_name: string | null
  category_slug: string | null
  brand: string | null
  brand_name: string | null
  price_bgn: string | null
  price_eur: string | null
  old_price_bgn: string | null
  old_price_eur: string | null
  client_price: string | null
  admin_price: string | null
  promo_price_bgn: string | null
  currency: string
  availability: string
  primary_image: string | null
  is_favorited: boolean
}

export interface ProductDetail extends ProductListItem {
  description: string
  short_description: string
  pack_quantity: number | null
  specifications: Record<string, unknown>
  images: ProductImage[]
  seo: SeoData
}

export interface MenuItem {
  id: string
  label: string
  url: string
  category: string | null
  sort_order: number
  children: MenuItem[]
}

export interface Menu {
  id: string
  name: string
  location: string
  items: MenuItem[]
}

export interface SearchFacet {
  slug: string
  name: string
  count: number
}

export interface SearchResponse {
  results: ProductListItem[]
  query: string
  /** All matches after filters (results is one page of 24). */
  count?: number
  page?: number
  page_size?: number
  /** Brands / categories among the matches, for the filter sidebar. */
  brands?: SearchFacet[]
  categories?: SearchFacet[]
}

export interface Address {
  id: string
  label: string
  full_name: string
  phone: string
  city: string
  post_code: string
  address_line: string
  is_default: boolean
  is_company: boolean
  company_name: string
  company_eik: string
  company_vat_number: string
  company_address: string
  company_mol: string
}

export interface SpeedyCity {
  id: string
  name: string
  label: string
}

export interface SpeedyStreet {
  id: string
  name: string
}

export interface SpeedyOffice {
  id: string
  external_id: string
  name: string
  city: string
  address: string
  phone: string
  /** For the checkout office map; null when the courier gave none. */
  latitude: number | null
  longitude: number | null
}

export interface PigeonExpressCity {
  id: string
  name: string
  postal_code: string
}

export interface PigeonExpressStreet {
  id: string
  name: string
}

export interface PigeonExpressTrackingEvent {
  status: string
  status_code: string
  created_at: string
}

export interface PigeonExpressOffice {
  id: string
  name: string
  type: 'office' | 'locker'
  address: string
  city_name: string
  postal_code: string
  latitude: number | null
  longitude: number | null
}

export type ShippingMethod =
  | 'speedy_address'
  | 'speedy_office'
  | 'speedy_courier_address'
  | 'pigeon_express_address'
  | 'pigeon_express_office'
  | 'pigeon_express_locker'
export type PaymentMethod = 'cash_on_delivery' | 'bank_transfer'

export interface OrderItemDto {
  id: string
  product: string | null
  product_name: string
  /** The № the site shows for the product today; '' if it's gone. */
  product_number: string
  product_external_id: string
  product_sku: string
  product_slug: string | null
  product_image: string | null
  quantity: number
  original_unit_price: string | null
  unit_price: string
  line_total: string
  discount_label: string
  /** Admin-only — reseller cost snapshot vs. unit_price, null for
   * non-admins and for orders/products with no recorded cost. */
  profit_bgn: string | null
}

export interface Invoice {
  id: string
  number: string
  issued_at: string
  pdf_file: string | null
}

export interface Order {
  id: string
  number: string
  /** The registered account that placed this order, if any — distinct from
   * `customer_name`/`customer_email` below, which are whatever was typed at
   * checkout (guest or logged-in) and never change even if the account's
   * profile does later. Null for guest checkouts. */
  user: number | null
  username: string | null
  customer_email: string
  customer_name: string
  customer_phone: string
  is_company_order: boolean
  company_name: string
  company_eik: string
  company_vat_number: string
  company_address: string
  company_mol: string
  status: 'pending' | 'confirmed' | 'rejected'
  shipping_method: ShippingMethod | ''
  payment_method: PaymentMethod
  delivery_address_line: string
  delivery_city: string
  delivery_post_code: string
  speedy_office_id: string
  speedy_office_name: string
  speedy_site_id: string
  speedy_site_name: string
  speedy_street_id: string
  speedy_street_name: string
  speedy_street_number: string
  speedy_additional_info: string
  speedy_waybill_number: string
  speedy_label_pdf: string | null
  pigeon_express_city_id: string
  pigeon_express_city_name: string
  pigeon_express_street_id: string
  pigeon_express_street_name: string
  pigeon_express_street_number: string
  pigeon_express_additional_info: string
  pigeon_express_office_id: string
  pigeon_express_office_name: string
  pigeon_express_reference_number: string
  /** Latest status from Pigeon Express (Bulgarian), refreshed hourly. */
  pigeon_express_status: string
  pigeon_express_status_code: string
  pigeon_express_expected_delivery_at: string | null
  pigeon_express_delivered_at: string | null
  pigeon_express_tracking: PigeonExpressTrackingEvent[]
  pigeon_express_tracking_updated_at: string | null
  pigeon_express_label_pdf: string | null
  pigeon_express_package_weight_kg: string | null
  pigeon_express_package_length_cm: string | null
  pigeon_express_package_width_cm: string | null
  pigeon_express_package_height_cm: string | null
  /** Best-effort estimate from product specs — a hint to pre-fill the
   * package weight admin edit form with, never used automatically. */
  pigeon_express_suggested_weight_kg: string | null
  shipping_cost_bgn: string
  subtotal_bgn: string
  coupon_code: string
  coupon_discount_bgn: string
  vat_rate_percent: string
  vat_amount_bgn: string
  total_bgn: string
  notes: string
  reject_reason: string
  items: OrderItemDto[]
  invoice: Invoice | null
  /** Admin-only — null for non-admins and for orders with no recorded cost
   * on any line (e.g. placed before cost tracking existed). */
  total_profit_bgn: string | null
  created_at: string
}

export interface OrderCreatePayload {
  customer_email: string
  customer_name?: string
  customer_phone?: string
  notes?: string
  items: { product_id: string; quantity: number }[]
  address_id?: string
  shipping_method?: ShippingMethod | ''
  delivery_address_line?: string
  delivery_city?: string
  delivery_post_code?: string
  speedy_office_id?: string
  speedy_site_id?: string
  speedy_site_name?: string
  speedy_street_id?: string
  speedy_street_name?: string
  speedy_street_number?: string
  speedy_additional_info?: string
  pigeon_express_city_id?: string
  pigeon_express_street_id?: string
  pigeon_express_street_name?: string
  pigeon_express_street_number?: string
  pigeon_express_additional_info?: string
  pigeon_express_office_id?: string
  payment_method?: PaymentMethod
  coupon_code?: string
  is_company_order?: boolean
  company_name?: string
  company_eik?: string
  company_vat_number?: string
  company_address?: string
  company_mol?: string
  /** The "Цени без ДДС"/"Цени с ДДС" choice at checkout — false orders the
   * products without VAT. Shipping is charged as quoted either way. */
  prices_include_vat?: boolean
}
