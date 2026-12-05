import { useQuery } from '@tanstack/react-query'
import { apiClient } from './client'

/** A clickable area over a button painted into the banner, in percent of
 * the image (0-100), so it stays on the button at any width. */
export interface HeroHotspot {
  left: number
  top: number
  width: number
  height: number
  /** A site path ("/promotions") or a full https:// link. */
  url: string
  /** What the button says - used as the link's accessible name. */
  label: string
}

export interface HeroBanner {
  id: string
  title: string
  image_path: string
  width: number
  height: number
  hotspots: HeroHotspot[]
  is_active: boolean
  created_at: string
}

/** The banner switched on in the admin, or null (default hero). */
export function fetchActiveHeroBanner() {
  return apiClient
    .get<{ banner: HeroBanner | null }>('/hero-banner/')
    .then((res) => res.data.banner)
}

export function useActiveHeroBanner() {
  return useQuery({
    queryKey: ['hero-banner'],
    queryFn: fetchActiveHeroBanner,
    staleTime: 5 * 60_000,
  })
}

export function fetchAdminHeroBanners() {
  return apiClient
    .get<{ results: HeroBanner[] } | HeroBanner[]>('/admin/hero-banners/')
    .then((res) => (Array.isArray(res.data) ? res.data : res.data.results))
}

export function uploadHeroBanner(file: File, title: string) {
  const formData = new FormData()
  formData.append('image', file)
  formData.append('title', title)
  return apiClient
    .post<HeroBanner>('/admin/hero-banners/', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    })
    .then((res) => res.data)
}

export function updateHeroBanner(
  id: string,
  payload: Partial<Pick<HeroBanner, 'title' | 'hotspots' | 'is_active'>>,
) {
  return apiClient.patch<HeroBanner>(`/admin/hero-banners/${id}/`, payload).then((res) => res.data)
}

export function deleteHeroBanner(id: string) {
  return apiClient.delete(`/admin/hero-banners/${id}/`)
}
