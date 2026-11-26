import { NextRequest, NextResponse } from 'next/server'
import { getRedisClient } from '@/lib/redis'

export const dynamic = 'force-dynamic'

interface MediaRow {
  id: string
  title: string
  cdn_url: string
  type: 'movie' | 'series'
  quality: string
  season: number | null
  episode: number | null
  expires_at: string
  subject_id?: string
}

/**
 * Short video link route handler (/v/[id]).
 * Redirects to the same-origin streaming proxy so required Referer/Origin headers are sent.
 */
export async function GET(
  request: NextRequest,
  { params }: { params: Promise<{ id: string }> }
) {
  const { id } = await params

  try {
    const redis = getRedisClient()
    const data = await redis.get<MediaRow>(`media:${id}`)

    if (!data) {
      return new NextResponse('Media not found', { status: 404 })
    }

    const row = data as MediaRow
    const expiresAt = new Date(row.expires_at)
    if (expiresAt < new Date()) {
      return new NextResponse('Link expired', { status: 410 })
    }

    const targetUrl = row.cdn_url

    if (!targetUrl) {
      return new NextResponse('Video URL unavailable', { status: 404 })
    }

    const proxyTarget = new URL(`/api/proxy?url=${encodeURIComponent(targetUrl)}`, request.url)
    return NextResponse.redirect(proxyTarget, 302)
  } catch (err: unknown) {
    const message = err instanceof Error ? err.message : 'Unknown error'
    return new NextResponse(`Redirect failed: ${message}`, { status: 500 })
  }
}
