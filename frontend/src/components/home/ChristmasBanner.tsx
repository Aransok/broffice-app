import { Link } from 'react-router-dom'
import banner from '../../assets/christmas-banner.jpg'

/** Clickable areas over the buttons painted into the banner image, in % of
 * the image (1672 x 941), so they stay on top of the buttons at any width. */
const HOTSPOTS: {
  to: string
  label: string
  left: number
  top: number
  width: number
  height: number
  round?: boolean
}[] = [
  // "Пазарувайте сега" (orange pill)
  {
    to: '/promotions',
    label: 'Пазарувайте сега',
    left: 4,
    top: 65.5,
    width: 39.6,
    height: 12.8,
    round: true,
  },
  // "Изгодни цени" (% badge)
  { to: '/promotions', label: 'Изгодни цени', left: 16, top: 35.5, width: 13.6, height: 22 },
  // "Отлично обслужване" (headset badge)
  { to: '/contact', label: 'Отлично обслужване', left: 33.4, top: 35.5, width: 14, height: 22 },
  // "За индивидуални решения се свържете с нас!" (yellow stroke)
  {
    to: '/contact',
    label: 'За индивидуални решения се свържете с нас',
    left: 62,
    top: 79,
    width: 37,
    height: 18,
  },
]

/**
 * The holiday banner the owner made, shown instead of the "Офисът. Зареден."
 * hero in the "BRoffice Bold Коледа" design. The buttons are part of the
 * picture, so each one gets a real link laid exactly over it: it works with
 * a mouse, a finger, the keyboard (Tab shows an outline) and screen readers.
 */
export function ChristmasBanner({ className = '' }: { className?: string }) {
  return (
    <div className={`relative overflow-hidden rounded-[32px] shadow-lg ${className}`}>
      <img
        src={banner}
        width={1672}
        height={941}
        alt="BRoffice.bg - Вашият партньор в офиса! Изгодни цени, отлично обслужване. Хартия, принтери и консумативи, офис столове и обзавеждане, канцеларски и ученически материали."
        className="block h-auto w-full"
        fetchPriority="high"
      />
      {HOTSPOTS.map((spot) => (
        <Link
          key={spot.label}
          to={spot.to}
          aria-label={spot.label}
          title={spot.label}
          className={`absolute transition hover:bg-white/15 focus-visible:outline focus-visible:outline-4 focus-visible:outline-offset-2 focus-visible:outline-[#f5c451] ${
            spot.round ? 'rounded-full' : 'rounded-2xl'
          }`}
          style={{
            left: `${spot.left}%`,
            top: `${spot.top}%`,
            width: `${spot.width}%`,
            height: `${spot.height}%`,
          }}
        />
      ))}
    </div>
  )
}
