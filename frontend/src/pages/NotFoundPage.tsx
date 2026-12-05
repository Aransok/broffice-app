import { Link } from 'react-router-dom'
import { Seo } from '../components/Seo'

/** Catch-all route: unknown URLs used to render an empty layout with a 200
 * (soft 404). Caddy still answers 200 for SPA routes, so noindex is what
 * keeps these out of the index. */
export function NotFoundPage() {
  return (
    <div className="mx-auto max-w-7xl px-4 py-16 text-center">
      <Seo title="Страницата не е намерена | BRoffice" robots="noindex, follow" />
      <h1 className="text-2xl font-semibold text-slate-900">Страницата не е намерена</h1>
      <p className="mt-3 text-slate-600">Адресът може да е грешен или страницата вече не съществува.</p>
      <Link
        to="/"
        className="mt-6 inline-block rounded-ui bg-primary px-4 py-2 font-medium text-white hover:opacity-90"
      >
        Към началната страница
      </Link>
    </div>
  )
}
