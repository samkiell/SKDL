/**
 * Build the streaming proxy URL hosted on the Render media relay.
 * Cloudflare Worker IPs are blocked (HTTP 427/429) by MovieBox CDNs,
 * so video playback and file downloads relay through Render directly.
 */
export function getStreamProxyBaseUrl(): string {
  return (
    process.env.NEXT_PUBLIC_STREAM_PROXY_URL || 'https://skdl-t3ij.onrender.com'
  ).replace(/\/+$/, '')
}

export function getStreamProxyUrl(
  targetUrl: string,
  options?: { filename?: string; download?: boolean }
): string {
  const params = new URLSearchParams()
  params.set('url', targetUrl)
  if (options?.filename) {
    params.set('filename', options.filename)
  }
  if (options?.download) {
    params.set('dl', '1')
  }
  return `${getStreamProxyBaseUrl()}/proxy?${params.toString()}`
}
