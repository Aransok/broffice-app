import { useQuery } from '@tanstack/react-query'
import { isAxiosError } from 'axios'
import { type FormEvent, type PointerEvent, useRef, useState } from 'react'
import {
  type HeroBanner,
  type HeroHotspot,
  deleteHeroBanner,
  fetchAdminHeroBanners,
  updateHeroBanner,
  uploadHeroBanner,
} from '../../api/heroBanners'
import { getImageUrl } from '../../api/media'

/** Pages a banner button usually goes to; anything else can be typed. */
const LINK_PRESETS = [
  { url: '/promotions', label: 'Промоции' },
  { url: '/contact', label: 'Контакти' },
  { url: '/catalog', label: 'Каталози' },
  { url: '/register', label: 'Регистрация (фирмен акаунт)' },
  { url: '/', label: 'Начало' },
]

function errorText(error: unknown, fallback: string) {
  if (isAxiosError(error)) {
    const data = error.response?.data as Record<string, unknown> | undefined
    const detail = data?.detail ?? data?.hotspots ?? data?.image
    if (Array.isArray(detail)) return String(detail[0])
    if (detail) return String(detail)
  }
  return fallback
}

const clamp = (value: number) => Math.min(100, Math.max(0, value))
const round = (value: number) => Math.round(value * 10) / 10

/** The banner picture with its buttons outlined; when `onDraw` is given,
 * dragging over the picture marks a new button area. */
function BannerCanvas({
  banner,
  hotspots,
  onDraw,
}: {
  banner: HeroBanner
  hotspots: HeroHotspot[]
  onDraw?: (box: Pick<HeroHotspot, 'left' | 'top' | 'width' | 'height'>) => void
}) {
  const ref = useRef<HTMLDivElement>(null)
  const [start, setStart] = useState<{ x: number; y: number } | null>(null)
  const [current, setCurrent] = useState<{ x: number; y: number } | null>(null)

  function point(event: PointerEvent) {
    const rect = ref.current!.getBoundingClientRect()
    return {
      x: clamp(((event.clientX - rect.left) / rect.width) * 100),
      y: clamp(((event.clientY - rect.top) / rect.height) * 100),
    }
  }

  const draft =
    start && current
      ? {
          left: Math.min(start.x, current.x),
          top: Math.min(start.y, current.y),
          width: Math.abs(current.x - start.x),
          height: Math.abs(current.y - start.y),
        }
      : null

  return (
    <div
      ref={ref}
      className={`relative select-none overflow-hidden rounded-ui border border-slate-200 ${
        onDraw ? 'cursor-crosshair' : ''
      }`}
      style={onDraw ? { touchAction: 'none' } : undefined}
      onPointerDown={
        onDraw
          ? (event) => {
              event.currentTarget.setPointerCapture(event.pointerId)
              setStart(point(event))
              setCurrent(point(event))
            }
          : undefined
      }
      onPointerMove={onDraw && start ? (event) => setCurrent(point(event)) : undefined}
      onPointerUp={
        onDraw && start
          ? () => {
              // Ignore a plain click; a real area is at least 1% each way.
              if (draft && draft.width >= 1 && draft.height >= 1) {
                onDraw({
                  left: round(draft.left),
                  top: round(draft.top),
                  width: round(draft.width),
                  height: round(draft.height),
                })
              }
              setStart(null)
              setCurrent(null)
            }
          : undefined
      }
    >
      <img
        src={getImageUrl(banner.image_path) ?? ''}
        width={banner.width}
        height={banner.height}
        alt={banner.title}
        draggable={false}
        className="block h-auto w-full"
      />
      {hotspots.map((spot, index) => (
        <div
          key={index}
          className="pointer-events-none absolute flex items-start justify-start rounded-md border-2 border-white bg-red-600/20 shadow-[0_0_0_2px_#b91c1c]"
          style={{
            left: `${spot.left}%`,
            top: `${spot.top}%`,
            width: `${spot.width}%`,
            height: `${spot.height}%`,
          }}
        >
          <span className="rounded-br bg-red-700 px-1.5 text-xs font-bold text-white">
            {index + 1}
          </span>
        </div>
      ))}
      {draft && (
        <div
          className="pointer-events-none absolute rounded-md border-2 border-dashed border-blue-600 bg-blue-500/15"
          style={{
            left: `${draft.left}%`,
            top: `${draft.top}%`,
            width: `${draft.width}%`,
            height: `${draft.height}%`,
          }}
        />
      )}
    </div>
  )
}

function HotspotEditor({
  banner,
  onSaved,
  onCancel,
}: {
  banner: HeroBanner
  onSaved: () => void
  onCancel: () => void
}) {
  const [spots, setSpots] = useState<HeroHotspot[]>(banner.hotspots)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  function patch(index: number, change: Partial<HeroHotspot>) {
    setSpots((prev) => prev.map((s, i) => (i === index ? { ...s, ...change } : s)))
  }

  async function save() {
    setSaving(true)
    setError('')
    try {
      await updateHeroBanner(banner.id, { hotspots: spots })
      onSaved()
    } catch (err) {
      setError(errorText(err, 'Бутоните не можаха да се запазят.'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="mt-3 flex flex-col gap-3 rounded-ui border border-primary/40 bg-primary/5 p-3">
      <p className="text-sm text-slate-700">
        <b>Отбележете бутоните:</b> натиснете и плъзнете с мишката върху бутон в картинката. За
        всеки отбелязан бутон напишете какво пише на него и къде да води.
      </p>
      <BannerCanvas
        banner={banner}
        hotspots={spots}
        onDraw={(box) => setSpots((prev) => [...prev, { ...box, url: '/promotions', label: '' }])}
      />
      {spots.length === 0 && (
        <p className="text-sm text-slate-500">Още няма бутони - банерът няма да е натискаем.</p>
      )}
      <ol className="flex flex-col gap-2">
        {spots.map((spot, index) => {
          const preset = LINK_PRESETS.some((p) => p.url === spot.url) ? spot.url : 'custom'
          return (
            <li
              key={index}
              className="flex flex-wrap items-center gap-2 rounded-ui border border-slate-200 bg-surface p-2 text-sm"
            >
              <span className="flex h-6 w-6 items-center justify-center rounded-full bg-red-700 text-xs font-bold text-white">
                {index + 1}
              </span>
              <input
                type="text"
                value={spot.label}
                onChange={(event) => patch(index, { label: event.target.value })}
                placeholder="Какво пише на бутона"
                aria-label={`Текст на бутон ${index + 1}`}
                className="min-w-[180px] flex-1 rounded-ui border border-slate-300 px-2 py-1"
              />
              <select
                value={preset}
                onChange={(event) =>
                  patch(index, {
                    url: event.target.value === 'custom' ? 'https://' : event.target.value,
                  })
                }
                aria-label={`Връзка на бутон ${index + 1}`}
                className="rounded-ui border border-slate-300 px-2 py-1"
              >
                {LINK_PRESETS.map((p) => (
                  <option key={p.url} value={p.url}>
                    {p.label}
                  </option>
                ))}
                <option value="custom">Друга връзка…</option>
              </select>
              {preset === 'custom' && (
                <input
                  type="text"
                  value={spot.url}
                  onChange={(event) => patch(index, { url: event.target.value.trim() })}
                  placeholder="/category/... или https://..."
                  aria-label={`Друга връзка за бутон ${index + 1}`}
                  className="min-w-[220px] flex-1 rounded-ui border border-slate-300 px-2 py-1"
                />
              )}
              <button
                type="button"
                onClick={() => setSpots((prev) => prev.filter((_, i) => i !== index))}
                aria-label={`Премахни бутон ${index + 1}`}
                className="px-2 text-red-600 hover:underline"
              >
                ✕
              </button>
            </li>
          )
        })}
      </ol>
      {error && <p className="text-sm text-red-600">{error}</p>}
      <div className="flex gap-2">
        <button
          type="button"
          onClick={save}
          disabled={saving}
          className="rounded-ui bg-primary px-4 py-2 text-sm font-semibold text-white disabled:opacity-50"
        >
          {saving ? 'Запазване…' : 'Запази бутоните'}
        </button>
        <button type="button" onClick={onCancel} className="px-3 py-2 text-sm text-slate-600">
          Отказ
        </button>
      </div>
    </div>
  )
}

/**
 * Admin "Банери": the big banner at the top of the home page (Bold designs).
 * Upload a picture, mark its buttons, and switch it on - it replaces the
 * default hero for everyone. Only one is shown at a time; with none switched
 * on, the default hero comes back. (Not the automatic promotion banners.)
 */
export function AdminBannersPage() {
  const {
    data: banners,
    refetch,
    isLoading,
  } = useQuery({
    queryKey: ['admin-hero-banners'],
    queryFn: fetchAdminHeroBanners,
  })
  const [file, setFile] = useState<File | null>(null)
  const [title, setTitle] = useState('')
  const [uploading, setUploading] = useState(false)
  const [message, setMessage] = useState('')
  const [editingId, setEditingId] = useState<string | null>(null)
  const [busyId, setBusyId] = useState<string | null>(null)
  const fileInput = useRef<HTMLInputElement>(null)

  async function handleUpload(event: FormEvent) {
    event.preventDefault()
    if (!file) return
    setUploading(true)
    setMessage('')
    try {
      const created = await uploadHeroBanner(file, title)
      setFile(null)
      setTitle('')
      if (fileInput.current) fileInput.current.value = ''
      await refetch()
      setEditingId(created.id)
      setMessage('Качено. Сега отбележете бутоните в картинката.')
    } catch (err) {
      setMessage(errorText(err, 'Картинката не можа да се качи.'))
    } finally {
      setUploading(false)
    }
  }

  async function setActive(banner: HeroBanner, active: boolean) {
    setBusyId(banner.id)
    try {
      await updateHeroBanner(banner.id, { is_active: active })
      await refetch()
    } finally {
      setBusyId(null)
    }
  }

  async function remove(banner: HeroBanner) {
    if (!confirm(`Изтриване на банера „${banner.title || 'без име'}“?`)) return
    setBusyId(banner.id)
    try {
      await deleteHeroBanner(banner.id)
      if (editingId === banner.id) setEditingId(null)
      await refetch()
    } finally {
      setBusyId(null)
    }
  }

  return (
    <div className="mx-auto max-w-4xl px-4 py-8">
      <h1 className="mb-2 text-xl font-semibold text-slate-900">Банери</h1>
      <p className="mb-6 text-sm text-slate-600">
        Големият банер най-горе на началната страница. Качете картинка, отбележете бутоните в нея и
        натиснете „Покажи на сайта“ - сменя се веднага за всички. Показва се само един банер; ако
        няма включен, сайтът показва стандартното начало.
      </p>

      <form
        onSubmit={handleUpload}
        className="mb-8 flex flex-wrap items-end gap-3 rounded-ui border border-slate-200 p-4"
      >
        <label className="flex flex-col gap-1 text-sm text-slate-700">
          Картинка (JPG, PNG или WebP, до 10 MB; най-добре широка, напр. 1600×900)
          <input
            ref={fileInput}
            type="file"
            accept="image/jpeg,image/png,image/webp"
            required
            onChange={(event) => setFile(event.target.files?.[0] ?? null)}
            className="text-sm"
          />
        </label>
        <input
          type="text"
          value={title}
          onChange={(event) => setTitle(event.target.value)}
          placeholder="Име (напр. Коледа 2026)"
          aria-label="Име на банера"
          className="min-w-[200px] flex-1 rounded-ui border border-slate-300 px-3 py-2 text-sm"
        />
        <button
          type="submit"
          disabled={!file || uploading}
          className="rounded-ui bg-primary px-4 py-2 text-sm font-semibold text-white disabled:opacity-50"
        >
          {uploading ? 'Качване…' : 'Качи'}
        </button>
        {message && <p className="w-full text-sm text-slate-700">{message}</p>}
      </form>

      {isLoading && <p className="text-sm text-slate-500">Зареждане…</p>}
      {banners && banners.length === 0 && (
        <p className="text-sm text-slate-500">Още няма качени банери.</p>
      )}
      <ul className="flex flex-col gap-6">
        {banners?.map((banner) => (
          <li key={banner.id} className="rounded-ui border border-slate-200 p-4">
            <div className="mb-3 flex flex-wrap items-center gap-2">
              <h2 className="font-semibold text-slate-900">{banner.title || 'Без име'}</h2>
              {banner.is_active && (
                <span className="rounded-full bg-green-600 px-2 py-0.5 text-xs font-semibold text-white">
                  На сайта
                </span>
              )}
              <span className="text-xs text-slate-500">
                {banner.hotspots.length} {banner.hotspots.length === 1 ? 'бутон' : 'бутона'} ·{' '}
                {banner.width}×{banner.height}
              </span>
            </div>
            {editingId === banner.id ? (
              <HotspotEditor
                banner={banner}
                onSaved={async () => {
                  setEditingId(null)
                  await refetch()
                }}
                onCancel={() => setEditingId(null)}
              />
            ) : (
              <BannerCanvas banner={banner} hotspots={banner.hotspots} />
            )}
            <div className="mt-3 flex flex-wrap gap-2 text-sm">
              {banner.is_active ? (
                <button
                  type="button"
                  disabled={busyId === banner.id}
                  onClick={() => setActive(banner, false)}
                  className="rounded-ui border border-slate-300 px-3 py-1.5 disabled:opacity-50"
                >
                  Скрий от сайта
                </button>
              ) : (
                <button
                  type="button"
                  disabled={busyId === banner.id}
                  onClick={() => setActive(banner, true)}
                  className="rounded-ui bg-green-600 px-3 py-1.5 font-semibold text-white disabled:opacity-50"
                >
                  Покажи на сайта
                </button>
              )}
              {editingId !== banner.id && (
                <button
                  type="button"
                  onClick={() => setEditingId(banner.id)}
                  className="rounded-ui border border-slate-300 px-3 py-1.5"
                >
                  Бутони
                </button>
              )}
              <button
                type="button"
                disabled={busyId === banner.id}
                onClick={() => remove(banner)}
                className="rounded-ui px-3 py-1.5 text-red-600 hover:underline disabled:opacity-50"
              >
                Изтрий
              </button>
            </div>
          </li>
        ))}
      </ul>
    </div>
  )
}
