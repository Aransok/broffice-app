import { Link } from 'react-router-dom'
import { useBrands } from '../../api/brands'
import { useActiveHeroBanner } from '../../api/heroBanners'
import { useProducts } from '../../api/products'
import type { ProductListItem } from '../../api/types'
import { useAuth } from '../../context/AuthContext'
import { useTheme } from '../../context/ThemeContext'
import { Aurora } from '../bold/Aurora'
import { Reveal } from '../bold/motion'
import { ProductCard } from '../product/ProductCard'
import { HeroBanner } from './HeroBanner'
import { QuickOrderTable } from './QuickOrderTable'

/** Top of the home page in the "BRoffice Bold" design: an aurora hero
 * next to the quick order table, a brand marquee and this week's
 * promotions as a snap carousel. (The hero's floating promo card, the
 * category tiles, the numbers band and the trust strip were taken out at
 * the client's request.) Only rendered when that design is active (see HomePage). */
export function BoldHomeIntro() {
  const { isEnabled } = useTheme()
  return (
    <div className="mb-14 flex flex-col gap-14">
      <Hero />
      {isEnabled('brand_marquee') && <BrandMarquee />}
      {isEnabled('promo_carousel') && <PromoCarousel />}
    </div>
  )
}

function Hero() {
  const { user } = useAuth()
  const { isEnabled } = useTheme()
  const quickOrder = isEnabled('quick_order')
  // A banner switched on in the admin ("Банери") replaces the default hero.
  const { data: banner, isLoading: bannerLoading } = useActiveHeroBanner()
  const span = quickOrder ? 'lg:col-span-7' : 'lg:col-span-12'
  return (
    <section className="grid gap-5 lg:grid-cols-12">
      {bannerLoading ? (
        // Placeholder of the banner's shape, so the default hero doesn't
        // flash before the banner arrives.
        <div
          aria-hidden="true"
          className={`aspect-[16/9] self-center rounded-[32px] bg-slate-100 ${span}`}
        />
      ) : banner ? (
        <HeroBanner banner={banner} className={`self-center ${span}`} />
      ) : (
        <div
          className={`relative isolate flex min-h-[520px] flex-col justify-between gap-10 overflow-hidden rounded-[32px] bg-[image:var(--bold-hero-bg)] p-7 text-[var(--bold-hero-text)] sm:p-10 ${
            quickOrder ? 'lg:col-span-7' : 'lg:col-span-12'
          }`}
        >
          <Aurora />
          <div
            aria-hidden="true"
            className="absolute inset-0 -z-0 opacity-[0.07]"
            style={{
              backgroundImage:
                'linear-gradient(var(--bold-hero-grid) 1px, transparent 1px), linear-gradient(90deg, var(--bold-hero-grid) 1px, transparent 1px)',
              backgroundSize: '48px 48px',
              maskImage: 'radial-gradient(ellipse at 30% 40%, black, transparent 70%)',
            }}
          />
          <div className="relative flex items-center gap-3 text-[11px] font-bold uppercase tracking-[0.22em] text-[var(--bold-hero-muted)]">
            <span className="relative flex h-2.5 w-2.5">
              <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-[var(--color-buy)] opacity-75" />
              <span className="relative inline-flex h-2.5 w-2.5 rounded-full bg-[var(--color-buy)]" />
            </span>
            Офис консумативи · доставка в цяла България
          </div>
          <div className="relative flex flex-col gap-6">
            <h1 className="display text-[2.8rem] leading-[0.92] sm:text-6xl lg:text-[5.2rem]">
              <span className="bold-word block" style={{ animationDelay: '0ms' }}>
                Офисът.
              </span>
              <span
                className="bold-word block text-[var(--bold-hero-accent)]"
                style={{ animationDelay: '140ms' }}
              >
                Зареден.
              </span>
            </h1>
            <p
              className="bold-word max-w-lg text-base leading-relaxed text-[var(--bold-hero-muted)] sm:text-lg"
              style={{ animationDelay: '280ms' }}
            >
              Хартия, тонери, канцеларски материали и техника на фирмени цени. Търси по номер, име
              или марка и поръчай за минута.
            </p>
          </div>
          <div
            className="bold-word relative flex flex-wrap gap-3"
            style={{ animationDelay: '400ms' }}
          >
            <Link
              to="/promotions"
              className="bold-shine rounded-full bg-[var(--color-buy)] px-6 py-3.5 font-extrabold text-[var(--color-buy-ink)] transition hover:brightness-105"
            >
              Промоции
            </Link>
            <Link
              to={user ? '/account/orders' : '/register'}
              className="rounded-full border border-current/30 bg-current/5 px-6 py-3.5 font-bold backdrop-blur transition hover:bg-current/10"
            >
              {user ? 'Моите поръчки' : 'Фирмен акаунт'}
            </Link>
          </div>
        </div>
      )}

      {quickOrder && (
        <Reveal delay={120} className="lg:col-span-5">
          <div className="flex h-full flex-col gap-4 rounded-[32px] border-[1.5px] border-[var(--bold-line)] bg-surface p-6 shadow-[6px_6px_0_var(--bold-shadow)] sm:p-7">
            <div className="flex items-start justify-between gap-3">
              <div>
                <h2 className="display text-xl text-slate-900">Бърза поръчка</h2>
                <p className="mt-1 text-sm text-slate-500">
                  Номер и брой, като в Excel. Продуктът се показва веднага, преди да го добавиш.
                </p>
              </div>
              <span className="grid h-11 w-11 shrink-0 place-items-center rounded-full bg-[var(--color-buy)] text-[var(--color-buy-ink)]">
                <svg
                  width="22"
                  height="22"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.2"
                  aria-hidden="true"
                >
                  <path d="M13 2 4 14h7l-1 8 9-12h-7z" />
                </svg>
              </span>
            </div>
            <QuickOrderTable />
          </div>
        </Reveal>
      )}
    </section>
  )
}

function BrandMarquee() {
  const { data } = useBrands()
  const brands = (data?.results ?? []).filter((b) => b.name).slice(0, 30)
  if (brands.length < 4) return null
  const row = [...brands, ...brands]
  return (
    <section aria-label="Марки" className="relative -mx-4 overflow-hidden py-2">
      <div className="pointer-events-none absolute inset-y-0 left-0 z-10 w-24 bg-gradient-to-r from-[var(--color-paper)] to-transparent" />
      <div className="pointer-events-none absolute inset-y-0 right-0 z-10 w-24 bg-gradient-to-l from-[var(--color-paper)] to-transparent" />
      <div className="bold-marquee flex w-max gap-4 whitespace-nowrap px-4">
        {row.map((brand, index) => (
          <Link
            key={`${brand.id}-${index}`}
            to={`/search?q=${encodeURIComponent(brand.name)}`}
            className="display rounded-full border-[1.5px] border-[var(--bold-line)]/20 bg-surface px-5 py-2 text-xs uppercase tracking-[0.16em] text-slate-700 transition hover:border-[var(--bold-line)] hover:bg-[var(--bold-line)] hover:text-white"
          >
            {brand.name}
          </Link>
        ))}
      </div>
    </section>
  )
}

function PromoCarousel() {
  const { data } = useProducts({ on_promotion: true })
  const products: ProductListItem[] = data?.results.slice(0, 10) ?? []
  if (products.length === 0) return null
  return (
    <Reveal>
      <section className="flex flex-col gap-5">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div>
            <span className="display text-[11px] uppercase tracking-[0.2em] text-[var(--bold-kicker)]">
              Само тази седмица
            </span>
            <h2 className="home-section-title mt-1 text-slate-900">Промоции</h2>
          </div>
          <Link
            to="/promotions"
            className="text-sm font-bold text-slate-900 underline underline-offset-4"
          >
            Всички промоции
          </Link>
        </div>
        <div className="-mx-4 flex snap-x snap-mandatory gap-4 overflow-x-auto px-4 pb-4 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
          {products.map((product, index) => (
            <div
              key={product.id}
              className="w-[52vw] shrink-0 snap-start sm:w-[240px]"
              style={{ transitionDelay: `${index * 40}ms` }}
            >
              <ProductCard product={product} />
            </div>
          ))}
        </div>
      </section>
    </Reveal>
  )
}
