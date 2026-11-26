"""
moviebox.py — CDN URL extraction from moviebox-api without downloading.

=== moviebox-api internals investigation (Simatwa/moviebox-api on GitHub) ===

CDN URL resolution chain discovered by reading the source at
https://github.com/Simatwa/moviebox-api/tree/main/src/moviebox_api/v1

The library resolves CDN URLs in this order:

1. Search(session, query, subject_type).get_content_model()
   -> Returns SearchResultsModel containing SearchResultsItem objects.
   -> Each item has subjectId, title, releaseDate, etc.

2. DownloadableMovieFilesDetail / DownloadableTVSeriesFilesDetail
    -> Resolves downloadable metadata from moviebox session context.
    -> Uses season/episode coordinates for series requests.

3. resolve_media_file_to_be_downloaded(quality, downloadable_metadata)
   -> Picks the MediaFileMetadata matching the requested quality.
   -> For "BEST": returns downloadable_metadata.best_media_file (highest resolution)
   -> For specific quality: uses get_quality_downloads_map()

4. MediaFileMetadata model (pydantic):
   - id: str
   - url: HttpUrl        <--- THIS IS THE CDN URL we need
   - resolution: int     (e.g. 1080, 720, 480)
   - size: int           (file size in bytes)

5. MediaFileDownloader.run() calls ThrottleBuster with str(media_file.url)
   -> This is where bytes are actually written to disk.
   -> We stop at step 4 — we have the CDN URL without downloading.

APPROACH: Search with moviebox-api, then resolve downloadable metadata
through SDK detail endpoints and return CDN URLs without invoking any
file downloader.

For series: DownloadableTVSeriesFilesDetail inherits from
BaseDownloadableFilesDetail and uses get_content_model(season, episode)
with the season/episode params passed through.
"""

from __future__ import annotations

import difflib
import logging
import re

from moviebox_api.v1 import (
    Search,
    Session,
    TVSeriesDetails,
    DownloadableMovieFilesDetail,
    DownloadableTVSeriesFilesDetail,
    resolve_media_file_to_be_downloaded,
)
from moviebox_api.v1.constants import SubjectType

from config import settings

logger = logging.getLogger(__name__)

# Override moviebox host if configured
import os
os.environ["MOVIEBOX_API_HOST_V2"] = settings.MOVIEBOX_API_HOST_V2

_shared_session: Session | None = None


def get_session() -> Session:
    """Return a shared Session instance to reuse connections and cookies."""
    global _shared_session
    if _shared_session is None:
        _shared_session = Session(timeout=25.0)
    return _shared_session


def _normalize_quality(quality: str) -> str:
    """Convert quality string to moviebox-api format (e.g. '1080p' -> '1080P')."""
    q = quality.strip().upper()
    if q in ("BEST", "WORST"):
        return q
    # Strip trailing P and re-add uppercase
    q = q.rstrip("P") + "P"
    return q


def _norm_title(text: str) -> str:
    text = re.sub(r"\[.*?\]|\(.*?\)", " ", text or "")
    return re.sub(r"[^a-z0-9 ]+", " ", text.lower()).strip()


def _pick_best(items, query: str):
    """
    Pick the search result that best matches the query title.
    MovieBox search ordering is unreliable (e.g. 'Reacher' returns unrelated shows first),
    so rank by similarity and return None when nothing is a confident match.
    """
    q = _norm_title(query)
    q_tokens = set(q.split())
    best, best_score = None, 0.0
    for item in items or []:
        t = _norm_title(getattr(item, "title", ""))
        if not t:
            continue
        if t == q:
            return item
        score = difflib.SequenceMatcher(None, q, t).ratio()
        if len(q_tokens) >= 2 and q_tokens.issubset(set(t.split())):
            score = max(score, 0.9)
        if score > best_score:
            best, best_score = item, score
    if best is not None and best_score >= 0.85:
        return best
    logger.info("No confident match for '%s' (best score %.2f)", query, best_score)
    return None


def get_close_suggestions(items, query: str, limit: int = 3) -> list[str]:
    """Return friendly names of top candidates from search items."""
    q = _norm_title(query)
    q_tokens = set(q.split())
    suggestions = []
    seen = set()
    for item in items or []:
        t_raw = getattr(item, "title", "")
        t = _norm_title(t_raw)
        if not t or t in seen:
            continue
        score = difflib.SequenceMatcher(None, q, t).ratio()
        if (q_tokens and q_tokens.intersection(set(t.split()))) or score >= 0.4:
            year = getattr(getattr(item, "releaseDate", None), "year", "")
            label = f"{t_raw} ({year})" if year else t_raw
            suggestions.append((score, label))
            seen.add(t)
    suggestions.sort(key=lambda x: x[0], reverse=True)
    return [s[1] for s in suggestions[:limit]]


def _resolve_sdk_media_file(downloadable, quality: str):
    try:
        return resolve_media_file_to_be_downloaded(_normalize_quality(quality), downloadable)
    except Exception:
        # Requested quality may be unavailable; fall back to best available.
        best = getattr(downloadable, "best_media_file", None)
        if best is not None:
            return best
        downloads = getattr(downloadable, "downloads", None) or []
        if downloads:
            return max(downloads, key=lambda d: int(getattr(d, "resolution", 0) or 0))
        raise


async def get_movie(title: str, quality: str = "1080p") -> dict:
    """
    Search for a movie and return its CDN URL + metadata without downloading.

    Returns:
        {cdn_url: str, title: str, year: int, quality: str}

    Raises:
        RuntimeError on search or resolution failure.
    """
    session = get_session()

    try:
        # Step 1: Search
        search = Search(session, query=title, subject_type=SubjectType.MOVIES, per_page=10)
        search_results = await search.get_content_model()

        if not search_results.items:
            raise RuntimeError(f"No results found for '{title}'")

        target = _pick_best(search_results.items, title)
        if target is None:
            suggestions = get_close_suggestions(search_results.items, title)
            suffix = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
            raise RuntimeError(f"No results found for '{title}'.{suffix}")

        # Step 2: Resolve download metadata via SDK only.
        detail = DownloadableMovieFilesDetail(session, target)
        downloadable = await detail.get_content_model()
        media_file = _resolve_sdk_media_file(downloadable, quality)
        cdn_url = str(media_file.url)
        resolution = int(media_file.resolution or 0)
        size = int(getattr(media_file, "size", 0) or 0)

        if not cdn_url:
            raise RuntimeError("Could not resolve a playable URL for selected movie")

        return {
            "cdn_url": cdn_url,
            "title": target.title,
            "year": target.releaseDate.year,
            "quality": f"{resolution}p" if resolution > 0 else quality,
            "size": size,
            "subject_id": target.subjectId,
            "imdb_id": getattr(target, "imdbId", None) or getattr(target, "imdb_id", None),
            "poster_url": str(target.cover.url) if hasattr(target, "cover") else None,
            "description": getattr(target, "description", ""),
        }

    except Exception as exc:
        logger.error("Failed to get movie '%s': %s", title, exc)
        raise RuntimeError(f"Could not fetch movie '{title}': {exc}") from exc


async def get_available_qualities(title: str, is_series: bool, season: int | None = None, episode: int | None = None) -> dict:
    session = get_session()
    try:
        # Guard: if se and ep are both 0, treat it as a movie
        is_actually_series = is_series and not (season == 0 and episode == 0)

        if is_actually_series:
            search = Search(session, query=title, subject_type=SubjectType.TV_SERIES, per_page=10)
            results = await search.get_content_model()
            target = _pick_best(results.items, title)
            if target is None: return {}
            detail = DownloadableTVSeriesFilesDetail(session, target)
            downloadable = await detail.get_content_model(season=season, episode=episode)
        else:
            search = Search(session, query=title, subject_type=SubjectType.MOVIES, per_page=10)
            results = await search.get_content_model()
            target = _pick_best(results.items, title)
            if target is None: return {}
            detail = DownloadableMovieFilesDetail(session, target)
            downloadable = await detail.get_content_model()
            
        downloads = getattr(downloadable, "downloads", []) or []
        qualities = []
        for d in downloads:
            res = int(getattr(d, "resolution", 0) or 0)
            size = int(getattr(d, "size", 0) or 0)
            if res > 0:
                qualities.append({"resolution": res, "size": size, "label": f"{res}p"})
        
        # Sort best to worst
        qualities.sort(key=lambda x: x["resolution"], reverse=True)
        return {"title": target.title, "qualities": qualities}
    except Exception as exc:
        logger.error("Failed to fetch available qualities: %s", exc)
        return {}


async def get_episode(
    title: str, season: int, episode: int, quality: str = "1080p", target=None, session: Session | None = None
) -> dict:
    """
    Search for a TV series episode and return its CDN URL + metadata without downloading.

    Returns:
        {cdn_url: str, title: str, season: int, episode: int, quality: str}

    Raises:
        RuntimeError on search or resolution failure.
    """
    session = session or get_session()

    try:
        # Guard: if se and ep are both 0, treat it as a movie
        if season == 0 and episode == 0:
            return await get_movie(title, quality)

        # Step 1: Search for TV series (if target not provided)
        if not target:
            search = Search(session, query=title, subject_type=SubjectType.TV_SERIES, per_page=10)
            search_results = await search.get_content_model()

            target = _pick_best(search_results.items, title)
            if target is None:
                suggestions = get_close_suggestions(search_results.items, title)
                suffix = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
                raise RuntimeError(f"No series results found for '{title}'.{suffix}")

        # Step 2: Resolve episode download metadata via SDK only.
        detail = DownloadableTVSeriesFilesDetail(session, target)
        downloadable = await detail.get_content_model(season=season, episode=episode)
        media_file = _resolve_sdk_media_file(downloadable, quality)
        cdn_url = str(media_file.url)
        resolution = int(media_file.resolution or 0)
        size = int(getattr(media_file, "size", 0) or 0)

        if not cdn_url:
            raise RuntimeError("Could not resolve a playable URL for selected episode")

        return {
            "cdn_url": cdn_url,
            "title": target.title,
            "season": season,
            "episode": episode,
            "quality": f"{resolution}p" if resolution > 0 else quality,
            "size": size,
            "subject_id": target.subjectId,
            "imdb_id": getattr(target, "imdbId", None) or getattr(target, "imdb_id", None),
            "poster_url": str(target.cover.url) if hasattr(target, "cover") else None,
            "description": getattr(target, "description", ""),
        }

    except Exception as exc:
        err_msg = str(exc)
        if "no downloadable" in err_msg.lower() and "media" in err_msg.lower():
            logger.info("Episode '%s' S%dE%d not found (expected during bulk scan)", title, season, episode)
        else:
            logger.error(
                "Failed to get episode '%s' S%dE%d: %s", title, season, episode, exc
            )
        raise RuntimeError(
            f"Could not fetch '{title}' S{season}E{episode}: {exc}"
        ) from exc


async def get_season_episodes(title: str, season: int, quality: str = "1080p", target=None, session: Session | None = None) -> list[dict]:
    """
    Fetch available episodes for a given season.
    Determines actual episode count via TVSeriesDetails to avoid redundant queries.
    """
    import asyncio
    session = session or get_session()
    
    # Resolve show target if not passed
    if not target:
        search = Search(session, query=title, subject_type=SubjectType.TV_SERIES, per_page=10)
        results = await search.get_content_model()
        target = _pick_best(results.items, title)
        if target is None:
            return []

    episodes_to_fetch = []
    try:
        detail = TVSeriesDetails(target, session)
        content = await detail.get_content()
        seasons_raw = content.get("resData", {}).get("resource", {}).get("seasons", [])
        for se in seasons_raw:
            if se.get("se") == season:
                max_ep = se.get("maxEp", 0)
                all_ep_str = (se.get("allEp") or "").strip()
                if all_ep_str:
                    episodes_to_fetch = [int(e) for e in all_ep_str.split(",") if e.strip().isdigit()]
                elif max_ep > 0:
                    episodes_to_fetch = list(range(1, max_ep + 1))
                break
    except Exception as exc:
        logger.warning("Could not extract TVSeriesDetails for episode list on '%s': %s", title, exc)

    if not episodes_to_fetch:
        episodes_to_fetch = list(range(1, 26))

    async def _fetch_safe(ep_num: int):
        try:
            return await get_episode(title, season, ep_num, quality, target=target, session=session)
        except Exception:
            return None

    tasks = [_fetch_safe(i) for i in episodes_to_fetch]
    results_list = await asyncio.gather(*tasks)
    
    valid_episodes = [r for r in results_list if r]
    return sorted(valid_episodes, key=lambda x: x["episode"])


async def get_subtitles(subject_id: str, is_series: bool, season: int = 0, episode: int = 0) -> dict | None:
    """
    Extract English subtitles from MovieBox SDK.
    Returns { subtitle_url: str, file_name: str } or None.
    """
    session = get_session()
    try:
        from types import SimpleNamespace
        dummy_item = SimpleNamespace(subjectId=subject_id, detailPath="")
        if is_series:
            detail = DownloadableTVSeriesFilesDetail.__new__(DownloadableTVSeriesFilesDetail)
            detail.session = session
            detail._item = dummy_item
            downloadable = await detail.get_content_model(season=season, episode=episode)
        else:
            detail = DownloadableMovieFilesDetail.__new__(DownloadableMovieFilesDetail)
            detail.session = session
            detail._item = dummy_item
            downloadable = await detail.get_content_model()
            
        captions = getattr(downloadable, "captions", []) or []
        # Find English
        english = next((c for c in captions if c.lan == "en" or "english" in getattr(c, "lanName", "").lower()), None)
        
        if english:
            return {
                "subtitle_url": str(english.url),
                "file_name": f"moviebox_en_{subject_id}.srt"
            }
    except Exception as exc:
        logger.error("Failed to extract MovieBox subtitles for %s: %s", subject_id, exc)
    return None

async def get_media_info(title: str, is_series: bool) -> dict:
    """Fetch basic metadata (poster, year, genre, description, seasons) for a given title."""
    session = get_session()
    try:
        from moviebox_api.v1.constants import SubjectType
        subject_type = SubjectType.TV_SERIES if is_series else SubjectType.MOVIES
        search = Search(session, query=title, subject_type=subject_type, per_page=10)
        results = await search.get_content_model()
        target = _pick_best(results.items, title)
        if target is None:
            suggestions = get_close_suggestions(results.items, title)
            return {"title": title, "year": "Unknown", "suggestions": suggestions}

        seasons_info = []
        description = getattr(target, "description", "")
        poster_url = str(target.cover.url) if hasattr(target, "cover") else None
        genre = getattr(target, "tags", "")

        if is_series:
            try:
                detail = TVSeriesDetails(target, session)
                content = await detail.get_content()
                res_data = content.get("resData", {})
                seasons_raw = res_data.get("resource", {}).get("seasons", [])
                for se in seasons_raw:
                    se_num = se.get("se")
                    if se_num is None:
                        continue
                    max_ep = se.get("maxEp", 0)
                    all_ep_str = (se.get("allEp") or "").strip()
                    if all_ep_str:
                        ep_list = [int(e) for e in all_ep_str.split(",") if e.strip().isdigit()]
                    elif max_ep > 0:
                        ep_list = list(range(1, max_ep + 1))
                    else:
                        ep_list = []
                    seasons_info.append({
                        "season": se_num,
                        "max_ep": max_ep,
                        "episodes": ep_list
                    })

                subject = res_data.get("subject", {})
                if subject:
                    if subject.get("description"):
                        description = subject["description"]
                    if isinstance(subject.get("cover"), dict) and subject["cover"].get("url"):
                        poster_url = str(subject["cover"]["url"])
                    subj_genre = subject.get("genre")
                    if subj_genre:
                        genre = ", ".join(subj_genre) if isinstance(subj_genre, list) else str(subj_genre)
            except Exception as e:
                logger.warning("Failed to extract TVSeriesDetails in get_media_info for '%s': %s", title, e)

        return {
            "title": target.title,
            "year": target.releaseDate.year,
            "poster_url": poster_url,
            "description": description,
            "genre": genre,
            "subject_id": target.subjectId,
            "seasons": seasons_info,
        }
    except Exception as exc:
        logger.error("Failed to fetch media info for %s: %s", title, exc)
        return {"title": title, "year": "Unknown"}
