import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { type BannerEntry, useBanners } from '../../api/banners'
import { getImageUrl } from '../../api/media'

const ROTATE_INTERVAL_MS = 6500

/** Days/hours left on a promotion, or null when it has no end. */
function useCountdown(endsAt: string) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!endsAt) return
    const timer = setInterval(() => setNow(Date.now()), 30_000)
    return () => clearInterval(timer)
  }, [endsAt])
  if (!endsAt) return null
  const ms = new Date(endsAt).getTime() - now
  if (Number.isNaN(ms) || ms <= 0) return null
  const days = Math.floor(ms / 86_400_000)
  const hours = Math.floor((ms % 86_400_000) / 3_600_000)
  if (days > 0) return `Още ${days} ${days === 1 ? 'ден' : 'дни'}`
  return `Още ${Math.max(1, hours)} ${hours === 1 ? 'час' : 'часа'}`
}

/** [dark, accent, accent hue in degrees] */
const PALETTES: [string, string, number][] = [
  ['#0f2140', '#2f5fd6', 224],
  ['#3a1d0b', '#ff6b1f', 22],
  ['#0b2e2a', '#14b8a6', 173],
  ['#2a1248', '#a855f7', 271],
  ['#3b2a05', '#f59e0b', 38],
]

function hueDistance(a: number, b: number) {
  const d = Math.abs(a - b) % 360
  return d > 180 ? 360 - d : d
}

/** Each slide's colours. When the product has a clear colour of its own
 * (subject_hue from the server), only palettes far from it are used, so a
 * teal box never sits on a teal slide; and two slides in a row never share
 * a palette, so the carousel still visibly changes. */
function assignPalettes(banners: BannerEntry[]) {
  const assigned: [string, string, number][] = []
  banners.forEach((banner, index) => {
    const hue = banner.subject_hue
    let candidates = PALETTES
    if (hue !== null && hue !== undefined) {
      const far = PALETTES.filter((p) => hueDistance(p[2], hue) >= 70)
      candidates =
        far.length > 0
          ? far
          : [...PALETTES].sort((x, y) => hueDistance(y[2], hue) - hueDistance(x[2], hue))
    }
    const rotated = candidates.map((_, k) => candidates[(index + k) % candidates.length])
    const previous = assigned[index - 1]
    const first = assigned[0]
    const isLast = index === banners.length - 1 && index > 0
    assigned.push(
      rotated.find((p) => p !== previous && !(isLast && p === first)) ??
        rotated.find((p) => p !== previous) ??
        rotated[0],
    )
  })
  return assigned
}

/** "€12,34" / "12.34 €" -> 12.34 */
function parseEur(text: string) {
  const n = Number(text.replace(/[^\d.,]/g, '').replace(',', '.'))
  return Number.isFinite(n) && n > 0 ? n : null
}

/** The big number on the slide is always a percentage: the promo's own
 * "-20%", or one worked out from old vs new price for flat / cost-plus
 * promotions (which have a price as their label). */
function discountPercent(banner: BannerEntry): string | null {
  if (/%/.test(banner.discount_label)) return banner.discount_label
  const oldPrice = parseEur(banner.old_price)
  const price = parseEur(banner.price)
  if (!oldPrice || !price || price >= oldPrice) return null
  return `-${Math.round((1 - price / oldPrice) * 100)}%`
}

/** Height of each product in a category lineup (percent of the art area),
 * by how many there are: the middle ones stand a little taller. */
const LINEUP_HEIGHTS: Record<number, number[]> = {
  2: [80, 86],
  3: [70, 86, 72],
  4: [64, 82, 84, 66],
}

function ProductArt({
  images,
  photo,
  fallback,
  accent,
  active,
  priority,
}: {
  images: string[]
  /** The pictures are plain photos, not cut-outs (see subject_photo). */
  photo: boolean
  fallback: string | null
  accent: string
  active: boolean
  /** First slide: the LCP image, so fetch it ahead of everything else. */
  priority: boolean
}) {
  const fetchPriority = priority ? 'high' : undefined
  const zoom = `transition-transform duration-[6000ms] ease-out ${active ? 'scale-105' : 'scale-100'}`
  const glow = (
    <span
      aria-hidden="true"
      className="absolute left-1/2 top-1/2 aspect-square w-[78%] -translate-x-1/2 -translate-y-1/2 rounded-full opacity-40 blur-3xl"
      style={{ background: accent }}
    />
  )

  if (images.length === 1 && photo) {
    // The background couldn't be removed cleanly (a white product on a
    // white photo): the photo itself, whole, on a white card.
    return (
      <div className="relative flex h-full w-full items-center justify-center">
        {glow}
        <span className="relative h-[86%] w-[86%] overflow-hidden rounded-[22px] bg-white shadow-[0_24px_50px_rgba(0,0,0,0.4)]">
          <img
            fetchPriority={fetchPriority}
            src={images[0]}
            alt=""
            className={`absolute inset-0 h-full w-full object-contain p-[6%] ${zoom}`}
          />
        </span>
      </div>
    )
  }

  if (images.length === 1) {
    // One product: the background-removed cut-out floats on the slide.
    return (
      <div className="relative h-full w-full">
        {glow}
        <img
          fetchPriority={fetchPriority}
          src={images[0]}
          alt=""
          className={`absolute inset-[6%] h-[88%] w-[88%] object-contain drop-shadow-[0_18px_22px_rgba(0,0,0,0.45)] ${zoom}`}
        />
      </div>
    )
  }

  if (images.length > 1) {
    // Category promo: a few products from across the category lined up
    // side by side on the slide itself (cut-outs, slightly overlapping, the
    // middle ones larger), like a product family shot. A picture that is a
    // plain photo (its background couldn't be removed) keeps a white tile.
    const items = images.slice(0, 4)
    const heights = LINEUP_HEIGHTS[items.length]
    return (
      <div className="relative flex h-full w-full items-center justify-center">
        {glow}
        <div
          className={`relative flex h-full w-full items-end justify-center pb-8 sm:pb-[6%] ${zoom}`}
        >
          {items.map((src, index) => {
            const isPhoto = /-photo-\d+\.png$/.test(src)
            return (
              // Each product gets its own equal column, so a wide one can't
              // squeeze its neighbours; it fits inside it bottom-aligned.
              <div
                key={src}
                className="flex items-end justify-center px-[1%]"
                style={{ width: `${Math.floor(96 / items.length)}%`, height: `${heights[index]}%` }}
              >
                {isPhoto ? (
                  <span className="aspect-square w-full overflow-hidden rounded-2xl bg-white shadow-[0_14px_30px_rgba(0,0,0,0.35)]">
                    <img fetchPriority={fetchPriority} src={src} alt="" className="h-full w-full object-contain p-2" />
                  </span>
                ) : (
                  <img
                    fetchPriority={fetchPriority}
                    src={src}
                    alt=""
                    className="max-h-full max-w-full object-contain drop-shadow-[0_18px_20px_rgba(0,0,0,0.45)]"
                  />
                )}
              </div>
            )
          })}
        </div>
      </div>
    )
  }

  if (fallback) {
    // No cut-out yet (banner from before cut-outs existed, or background
    // removal failed): the plain photo on a white card that always fits it.
    return (
      <span className="relative h-[78%] w-[88%] overflow-hidden rounded-[22px] bg-white shadow-[0_24px_50px_rgba(0,0,0,0.4)]">
        <img
          fetchPriority={fetchPriority}
          src={fallback}
          alt=""
          className={`absolute inset-0 h-full w-full object-contain p-4 ${zoom}`}
        />
      </span>
    )
  }

  return (
    <span
      aria-hidden="true"
      className="display text-[7rem] font-extrabold leading-none opacity-20 sm:text-[9rem]"
      style={{ color: accent }}
    >
      %
    </span>
  )
}

function Slide({
  banner,
  palette,
  active,
  priority,
}: {
  banner: BannerEntry
  palette: [string, string, number]
  active: boolean
  priority: boolean
}) {
  const countdown = useCountdown(banner.ends_at)
  const [dark, accent] = palette
  const cutouts = (banner.subject_images ?? [])
    .map((path) => getImageUrl(path))
    .filter((url): url is string => Boolean(url))
  const fallback = getImageUrl(banner.subject_image || '')
  const isCategory = banner.type === 'category'
  const percent = discountPercent(banner)
  return (
    <Link
      to={banner.target_url}
      aria-hidden={!active}
      tabIndex={active ? 0 : -1}
      // Every slide sits in the same grid cell (see BannerCarousel), so the
      // banner is as tall as its tallest slide instead of a fixed ratio
      // that cut off the price and button on tablets and small laptops.
      className="promo-slide relative flex items-stretch overflow-hidden text-white transition-opacity duration-700 [grid-area:1/1]"
      style={{
        opacity: active ? 1 : 0,
        zIndex: active ? 1 : 0,
        pointerEvents: active ? 'auto' : 'none',
        background: `radial-gradient(120% 140% at 85% 20%, ${accent}cc 0%, transparent 55%), linear-gradient(135deg, ${dark} 0%, #070f1e 100%)`,
      }}
    >
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 opacity-[0.08]"
        style={{
          backgroundImage:
            'linear-gradient(rgba(255,255,255,.7) 1px, transparent 1px), linear-gradient(90deg, rgba(255,255,255,.7) 1px, transparent 1px)',
          backgroundSize: '40px 40px',
          maskImage: 'linear-gradient(90deg, black, transparent 60%)',
        }}
      />

      <div className="relative z-10 flex min-w-0 flex-1 flex-col justify-between gap-2 p-5 pb-9 sm:p-8 sm:pb-10 sm:pl-16 lg:max-w-[58%]">
        <span
          aria-hidden="true"
          className="promo-slide-badge self-start whitespace-nowrap rounded-full px-3 py-1.5 text-[10px] font-extrabold uppercase tracking-[0.18em] text-[#0a1628] sm:text-xs"
          style={{ background: accent }}
        >
          {isCategory ? 'Категория' : 'Промоция'}
          {countdown && <span className="hidden sm:inline"> · {countdown}</span>}
        </span>
        <div className="flex flex-col gap-2 sm:gap-4">
          <span
            className="promo-slide-discount display text-4xl font-extrabold leading-none sm:text-7xl lg:text-8xl"
            style={{ color: accent }}
          >
            {percent ?? banner.discount_label}
          </span>
          <span className="promo-slide-title display line-clamp-2 text-base font-bold leading-tight sm:text-3xl">
            {banner.title}
          </span>
          <span className="flex flex-wrap items-center gap-x-4 gap-y-2 text-sm text-white/80">
            {(banner.price || (percent && !/%/.test(banner.discount_label))) && (
              <span>
                {banner.old_price && (
                  <span className="mr-2 text-white/50 line-through">{banner.old_price}</span>
                )}
                <span className="text-base font-extrabold text-white sm:text-lg">
                  {banner.price}
                </span>
              </span>
            )}
            <span className="promo-slide-cta hidden items-center gap-2 rounded-full bg-white px-4 py-2 text-sm font-bold text-[#0a1628] transition group-hover:gap-3 sm:inline-flex">
              {isCategory ? 'Виж категорията' : 'Виж продукта'} <span aria-hidden="true">→</span>
            </span>
          </span>
        </div>
      </div>

      <div className="promo-slide-art relative flex w-[40%] shrink-0 items-center justify-center py-5 pr-4 sm:w-[42%] sm:p-6">
        <ProductArt
          images={cutouts}
          photo={Boolean(banner.subject_photo)}
          fallback={fallback}
          accent={accent}
          active={active}
          priority={priority}
        />
      </div>
    </Link>
  )
}

/**
 * Promotion banners on the home page, composed live from the manifest
 * (discount, product photo, prices, countdown) instead of a flat picture:
 * auto-advances with a progress bar, pauses on hover, swipes on touch,
 * arrows and dots. Gated by the "Банери с промоции" switch (admin Дизайн).
 */
export function BannerCarousel() {
  const { data: banners } = useBanners()
  const [activeIndex, setActiveIndex] = useState(0)
  const [paused, setPaused] = useState(false)
  const [cycle, setCycle] = useState(0)
  const touchStart = useRef<number | null>(null)
  const count = banners?.length ?? 0

  useEffect(() => {
    if (count < 2 || paused) return
    const timer = setTimeout(() => {
      setActiveIndex((current) => (current + 1) % count)
      setCycle((c) => c + 1)
    }, ROTATE_INTERVAL_MS)
    return () => clearTimeout(timer)
  }, [count, paused, activeIndex])

  if (!banners || banners.length === 0) return null
  const palettes = assignPalettes(banners)

  function go(next: number) {
    setActiveIndex((next + count) % count)
    setCycle((c) => c + 1)
  }

  return (
    <section
      aria-label="Промоции"
      aria-roledescription="carousel"
      className="promo-carousel group relative mb-10 grid w-full grid-cols-[minmax(0,1fr)] overflow-hidden rounded-[28px] bg-[#0a1628]"
      onMouseEnter={() => setPaused(true)}
      onMouseLeave={() => setPaused(false)}
      onTouchStart={(event) => {
        touchStart.current = event.touches[0].clientX
      }}
      onTouchEnd={(event) => {
        if (touchStart.current === null) return
        const dx = event.changedTouches[0].clientX - touchStart.current
        touchStart.current = null
        if (Math.abs(dx) > 40) go(activeIndex + (dx < 0 ? 1 : -1))
      }}
    >
      {/* Sets the banner's usual shape; a slide with more text than fits
          makes the whole banner taller rather than being clipped. */}
      <div aria-hidden="true" className="aspect-[16/11] [grid-area:1/1] sm:aspect-[3/1]" />
      {banners.map((banner, index) => (
        <Slide
          key={banner.id}
          banner={banner}
          palette={palettes[index]}
          active={index === activeIndex}
          priority={index === 0}
        />
      ))}

      {banners.length > 1 && (
        <>
          <button
            type="button"
            onClick={() => go(activeIndex - 1)}
            aria-label="Предишен банер"
            className="absolute left-3 top-1/2 z-10 hidden h-10 w-10 -translate-y-1/2 place-items-center rounded-full bg-white/15 text-white opacity-0 backdrop-blur transition hover:bg-white/30 group-hover:opacity-100 sm:grid"
          >
            ‹
          </button>
          <button
            type="button"
            onClick={() => go(activeIndex + 1)}
            aria-label="Следващ банер"
            className="absolute right-3 top-1/2 z-10 hidden h-10 w-10 -translate-y-1/2 place-items-center rounded-full bg-white/15 text-white opacity-0 backdrop-blur transition hover:bg-white/30 group-hover:opacity-100 sm:grid"
          >
            ›
          </button>
          <div className="absolute bottom-4 left-1/2 z-10 flex -translate-x-1/2 gap-2">
            {banners.map((banner, index) => (
              <button
                key={banner.id}
                type="button"
                onClick={() => go(index)}
                aria-label={`Банер ${index + 1}`}
                aria-current={index === activeIndex}
                className={`h-1.5 overflow-hidden rounded-full bg-white/35 transition-all ${
                  index === activeIndex ? 'w-10' : 'w-2.5 hover:bg-white/60'
                }`}
              >
                {index === activeIndex && (
                  <span
                    key={cycle}
                    className="promo-progress block h-full rounded-full bg-white"
                    style={{
                      animationDuration: `${ROTATE_INTERVAL_MS}ms`,
                      animationPlayState: paused ? 'paused' : 'running',
                    }}
                  />
                )}
              </button>
            ))}
          </div>
        </>
      )}
    </section>
  )
}
