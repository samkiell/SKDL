"""
/series <title> <season> <episode> command handler — direct series episode download.
"""

from __future__ import annotations

import logging

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from services.moviebox import get_episode
from services.link import generate_id, build_url
from services.supabase import save_media
from services.session import clear_session

logger = logging.getLogger(__name__)
from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from services.moviebox import get_episode
from services.link import generate_id, build_url
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from services.supabase import save_media
from services.session import clear_session

import time
from services.logger import log_event

logger = logging.getLogger(__name__)
router = Router()


def format_size(size_bytes: int | float | None) -> str:
    """Format bytes to human-readable size string (e.g. 2.9 GB, 636 MB)."""
    if not size_bytes:
        return ""
    try:
        b = float(size_bytes)
        if b <= 0:
            return ""
        if b >= 1024 ** 3:
            return f"{b / (1024 ** 3):.1f} GB"
        if b >= 1024 ** 2:
            return f"{b / (1024 ** 2):.0f} MB"
        if b >= 1024:
            return f"{b / 1024:.0f} KB"
        return f"{int(b)} B"
    except Exception:
        return ""


class SeriesStates(StatesGroup):
    waiting_for_season = State()
    waiting_for_episode = State()

async def process_series_delivery(message: Message, title: str, season: int, episode: int):
    """Helper to handle the actual search and delivery logic."""
    start_time = time.monotonic()
    status_msg = await message.answer(
        f"🔍 Searching for **{title}** S{season}E{episode}...", 
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove()
    )

    try:
        result = await get_episode(title, season, episode)

        link_id = generate_id()
        link_url = build_url(link_id)

        await save_media(
            link_id=link_id,
            title=result["title"],
            cdn_url=result["cdn_url"],
            media_type="series",
            quality=result["quality"],
            season=result["season"],
            episode=result["episode"],
            requested_by=message.from_user.id,
            subject_id=result["subject_id"],
            imdb_id=result.get("imdb_id"),
            poster_url=result.get("poster_url"),
            description=result.get("description"),
            size=result.get("size"),
        )

        elapsed_ms = int((time.monotonic() - start_time) * 1000)
        log_event(
            user_id=message.from_user.id,
            username=message.from_user.username,
            display_name=message.from_user.full_name,
            action="download_series",
            query=f"{title} S{season}E{episode}",
            result_title=result["title"],
            result_found=True,
            duration_ms=elapsed_ms,
        )

        size_str = format_size(result.get("size"))
        quality_line = f"{result['quality']} • {size_str}" if size_str else result["quality"]
        reply = (
            f"📺 **{result['title']} S{result['season']}E{result['episode']}**\n"
            f"Quality: {quality_line}\n\n"
            f"📥 {link_url}\n"
            f"⏳ Link expires in 6 hours"
        )

        # Build subtitle button
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📥 Download Subtitles", callback_data=f"sb:{link_id}")]
        ])

        await status_msg.edit_text(reply, parse_mode="Markdown", reply_markup=kb)

        # Attempt direct file delivery
        try:
            from aiogram.types import URLInputFile
            from moviebox_api.v1.constants import DOWNLOAD_REQUEST_HEADERS
            file_name = f"{result['title']} S{result['season']}E{result['episode']} {result['quality']} - SKDL(skdl.samkiel.dev).mp4"
            await message.answer_document(
                URLInputFile(str(result["cdn_url"]), filename=file_name, headers=DOWNLOAD_REQUEST_HEADERS),
                caption=f"📺 {result['title']} S{result['season']}E{result['episode']}"
            )
        except Exception as e:
            logger.warning("Direct file delivery failed: %s", e)

    except Exception as exc:
        logger.error("Series search failed for '%s' S%dE%d: %s", title, season, episode, exc)
        elapsed_ms = int((time.monotonic() - start_time) * 1000)
        
        is_not_found = "No results found" in str(exc) or "Could not resolve" in str(exc)
        
        log_event(
            user_id=message.from_user.id,
            username=message.from_user.username,
            display_name=message.from_user.full_name,
            action="not_found" if is_not_found else "error",
            query=f"{title} S{season}E{episode}",
            result_found=False,
            error_message=None if is_not_found else str(exc),
            duration_ms=elapsed_ms,
        )

        await status_msg.edit_text(
            f"❌ Couldn't find **{title}** S{season}E{episode}. Check the details and try again.",
            parse_mode="Markdown",
        )

@router.message(Command("series"))
async def cmd_series(message: Message, state: FSMContext) -> None:
    """Handle /series — starts interactive flow or processes one-shot command."""
    args = message.text.strip().split()

    # One-shot case: /series Title 2 3
    if len(args) >= 4:
        try:
            episode = int(args[-1])
            season = int(args[-2])
            title = " ".join(args[1:-2])
            await process_series_delivery(message, title, season, episode)
            return
        except ValueError:
            pass # Fallback to interactive if parse fails

    # Interactive flow
    title = " ".join(args[1:])
    if not title:
        await message.answer("🍿 Which series are we watching? (e.g. `/series Fleabag`)", parse_mode="Markdown")
        return

    from services.moviebox import get_media_info
    info = await get_media_info(title, is_series=True)
    seasons_info = info.get("seasons", [])
    resolved_title = info.get("title", title)

    await state.update_data(title=resolved_title, seasons_info=seasons_info)
    await state.set_state(SeriesStates.waiting_for_season)
    
    if seasons_info:
        keyboard = []
        current_row = []
        for s in seasons_info:
            current_row.append(KeyboardButton(text=str(s["season"])))
            if len(current_row) == 3:
                keyboard.append(current_row)
                current_row = []
        if current_row:
            keyboard.append(current_row)
        kb = ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True, one_time_keyboard=True)
    else:
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="1"), KeyboardButton(text="2"), KeyboardButton(text="3")]],
            resize_keyboard=True,
            one_time_keyboard=True
        )
    
    await message.answer(
        f"🎬 **{resolved_title}**! Love it.\nWhich season are we aiming for? (Tap below)",
        reply_markup=kb,
        parse_mode="Markdown"
    )

@router.message(SeriesStates.waiting_for_season)
async def handle_season(message: Message, state: FSMContext):
    """Capture season and ask for episode."""
    try:
        season = int(message.text)
        await state.update_data(season=season)
        await state.set_state(SeriesStates.waiting_for_episode)
        
        data = await state.get_data()
        seasons_info = data.get("seasons_info", [])
        selected = next((s for s in seasons_info if s.get("season") == season), None)
        episodes = selected.get("episodes", []) if selected else []

        if episodes:
            keyboard = []
            current_row = []
            for ep in episodes:
                current_row.append(KeyboardButton(text=str(ep)))
                if len(current_row) == 4:
                    keyboard.append(current_row)
                    current_row = []
            if current_row:
                keyboard.append(current_row)
            kb = ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True, one_time_keyboard=True)
        else:
            kb = ReplyKeyboardMarkup(
                keyboard=[
                    [KeyboardButton(text="1"), KeyboardButton(text="2"), KeyboardButton(text="3")],
                    [KeyboardButton(text="4"), KeyboardButton(text="5"), KeyboardButton(text="6")]
                ],
                resize_keyboard=True,
                one_time_keyboard=True
            )

        await message.answer(
            f"⚡️ Nice. Season {season} it is!\nAnd which episode are we diving into?",
            reply_markup=kb
        )
    except ValueError:
        await message.answer("⚠️ Oops! Send me a number for the season.")

@router.message(SeriesStates.waiting_for_episode)
async def handle_episode(message: Message, state: FSMContext):
    """Capture episode and start delivery."""
    try:
        episode = int(message.text)
        data = await state.get_data()
        title = data['title']
        season = data['season']
        
        await state.clear()
        await process_series_delivery(message, title, season, episode)
    except ValueError:
        await message.answer("⚠️ Oops! Send me a number for the episode.")
