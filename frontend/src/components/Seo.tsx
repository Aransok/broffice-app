import { Helmet } from 'react-helmet-async'
import type { SeoData } from '../api/types'

const SITE_NAME = 'BRoffice'
// shortcut: the 512px square brand logo; a 1200x630 share image would look better in link previews.
const DEFAULT_OG_IMAGE = '/web-app-manifest-512x512.png'
const DEFAULT_DESCRIPTION =
  'BRoffice — онлайн магазин за офис консумативи, канцеларски материали и техника с доставка в цяла България.'

interface SeoProps {
  /** Full payload from a product/category detail response — takes priority
   * over the plain props below when present. */
  data?: SeoData
  title?: string
  description?: string
  /** Defaults to the current page URL — only override for pages that
   * shouldn't self-canonicalize (none currently, kept for completeness). */
  canonical?: string
  /** e.g. "noindex, follow" for search results / other non-indexable pages. */
  robots?: string
  jsonLd?: Record<string, unknown>[]
}

/** Sets per-page <title>/meta/canonical/Open Graph/JSON-LD via
 * react-helmet-async. Every route should render this once, even pages with
 * no DB-backed SEO row (data undefined) — title/description still fall
 * back to something real rather than leaving index.html's generic default
 * in place while the user browses deeper into the site. */
export function Seo({ data, title, description, canonical, robots, jsonLd }: SeoProps) {
  const resolvedTitle = data?.title || title || SITE_NAME
  const resolvedDescription = data?.description || description || DEFAULT_DESCRIPTION
  // origin + pathname only: query/hash variants must not self-canonicalize.
  const resolvedCanonical =
    data?.canonical || canonical || window.location.origin + window.location.pathname
  const resolvedRobots = data?.robots || robots || 'index, follow'
  const og = data?.open_graph
  const rawLd = data?.json_ld ?? jsonLd
  const ld = rawLd ? (Array.isArray(rawLd) ? rawLd : [rawLd]) : []
  const ogTitle = og?.['og:title'] || resolvedTitle
  const ogDescription = og?.['og:description'] || resolvedDescription
  const ogImage = og?.['og:image'] || window.location.origin + DEFAULT_OG_IMAGE

  return (
    <Helmet>
      <title>{resolvedTitle}</title>
      <meta name="description" content={resolvedDescription} />
      <meta name="robots" content={resolvedRobots} />
      <link rel="canonical" href={resolvedCanonical} />

      <meta property="og:type" content={og?.['og:type'] || 'website'} />
      <meta property="og:site_name" content={SITE_NAME} />
      <meta property="og:locale" content="bg_BG" />
      <meta property="og:title" content={ogTitle} />
      <meta property="og:description" content={ogDescription} />
      <meta property="og:url" content={og?.['og:url'] || resolvedCanonical} />
      <meta property="og:image" content={ogImage} />

      <meta name="twitter:card" content="summary_large_image" />
      <meta name="twitter:title" content={ogTitle} />
      <meta name="twitter:description" content={ogDescription} />
      <meta name="twitter:image" content={ogImage} />

      {ld.map((entry, i) => (
        // '<' escaped so a "</script>" inside product text can't break out.
        <script key={i} type="application/ld+json">
          {JSON.stringify(entry).replace(/</g, '\\u003c')}
        </script>
      ))}
    </Helmet>
  )
}
