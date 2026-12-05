import { Link } from 'react-router-dom'
import type { HeroBanner as HeroBannerData, HeroHotspot } from '../../api/heroBanners'
import { getImageUrl } from '../../api/media'

const SPOT_CLASS =
  'absolute rounded-2xl transition hover:bg-white/15 focus-visible:outline focus-visible:outline-4 focus-visible:outline-offset-2 focus-visible:outline-[#f5c451]'

function spotStyle(spot: HeroHotspot) {
  return {
    left: `${spot.left}%`,
    top: `${spot.top}%`,
    width: `${spot.width}%`,
    height: `${spot.height}%`,
  }
}

/**
 * A banner the owner uploaded in the admin ("Банери"), shown instead of the
 * default hero in the Bold designs. The buttons are part of the picture, so
 * each hotspot is a real link laid exactly over one (positions in % of the
 * image): it works with a mouse, a finger, the keyboard (Tab shows an
 * outline) and screen readers. Site paths stay in the app; full links open
 * in a new tab.
 */
export function HeroBanner({
  banner,
  className = '',
}: {
  banner: HeroBannerData
  className?: string
}) {
  const src = getImageUrl(banner.image_path) ?? ''
  return (
    <div className={`relative overflow-hidden rounded-[32px] shadow-lg ${className}`}>
      <img
        src={src}
        width={banner.width}
        height={banner.height}
        alt={banner.title || 'BRoffice.bg'}
        className="block h-auto w-full"
        fetchPriority="high"
      />
      {banner.hotspots.map((spot, index) =>
        spot.url.startsWith('/') ? (
          <Link
            key={index}
            to={spot.url}
            aria-label={spot.label}
            title={spot.label}
            className={SPOT_CLASS}
            style={spotStyle(spot)}
          />
        ) : (
          <a
            key={index}
            href={spot.url}
            target="_blank"
            rel="noopener noreferrer"
            aria-label={spot.label}
            title={spot.label}
            className={SPOT_CLASS}
            style={spotStyle(spot)}
          />
        ),
      )}
    </div>
  )
}
