import { useBrands } from '../../api/brands'
import { AdminCategoryPicker } from './AdminCategoryPicker'

/** Brand dropdown for brand-scoped promotions, A-Z. All brands come back
 * in one page (LargePageNumberPagination), so nothing is cut off. */
export function AdminBrandSelect({
  value,
  onChange,
  className = '',
}: {
  value: string
  onChange: (brandId: string) => void
  className?: string
}) {
  const { data: brands } = useBrands()
  return (
    <select
      required
      value={value}
      onChange={(event) => onChange(event.target.value)}
      aria-label="Марка"
      className={`rounded-ui border border-slate-300 px-3 py-2 ${className}`}
    >
      <option value="">Изберете марка…</option>
      {[...(brands?.results ?? [])]
        .sort((a, b) => a.name.localeCompare(b.name, 'bg'))
        .map((brand) => (
          <option key={brand.id} value={brand.id}>
            {brand.name}
          </option>
        ))}
    </select>
  )
}

/** Optional category limit for a brand promotion: that brand only in this
 * category and its subcategories. Empty = the whole brand. */
export function BrandCategoryLimit({
  value,
  onChange,
}: {
  value: string
  onChange: (categoryId: string) => void
}) {
  return (
    <div>
      <p className="mb-1 text-xs text-slate-500">
        Само в категория (по избор, вкл. подкатегориите) - празно = цялата марка
      </p>
      <AdminCategoryPicker value={value} onChange={onChange} />
      {value && (
        <button
          type="button"
          onClick={() => onChange('')}
          className="mt-1 text-xs text-primary hover:underline"
        >
          ✕ цялата марка
        </button>
      )}
    </div>
  )
}
