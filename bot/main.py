"""
SKDL Bot — main entry point.
Initializes the bot, registers routers, starts polling and media stream proxy.
"""

import asyncio
import logging
import os
import re
import sys
from urllib.parse import quote

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher

from config import settings
from handlers import start, movie, series, message, subtitle
from services.supabase import update_bot_heartbeat

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)

logger = logging.getLogger(__name__)

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "Range, Content-Type",
    "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges, Content-Disposition",
    "Access-Control-Max-Age": "86400",
}


async def heartbeat_loop() -> None:
    """Periodic task to update heartbeat in DB."""
    while True:
        try:
            await update_bot_heartbeat()
        except Exception:
            pass
        await asyncio.sleep(60)


async def health_check(_request: web.Request) -> web.Response:
    return web.Response(text="SKDL Bot is running", status=200, headers=CORS_HEADERS)


async def proxy_options(_request: web.Request) -> web.Response:
    return web.Response(status=204, headers=CORS_HEADERS)


async def proxy_media(request: web.Request) -> web.StreamResponse:
    """Stream CDN video/subtitle bytes with anti-hotlinking headers and Range support."""
    target_url = request.query.get("url", "").strip()
    if not target_url or not target_url.startswith(("http://", "https://")):
        return web.Response(text="Missing or invalid URL", status=400, headers=CORS_HEADERS)

    filename = request.query.get("filename")
    is_download = request.query.get("dl") == "1"
    is_download_api = bool(re.search(r"/subject/download", target_url))

    upstream_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*" if is_download_api else "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://videodownloader.site/",
        "Origin": "https://videodownloader.site",
    }

    if not is_download_api:
        upstream_headers["Sec-Fetch-Dest"] = "video"
        upstream_headers["Sec-Fetch-Mode"] = "no-cors"
        upstream_headers["Sec-Fetch-Site"] = "cross-site"
        client_range = request.headers.get("Range")
        if client_range:
            upstream_headers["Range"] = client_range

    http_client: aiohttp.ClientSession = request.app["http_client"]
    upstream_method = "HEAD" if request.method == "HEAD" else "GET"
    outbound_proxy = os.getenv("OUTBOUND_PROXY_URL", "").strip() or None

    try:
        async with http_client.request(
            upstream_method,
            target_url,
            headers=upstream_headers,
            allow_redirects=True,
            proxy=outbound_proxy,
        ) as upstream:
            if upstream.status >= 400:
                err_body = await upstream.text(errors="replace")
                return web.Response(
                    text=f"Proxy error: {upstream.status} {upstream.reason} - {err_body[:200]}",
                    status=upstream.status,
                    headers=CORS_HEADERS,
                )

            res_headers = dict(CORS_HEADERS)
            res_headers["Content-Type"] = upstream.headers.get("Content-Type", "video/mp4")
            res_headers["Cache-Control"] = "no-cache"

            if not is_download_api:
                res_headers["Accept-Ranges"] = upstream.headers.get("Accept-Ranges", "bytes")
                disposition = "attachment" if is_download else "inline"
                if filename:
                    res_headers["Content-Disposition"] = f'{disposition}; filename="{quote(filename)}"'
                else:
                    res_headers["Content-Disposition"] = disposition

                if "Content-Range" in upstream.headers:
                    res_headers["Content-Range"] = upstream.headers["Content-Range"]
                if "Content-Length" in upstream.headers:
                    res_headers["Content-Length"] = upstream.headers["Content-Length"]

            stream = web.StreamResponse(status=upstream.status, headers=res_headers)
            await stream.prepare(request)

            if upstream_method == "HEAD":
                await stream.write_eof()
                return stream

            try:
                async for chunk in upstream.content.iter_chunked(65536):
                    await stream.write(chunk)
                await stream.write_eof()
            except (ConnectionResetError, asyncio.CancelledError):
                # Normal when client seeks or cancels mid-stream
                pass

            return stream
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("Proxy failed for '%s': %s", target_url[:80], exc)
        return web.Response(text=f"Proxy failed: {exc}", status=500, headers=CORS_HEADERS)


async def start_http_server() -> tuple[web.AppRunner, aiohttp.ClientSession]:
    """HTTP server for Render health checks and CDN media streaming relay."""
    timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=60)
    connector = aiohttp.TCPConnector(limit=100)
    http_client = aiohttp.ClientSession(timeout=timeout, connector=connector)

    app = web.Application()
    app["http_client"] = http_client
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    for route_path in ("/proxy", "/api/proxy"):
        app.router.add_route("OPTIONS", route_path, proxy_options)
        app.router.add_get(route_path, proxy_media)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("HTTP + proxy server listening on port %d", port)
    return runner, http_client


async def main() -> None:
    """Initialize bot and start polling."""
    bot = Bot(token=settings.TELEGRAM_BOT_TOKEN)
    dp = Dispatcher()

    # Register routers — message.router MUST be last (catch-all)
    dp.include_router(start.router)
    dp.include_router(movie.router)
    dp.include_router(series.router)
    dp.include_router(subtitle.router)
    dp.include_router(message.router)

    logger.info("SKDL Bot starting...")

    # Start HTTP + proxy server for cloud platforms (Render, Railway, etc.)
    runner, http_client = await start_http_server()

    # Start heartbeat in background
    asyncio.create_task(heartbeat_loop())

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await runner.cleanup()
        await http_client.close()
        await bot.session.close()
        logger.info("SKDL Bot stopped.")


if __name__ == "__main__":
    asyncio.run(main())
