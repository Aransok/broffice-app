import { useBrands } from '../../api/brands'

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
