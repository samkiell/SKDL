import { NextRequest, NextResponse } from 'next/server'
import { getStreamProxyUrl } from '@/lib/proxy'

/**
 * Redirects proxy requests directly to the Render media relay,
 * avoiding Cloudflare CDN IP blocks (HTTP 427/429) on MovieBox hosts.
 */
export async function GET(request: NextRequest) {
  const searchParams = request.nextUrl.searchParams
  const url = searchParams.get('url')
  const filename = searchParams.get('filename') || undefined
  const download = searchParams.get('dl') === '1'

  if (!url || url === 'undefined' || url === 'null') {
    return new NextResponse('Missing URL', { status: 400 })
  }

  const target = getStreamProxyUrl(url, { filename, download })
  return NextResponse.redirect(target, 302)
}
