import { NextRequest, NextResponse } from 'next/server'

/**
 * MKV muxing requires native FFmpeg and is unavailable on Cloudflare Workers.
 * Redirects cleanly to the proxied MP4 download when videoUrl is provided.
 */
export async function GET(request: NextRequest) {
  const { searchParams } = request.nextUrl
  const videoUrl = searchParams.get('videoUrl')
  const filename = searchParams.get('filename')

  if (!videoUrl) {
    return NextResponse.json(
      { error: 'MKV muxing is not supported on Cloudflare Workers. Download MP4 and subtitles separately.' },
      { status: 501 }
    )
  }

  const proxyUrl = new URL('/api/proxy', request.url)
  proxyUrl.searchParams.set('url', videoUrl)
  if (filename) {
    proxyUrl.searchParams.set('filename', `${filename}.mp4`)
  }
  proxyUrl.searchParams.set('dl', '1')
  return NextResponse.redirect(proxyUrl, 302)
}
