"""Telegram administrator screens for artist import and listening review."""
from __future__ import annotations

import argparse
import asyncio
import logging
import re
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from aiogram import Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery, ForceReply, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message,
)

from backend.display_title import display_title
from backend import artist_album_review as album_review, artist_import as imports, database as db
from backend.artist_catalog import DURATION_TOLERANCE_MS, parse_artist_id
from backend.artist_catalog_store import AUTO_REVIEW_TOLERANCE_MS
from backend.config import ADMIN_ID
from backend.moderation_menu import render_panel
from backend.downloader import download_from_soundcloud_url, is_soundcloud_url
from backend import fkcensor

logger = logging.getLogger(__name__)
PREFIX = "yaimp"
REPLY_MARKER = re.compile(r"\nЗаявка FM #(\d+)\.(\d+)\Z")
ALBUM_REPLY_MARKER = re.compile(r"\nАльбом FM #(\d+)\.(\d+)\Z")
VERSION_MARKER = re.compile(r"\nВерсия FM #(\d+)\.(\d+)\Z")
ARTIST_PROMPT = "Ответьте на это сообщение ссылкой на артиста Яндекс Музыки или его числовым ID.\n"
ARTIST_PROMPT_MARKER = "Новый импорт артиста FreeDom Music"
DRAFT = {}
FETCHING = set()
REFILTER_DRAFT = {}
REFILTER_RUNNING = set()
AUTO_REVIEW_TOLERANCE_TEXT = f"{AUTO_REVIEW_TOLERANCE_MS / 1000:g}".replace(".", ",")
ALBUM_PAGE_SIZE = 8
ALBUM_UPLOAD_LOCK = asyncio.Lock()


@dataclass
class AlbumUpload:
    batch_id: int
    album_id: str
    result: album_review.UploadResult = field(default_factory=album_review.UploadResult)


album_upload: AlbumUpload | None = None
album_media_groups: dict[str, tuple[int, str]] = {}

def is_admin_private(event, chat) -> bool:
    return event.from_user is not None and event.from_user.id == ADMIN_ID and chat.type == "private"


def button(label: str, action: str, *parts) -> InlineKeyboardButton:
    data = ":".join([PREFIX, action, *map(str, parts)])
    return InlineKeyboardButton(text=label, callback_data=data)


def keyboard(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(row) for row in rows])


def short(text: str, size=150) -> str:
    return escape(text[:size] + ("…" if len(text) > size else ""))


async def show_batches(message: Message, *, edit=False, notice="") -> None:
    jobs = await imports.batches()
    rows = [[button(job["artist_name"][:45], "status", job["id"])] for job in jobs]
    rows.extend([
        [button("Новый импорт артиста", "new")],
        [InlineKeyboardButton(text="← К модерации", callback_data="admin_moderate")],
    ])
    await render_panel(
        message,
        (f"{notice}\n\n" if notice else "") + "<b>Импорт из Яндекс Музыки</b>\n"
        + ("Выберите партию, чтобы посмотреть ход поиска и разобрать кандидатов." if jobs else "Партий импорта пока нет."),
        markup=keyboard(*rows), edit=edit,
    )


async def command_import(message: Message, command: CommandObject) -> None:
    if not is_admin_private(message, message.chat):
        await message.answer("Команда доступна администратору в личном чате.")
        return
    args = (command.args or "").strip()
    if not args:
        await show_batches(message)
        return
    raw_id, _, name = args.partition("|")
    try:
        artist_id = parse_artist_id(raw_id)
    except argparse.ArgumentTypeError:
        await message.answer("Укажите ссылку на артиста Яндекс Музыки или его числовой ID.")
        return
    admin = message.from_user.id
    if admin in FETCHING:
        await message.answer("Предыдущий запрос каталога ещё выполняется.")
        return
    FETCHING.add(admin)
    DRAFT.pop(admin, None)
    try:
        progress = await message.answer("Читаю дискографию и список треков Яндекс Музыки…")
        try:
            plan = await asyncio.to_thread(imports.read_plan, artist_id, name.strip())
        except ValueError as exc:
            await progress.edit_text(short(str(exc), 350))
            return
        except Exception:
            logger.exception("Не удалось прочитать каталог Яндекс Музыки")
            await progress.edit_text("Яндекс Музыка недоступна или вернула неполные данные. Повторите команду позже.")
            return
        token = uuid4().hex[:16]
        DRAFT[admin] = (token, plan)
        search_sources = ("Бот проверит FkCensorData, затем SoundCloud и Hitmo. " if fkcensor.enabled()
                          else "Бот поищет аудио в SoundCloud и Hitmo. ")
        await progress.edit_text(
            f"<b>{short(plan.source_name)}</b> · Яндекс Музыка #{plan.artist_id}\n"
            f"Страница FreeDom Music — <b>{short(plan.local_name)}</b>\n"
            f"Релизов: {len(plan.releases)} · записей: {len(plan.tracks)}\n\n"
            f"{search_sources}"
            f"Допуск автомодерации по длительности — ±{AUTO_REVIEW_TOLERANCE_TEXT} с. "
            "Для треков с указанной версией (например, Live или Remix) нужно точное совпадение метаданных. "
            "Если трек уже в базе, "
            "файл обновится с сохранением лайков и позиций. Остальные записи появятся в очереди прослушивания.",
            reply_markup=keyboard(
                [button("Начать поиск аудио", "confirm", token), button("Отмена", "cancel", token)],
            ),
        )
    finally:
        FETCHING.discard(admin)


async def dashboard(message: Message, batch_id: int, *, edit=True, notice="") -> None:
    result = await imports.status(batch_id)
    if result is None:
        await render_panel(message, "Партия импорта не найдена.", edit=edit)
        return
    batch, counts = result
    queued, searching, found, missing, published, rejected, existing = (
        counts.get(state, 0) for state in ("queued", "searching", "found", "missing", "approved", "rejected", "existing")
    )
    text = (
        f"<b>{short(batch['artist_name'])} · импорт #{batch_id}</b>\n"
        f"Всего записей: {sum(counts.values())}\n"
        f"В очереди: {queued} · идёт поиск: {searching}\n"
        f"На прослушивание: {found} · нужен файл: {missing}\n"
        f"Опубликовано: {published} · уже в базе: {existing} · отклонено: {rejected}\n"
        f"Одобрено автоматически: {batch.get('auto_approved', 0)}\n"
        f"Не найдено для заявок альбома: {counts.get('unavailable', 0)} · отдельно: {counts.get('separate', 0)}"
    )
    if batch["waiting_for_review"]:
        text += f"\nЖдут решения в другой партии: {batch['waiting_for_review']}"
    if batch["paused"]:
        text += "\n\nПоиск приостановлен."
    rows = []
    albums = await album_review.flagged_albums(batch_id) if found or missing else []
    if len(albums) == 1:
        album = albums[0]
        rows.append([button(f"💿 {album['title'][:32]} · {album['pending']}/{album['total']}",
                            "album", batch_id, album["album_id"])])
    elif albums:
        rows.append([button(f"💿 Проблемные альбомы ({len(albums)})", "albums", batch_id, 0)])
    if found:
        rows.append([button(f"🎧 Прослушать ({found})", "found", batch_id, 0)])
    if batch.get("refilterable"):
        rows.append([button(f"Перепроверить скачанные ({batch['refilterable']})", "refilter", batch_id)])
    if missing:
        rows.append([button(f"Нужен файл ({missing})", "missing", batch_id, 0),
                     button("Повторить поиск", "retry", batch_id)])
    if rejected:
        rows.append([button(f"Отклонённые ({rejected})", "rejected", batch_id, 0)])
    if existing:
        rows.append([button(f"Уже в базе ({existing})", "existing_list", batch_id, 0)])
    if published:
        rows.append([button(f"Опубликованные ({published})", "approved", batch_id, 0)])
    controls = [button("Обновить", "status", batch_id)]
    if batch["paused"]:
        controls.append(button("Продолжить", "resume", batch_id))
    elif queued or searching:
        controls.append(button("Пауза", "pause", batch_id))
    rows.extend([controls, [button("Все импорты", "list")]])
    markup = keyboard(*rows)
    await render_panel(message, f"{notice}\n\n{text}" if notice else text, markup=markup, edit=edit)


async def show_albums(message: Message, batch_id: int, page: int) -> None:
    albums = await album_review.flagged_albums(batch_id)
    page = max(0, min(page, (len(albums) - 1) // ALBUM_PAGE_SIZE))
    offset = page * ALBUM_PAGE_SIZE
    rows = [[button(f"{album['pending']}/{album['total']} · {album['title'][:36]}", "album", batch_id,
                    album["album_id"])] for album in albums[offset:offset + ALBUM_PAGE_SIZE]]
    pagination = []
    if page:
        pagination.append(button("←", "albums", batch_id, page - 1))
    if offset + ALBUM_PAGE_SIZE < len(albums):
        pagination.append(button("→", "albums", batch_id, page + 1))
    if pagination:
        rows.append(pagination)
    rows.append([button("К партии", "status", batch_id)])
    text = ("Выберите альбом. В списке релизы, где ≥ половины треков ждут проверки."
            if albums else "Сейчас нет альбомов, где хотя бы половина треков ждёт проверки.")
    await render_panel(message, f"<b>Проблемные альбомы</b>\n{text}", markup=keyboard(*rows))


def album_panel(album: dict, tracks: list[dict], batch_id: int, album_id: str, notice: str = ""):
    pending = [row for row in tracks if row["state"] in {"found", "missing"}]
    supplied = sum(row["audio_source"] == "Telegram" for row in pending)
    rows = [[InlineKeyboardButton(text="Открыть альбом в Яндекс Музыке",
                                  url=f"https://music.yandex.ru/album/{album_id}")]]
    if len(pending) > supplied:
        rows.append([button("Прикрепить альбом", "album_upload", batch_id, album_id)])
    if supplied:
        rows.append([button(f"🎧 Прослушать загруженные MP3 ({supplied})", "album_review", batch_id, album_id, 0, 1)])
    publishable = sum(album_review.ready_to_publish(row) for row in pending)
    if publishable:
        rows.append([button(f"Опубликовать загруженные MP3 ({publishable})", "album_publish", batch_id, album_id)])
    if pending:
        rows.append([button(f"Разобрать всю очередь ({len(pending)})", "album_review", batch_id, album_id, 0)])
    rows.append([button("К альбомам", "albums", batch_id, 0), button("К партии", "status", batch_id)])
    text = (
        f"<b>{short(album['title'])}</b>\n"
        f"На модерации: {len(pending)} из {len(tracks)} · с MP3 от модератора: {supplied}"
    )
    needs_audio = [display_title(row["title"]) for row in pending if row["audio_source"] != "Telegram"]
    if needs_audio:
        text += "\n\n<b>Нужно подобрать аудио</b>"
        text += "".join(f"\n• {short(title, 100)}" for title in needs_audio[:8])
        if len(needs_audio) > 8:
            text += f"\nЕщё {len(needs_audio) - 8}"
    if notice:
        text += f"\n\n{notice}"
    return text, keyboard(*rows)


async def show_album(message: Message, batch_id: int, album_id: str, *, edit=True, notice="") -> None:
    album, tracks = await album_review.get_album(batch_id, album_id)
    text, markup = album_panel(album, tracks, batch_id, album_id, notice)
    await render_panel(message, text, markup=markup, edit=edit)


async def publish_uploaded_album(message: Message, batch_id: int, album_id: str, admin_id: int) -> None:
    _, tracks = await album_review.get_album(batch_id, album_id)
    ready = [row for row in tracks if album_review.ready_to_publish(row)]
    published = 0
    failed = []
    for row in ready:
        try:
            await imports.review(row["id"], row["attempt"], True, admin_id)
        except ValueError:
            failed.append(row["title"])
        except Exception:
            logger.exception("Не удалось опубликовать трек %s из альбома %s", row["id"], album_id)
            failed.append(row["title"])
        else:
            published += 1
    if not ready:
        notice = "Нет загруженных MP3, готовых к публикации."
    else:
        notice = f"Прикреплено и опубликовано: {published} из {len(ready)} загруженных треков."
    if failed:
        notice += "\nНе удалось опубликовать: " + ", ".join(short(display_title(title), 70) for title in failed[:5])
        if len(failed) > 5:
            notice += f" и ещё {len(failed) - 5}"
    await show_album(message, batch_id, album_id, notice=notice)


async def show_next_album_track(message: Message, batch_id: int, album_id: str, after: int, *,
                                notice="", uploaded_only=False) -> None:
    album, tracks = await album_review.get_album(batch_id, album_id)
    start = next((index + 1 for index, row in enumerate(tracks) if row["id"] == after), 0)
    item = next((row for row in tracks[start:] if row["state"] in {"found", "missing"}
                 and (not uploaded_only or row["audio_source"] == "Telegram")), None)
    if item is None and uploaded_only:
        notice = "\n".join(filter(None, (notice, "В этой очереди больше нет загруженных MP3.")))
    if notice or item is None:
        text, markup = album_panel(album, tracks, batch_id, album_id, notice)
        await render_panel(message, text, markup=markup)
    if item is not None:
        await review_card(message, item, notice=notice, album_id=album_id, uploaded_only=uploaded_only)


def format_duration(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02}" if seconds else "неизвестно"


def duration_difference(actual_ms, expected_ms) -> str:
    if actual_ms is None or not expected_ms:
        return ""
    return f" · разница {(actual_ms - expected_ms) / 1000:+.3f} с"


async def review_card(message: Message, item: dict, *, notice="", album_id: str | None = None,
                      uploaded_only=False) -> None:
    item_id, revision, batch_id = (item[key] for key in ("id", "attempt", "batch_id"))
    artist = short(item["artist"], 100)
    review_args = (item_id, revision, album_id) if album_id is not None else (item_id, revision)
    if uploaded_only:
        review_args += (1,)
    title = short(display_title(item["title"]), 135)
    caption = f"<b>{artist} — {title}</b>\n"
    if item["release_title"]:
        caption += f"Релиз: {short(item['release_title'], 90)}\n"
    caption += f'<a href="https://music.yandex.ru/track/{item["source_id"]}">Метаданные Яндекс Музыки</a>\n'
    expected = round((item["duration_ms"] or 0) / 1000)
    state = item["state"]
    rows = []
    alternative = await imports.get_alternative(item_id) if state == "found" else None
    alternative_available = alternative is not None and Path(alternative["file_path"]).is_file()
    if item["album_request_id"]:
        caption += f"Заявка из альбома №{item['album_request_id']}\n"
    if state in {"existing", "approved"}:
        next_action = "existing_list" if state == "existing" else state
        compare = ([button("Искать аудио для сравнения", "compare", item_id, revision)],) if not item["album_request_id"] else ()
        await render_panel(message, caption + f"Аудио в базе · #{item['track_id']}", markup=keyboard(
            *compare, [button("Следующий", next_action, batch_id, item_id), button("К партии", "status", batch_id)],
        ))
        return
    if state == "rejected":
        if await imports.duplicate_candidates(item):
            rows.append([button("Проверить трек из базы", "existing", item_id, revision)])
        rows.append([button("Следующий", state, batch_id, item_id), button("К партии", "status", batch_id)])
        await render_panel(message, caption + "Файл из импорта отклонён.", markup=keyboard(*rows))
        return
    if state == "found" and item["file_path"] and Path(item["file_path"]).is_file():
        source = "MP3 от модератора" if item["audio_source"] == "Telegram" else short(item["audio_source"])
        link = item["source_url"]
        if link and link.startswith(("https://", "http://")):
            source = f'<a href="{escape(link, quote=True)}">{source}</a>'
        actual = item["duration"] or 0
        caption += (
            f"Аудио: {source} · {item['bitrate']} кбит/с\n"
            f"Длительность: {format_duration(actual)} · Яндекс: {format_duration(expected)}"
            f"{duration_difference(item.get('audio_duration_ms'), item['duration_ms'])}\n"
        )
        delta = abs(item["audio_duration_ms"] - item["duration_ms"]) if (
            item.get("audio_duration_ms") and item["duration_ms"]
        ) else None
        if item["issue"]:
            duration_issue = f"Длительность за пределами допуска ±{AUTO_REVIEW_TOLERANCE_TEXT} с. Сверьте версию."
            if delta is not None and delta <= AUTO_REVIEW_TOLERANCE_MS:
                duration_issue = f"Длительность укладывается в новый допуск ±{AUTO_REVIEW_TOLERANCE_TEXT} с."
            issues = {
                "unknown_duration": "Длительность в Яндексе неизвестна.",
                "unconfirmed_metadata": "Источник не подтвердил полное совпадение названия, исполнителя и версии.",
                "duration_difference": duration_issue,
                "hitmo_unavailable": "Разница больше 30 с, альтернативу на Hitmo найти не удалось.",
                "auto_error": "Автоодобрение не завершилось. Проверьте трек вручную.",
            }
            caption += f"⚠️ {short(issues.get(item['issue'], item['issue']), 220)}\n"
        elif delta is not None and delta > AUTO_REVIEW_TOLERANCE_MS:
            caption += f"⚠️ Разница превышает ±{AUTO_REVIEW_TOLERANCE_TEXT} с. Сверьте версию.\n"
        caption += "\nПрослушайте полную запись и проверьте, есть ли запики."
        if not item["compare_existing"]:
            rows.append([button(f"✅ Одобрить {item['audio_source']}" if alternative_available else "✅ Одобрить",
                                "approve", *review_args)])
        if not item["album_request_id"]:
            rows.append([button("Опубликовать как отдельную версию", "separate", item_id, revision)])
        media = FSInputFile(item["file_path"], filename=f"track-{item_id}.mp3")
    else:
        reasons = {
            "not_found": "Подходящий MP3 не найден", "wrong_version": "Найденная версия не совпала по длительности",
            "error": "Источники не дали пригодный MP3", "network": "Ошибка доступа к источнику",
        }
        problem = ("Подготовленный MP3 отсутствует" if state == "found"
                   else short(reasons.get(item["issue"], item["issue"] or "Подходящий MP3 не найден"), 150))
        caption += f"{problem}.\nЯндекс: {format_duration(expected)}"
        media = None
    if alternative_available:
        await message.answer_audio(
            FSInputFile(alternative["file_path"], filename=f"track-{item_id}-hitmo.mp3"),
            caption=(f"Вариант Hitmo · {artist} — {title}\n"
                     f"Длительность: {format_duration(alternative['duration'])}"
                     f"{duration_difference(alternative['duration_ms'], item['duration_ms'])}"),
            title=display_title(item["title"])[:64], performer=item["artist"][:64],
        )
        if not item["compare_existing"]:
            hitmo_button = button("✅ Одобрить Hitmo", "approve_hitmo", *review_args)
            if media:
                rows[0].append(hitmo_button)
            else:
                rows.append([hitmo_button])
    if album_id is not None:
        next_args = (batch_id, album_id, item_id, 1) if uploaded_only else (batch_id, album_id, item_id)
        navigation = [button("Следующий", "album_review", *next_args),
                      button("К альбому", "album", batch_id, album_id)]
    else:
        navigation = [button("Следующий", state, batch_id, item_id), button("К партии", "status", batch_id)]
    rows.extend([
        [button("Прикрепить замену" if media else "Прикрепить MP3 или ссылку", "manual", item_id, revision),
         button("Отклонить", "reject", *review_args)],
        navigation,
    ])
    if media and item["audio_source"] == "SoundCloud" and alternative is None:
        rows.insert(1, [button("Искать другую версию на Hitmo", "hitmo", item_id, revision)])
    if await imports.duplicate_candidates(item):
        rows.insert(1 if media else 0, [button("Проверить трек из базы", "existing", item_id, revision)])
    if media:
        await message.answer_audio(
            media, caption=caption, title=display_title(item["title"])[:64], performer=item["artist"][:64],
            reply_markup=keyboard(*rows),
        )
    else:
        await render_panel(message, f"{notice}\n\n{caption}" if notice else caption, markup=keyboard(*rows))


async def show_next(message: Message, batch_id: int, state: str, after: int, *, notice="") -> None:
    item = await imports.next_review(batch_id, state, after)
    if notice or item is None:
        await dashboard(message, batch_id, notice=notice)
    if item is not None:
        await review_card(message, item, notice=notice)


async def show_existing_track(message: Message, item_id: int, revision: int, track_id: int | None = None) -> None:
    item = await imports.get_item(item_id)
    if not item or item["attempt"] != revision or item["state"] not in {"found", "missing", "rejected"}:
        raise ValueError("Заявка уже изменилась. Откройте её заново.")
    candidates = await imports.duplicate_candidates(item, track_id)
    if not candidates:
        raise ValueError("Похожих одобренных записей в базе не найдено.")
    if len(candidates) > 1:
        rows = [[button(f"#{track['id']} · {display_title(track['title'])[:35]} · {format_duration(track['duration'])}",
                        "existing", item_id, revision, track["id"])] for track in candidates[:8]]
        rows.append([button("К партии", "status", item["batch_id"])])
        await render_panel(message, "Выберите запись из базы, которую хотите сравнить.", markup=keyboard(*rows))
        return

    old = candidates[0]
    source = short(old["source"] or "неизвестно", 50)
    if (old["source_url"] or "").startswith(("https://", "http://")):
        source = f'<a href="{escape(old["source_url"], quote=True)}">{source}</a>'
    text = (
        f"<b>Из базы · #{old['id']}</b>\n{short(old['artist'])} — {short(display_title(old['title']))}\n"
        f"Длительность: {format_duration(old['duration'])} · {old['bitrate'] or '—'} кбит/с\n"
        f"Источник: {source} · {short(old['quality_status'] or 'неизвестно', 40)}"
    )
    rows = [[button("Привязать трек из базы", "link", item_id, revision, old["id"])]]
    if item["state"] == "found" and item["file_path"] and Path(item["file_path"]).is_file() and not item["album_request_id"]:
        source = short(item["audio_source"], 50)
        if (item["source_url"] or "").startswith(("https://", "http://")):
            source = f'<a href="{escape(item["source_url"], quote=True)}">{source}</a>'
        actual = item["duration"] or 0
        expected = round((item["duration_ms"] or 0) / 1000)
        duration_note = f"Длительность: {format_duration(actual)} · Яндекс: {format_duration(expected)}\n"
        if actual and expected and abs(actual - expected) * 1000 > DURATION_TOLERANCE_MS:
            duration_note += f"⚠️ Разница с Яндекс Музыкой — {abs(actual - expected)} с. Сверьте версию.\n"
        await message.answer_audio(FSInputFile(item["file_path"]), caption=(
            f"<b>Новое аудио</b>\n{short(item['artist'])} — {short(display_title(item['title']))}\n"
            f"{duration_note}{item['bitrate']} кбит/с · Источник: {source}\n"
            "Прослушайте обе версии и проверьте, есть ли запики."
        ), title=display_title(item["title"])[:64], performer=item["artist"][:64])
        rows.append([button("Подтвердить замену аудио в существующем треке", "replace",
                            item_id, revision, old["id"], old["media_revision"])])
    markup = keyboard(*rows)
    path = Path(old["file_path"])
    if path.stat().st_size <= imports.MAX_AUDIO_BYTES:
        await message.answer_audio(
            FSInputFile(path), caption=text, reply_markup=markup,
            title=display_title(old["title"])[:64], performer=old["artist"][:64],
        )
    else:
        bot = await message.bot.me()
        rows.insert(0, [InlineKeyboardButton(text="Прослушать в Mini App",
                                            url=f"https://t.me/{bot.username}/app?startapp=track_{old['id']}")])
        await render_panel(message, text, markup=keyboard(*rows))


async def hide_buttons(message: Message) -> None:
    try:
        await message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass


async def refilter_action(message: Message, admin: int, action: str, value: str) -> None:
    if admin in REFILTER_RUNNING:
        raise ValueError("Повторная проверка уже выполняется.")
    if action == "refilter":
        REFILTER_DRAFT.pop(admin, None)
        batch_id = int(value)
        REFILTER_RUNNING.add(admin)
        try:
            progress = await render_panel(message, "Проверяю уже скачанные файлы и метаданные. Это может занять несколько минут.")
            ready, total, unavailable = await imports.preview_refilter(batch_id)
            text = (
                f"<b>Повторная проверка импорта #{batch_id}</b>\n"
                f"Подходят по новым правилам: {len(ready)} из {total}\n"
                f"Из проверенных останутся на прослушивании: {total - len(ready)}"
            )
            if unavailable:
                text += f"\nИз них не удалось проверить: {unavailable}"
            if not ready:
                await progress.edit_text(text, reply_markup=keyboard([button("К партии", "status", batch_id)]))
                return
            token = uuid4().hex[:16]
            REFILTER_DRAFT[admin] = (token, batch_id, ready)
            await progress.edit_text(text, reply_markup=keyboard(
                [button(f"Одобрить ({len(ready)})", "refilter_apply", token),
                 button("Отмена", "refilter_cancel", token)],
            ))
        finally:
            REFILTER_RUNNING.discard(admin)
        return
    draft = REFILTER_DRAFT.get(admin)
    if not draft or draft[0] != value:
        raise ValueError("Предпросмотр устарел. Откройте партию и повторите проверку.")
    _, batch_id, ready = REFILTER_DRAFT.pop(admin)
    if action == "refilter_cancel":
        await dashboard(message, batch_id, notice="Одобрение отменено.")
        return
    REFILTER_RUNNING.add(admin)
    try:
        user = await db.get_user(admin)
        if not user:
            raise ValueError("Сначала зарегистрируйтесь командой /start.")
        progress = await render_panel(message, f"Публикую одобренные записи ({len(ready)})…")
        approved = await imports.apply_refilter(batch_id, ready, int(user["id"]))
        await dashboard(progress, batch_id, notice=f"Одобрено по новым правилам: {approved} из {len(ready)}.")
    finally:
        REFILTER_RUNNING.discard(admin)


async def action_import(callback: CallbackQuery) -> None:
    message = callback.message
    if not isinstance(message, Message) or not is_admin_private(callback, message.chat):
        await callback.answer("Только для администратора в личном чате.", show_alert=True)
        return
    action, *args = callback.data.split(":")[1:]
    admin = callback.from_user.id
    await callback.answer()
    try:
        if action in {"confirm", "cancel"}:
            draft = DRAFT.get(admin)
            if not draft or draft[0] != args[0]:
                await show_batches(message, edit=True, notice="Предпросмотр устарел. Запустите импорт заново.")
                return
            DRAFT.pop(admin)
            if action == "confirm":
                batch_id = await asyncio.to_thread(imports.enqueue_plan, draft[1], auto_review=True)
                await dashboard(message, batch_id)
            else:
                await show_batches(message, edit=True, notice="Импорт отменён.")
        elif action == "list":
            await show_batches(message, edit=True)
        elif action == "new":
            await message.answer(
                ARTIST_PROMPT + "Для другого имени страницы добавьте <code>| Имя страницы</code>.\n"
                + ARTIST_PROMPT_MARKER, reply_markup=ForceReply(),
            )
        elif action == "status":
            await dashboard(message, int(args[0]), edit=True)
        elif action == "albums":
            await show_albums(message, int(args[0]), int(args[1]))
        elif action == "album":
            await show_album(message, int(args[0]), args[1])
        elif action == "album_upload":
            await start_album_upload(message, int(args[0]), args[1])
        elif action == "album_review":
            await show_next_album_track(message, int(args[0]), args[1], int(args[2]), uploaded_only=len(args) == 4)
        elif action == "album_publish":
            user = await db.get_user(admin)
            if not user:
                raise ValueError("Сначала зарегистрируйтесь командой /start.")
            await publish_uploaded_album(message, int(args[0]), args[1], int(user["id"]))
        elif action == "album_done":
            await finish_album_upload(message, int(args[0]), args[1])
        elif action in {"refilter", "refilter_apply", "refilter_cancel"}:
            await refilter_action(message, admin, action, args[0])
        elif action in {"pause", "resume", "retry"}:
            await imports.control_batch(int(args[0]), action)
            await dashboard(message, int(args[0]), edit=True)
        elif action in {"found", "missing", "rejected", "existing_list", "approved"}:
            if action == "existing_list":
                action = "existing"
            await show_next(message, int(args[0]), action, int(args[1]))
        elif action == "existing":
            await show_existing_track(message, int(args[0]), int(args[1]), int(args[2]) if len(args) == 3 else None)
        elif action == "hitmo":
            batch_id = await imports.search_hitmo_instead(int(args[0]), int(args[1]))
            await hide_buttons(message)
            await dashboard(message, batch_id, notice="Поиск другой версии на Hitmo поставлен в очередь.")
        elif action == "compare":
            batch_id = await imports.queue_comparison(int(args[0]), int(args[1]))
            await hide_buttons(message)
            await dashboard(message, batch_id, notice="Поиск аудио для сравнения поставлен в очередь.")
        elif action == "separate":
            item = await imports.get_item(int(args[0]))
            if not item or item["attempt"] != int(args[1]) or item["state"] != "found" or item["album_request_id"]:
                raise ValueError("Заявка уже изменилась. Откройте её заново.")
            await message.answer(
                "Ответьте названием версии, например Live или Acoustic. Бот добавит его к названию трека "
                "и опубликует отдельную запись."
                f"\nВерсия FM #{item['id']}.{item['attempt']}", reply_markup=ForceReply(),
            )
        elif action in {"approve", "approve_hitmo", "reject", "link", "replace"}:
            user = await db.get_user(admin)
            if not user:
                raise ValueError("Сначала зарегистрируйтесь командой /start.")
            before = await imports.get_item(int(args[0]))
            item = await imports.review(int(args[0]), int(args[1]), action != "reject", int(user["id"]),
                                        existing_track_id=int(args[2]) if action in {"link", "replace"} else None,
                                        media_revision=int(args[3]) if action == "replace" else None,
                                        use_hitmo=action == "approve_hitmo")
            if message.audio:
                await hide_buttons(message)
            if item["replaced"]:
                notice = "Аудио в существующем треке заменено."
            elif item["reused"]:
                notice = "Трек из базы привязан к релизам."
            else:
                notice = "Трек опубликован." if action != "reject" else "Запись отклонена."
            if action in {"approve", "approve_hitmo", "reject"} and len(args) >= 3:
                await show_next_album_track(message, item["batch_id"], args[2], item["id"],
                                            notice=notice, uploaded_only=len(args) == 4)
            else:
                state = "missing" if before and before["state"] == "missing" else "found"
                await show_next(message, item["batch_id"], state, item["id"], notice=notice)
        elif action == "manual":
            item = await imports.get_item(int(args[0]))
            if not item or item["attempt"] != int(args[1]) or item["state"] not in {"found", "missing"}:
                raise ValueError("Заявка уже изменилась. Откройте её заново.")
            await message.answer(
                f"Ответьте на это сообщение MP3-файлом или ссылкой на SoundCloud.\n"
                f"<b>{short(item['artist'])} — {short(display_title(item['title']))}</b>\n"
                f'<a href="https://music.yandex.ru/track/{item["source_id"]}">Открыть трек в Яндекс Музыке</a>\n'
                f"Заявка FM #{item['id']}.{item['attempt']}",
                reply_markup=ForceReply(),
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
    except ValueError as exc:
        await render_panel(message, short(str(exc), 350),
                           markup=keyboard([button("К партиям", "list")]))
    except Exception:
        logger.exception("Ошибка в меню импорта артиста")
        await render_panel(message, "Не удалось выполнить действие. Откройте партию повторно.",
                           markup=keyboard([button("К партиям", "list")]))


def is_artist_prompt_reply(message: Message) -> bool:
    reply = message.reply_to_message
    return bool(is_admin_private(message, message.chat) and message.text and reply and reply.from_user
                and reply.from_user.id == message.bot.id
                and (reply.text or "").endswith("\n" + ARTIST_PROMPT_MARKER))


async def handle_artist_prompt_reply(message: Message) -> None:
    await command_import(message, CommandObject(prefix="/", command="import_artist_yandex", args=message.text))


def album_upload_controls(batch_id: int, album_id: str) -> InlineKeyboardMarkup:
    return keyboard([button("Закончить загрузку", "album_done", batch_id, album_id)])


async def start_album_upload(message: Message, batch_id: int, album_id: str) -> None:
    global album_upload
    async with ALBUM_UPLOAD_LOCK:
        album, tracks = await album_review.get_album(batch_id, album_id)
        if not any(row["state"] in {"found", "missing"} and row["audio_source"] != "Telegram" for row in tracks):
            await show_album(message, batch_id, album_id, notice="Все ожидающие треки уже получили MP3.")
            return
        await render_panel(message, f"<b>{short(album['title'])}</b>\nЖду файлы альбома.",
                           markup=album_upload_controls(batch_id, album_id))
        await message.answer(
            "Откройте альбом и скачайте его целиком. Ответьте на это сообщение ZIP до 20 МБ "
            "или выделите сразу несколько MP3 и отправьте их как файлы (до 20 МБ на файл). "
            "Большой ZIP можно распаковать и отправить MP3 несколькими группами. "
            "Когда файлы появятся в итогах, нажмите «Закончить загрузку».\n"
            f'<a href="https://music.yandex.ru/album/{album_id}">Открыть альбом в Яндекс Музыке</a>\n'
            f"Альбом FM #{batch_id}.{album_id}",
            reply_markup=ForceReply(), link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        album_upload = AlbumUpload(batch_id, album_id)


def album_upload_target(message: Message) -> tuple[int, str] | None:
    reply = message.reply_to_message
    if reply:
        if not reply.from_user or reply.from_user.id != message.bot.id:
            return None
        marker = ALBUM_REPLY_MARKER.search(reply.text or "")
        return (int(marker[1]), marker[2]) if marker else None
    if message.media_group_id:
        if message.media_group_id in album_media_groups:
            return album_media_groups[message.media_group_id]
        if album_upload:
            return album_upload.batch_id, album_upload.album_id
    return None


def album_upload_name(message: Message) -> str:
    if message.audio:
        return message.audio.file_name or f"{message.audio.title or 'audio'}.mp3"
    return (message.document.file_name or "") if message.document else ""


def is_album_upload(message: Message) -> bool:
    return bool(is_admin_private(message, message.chat)
                and Path(album_upload_name(message)).suffix.lower() in {".mp3", ".zip"}
                and album_upload_target(message))


def album_upload_summary(result: album_review.UploadResult) -> str:
    lines = [
        f"Прикреплено на прослушивание: {len(result.attached)}",
        f"Пропущено уже обработанных или ранее загруженных: {len(result.ignored)}",
        f"Нужно разобрать вручную: {len(result.uncertain)}",
    ]
    if result.attached:
        lines.append("Последние прикреплённые: " + ", ".join(short(display_title(title), 60) for title in result.attached[-4:]))
    for filename, issue in result.uncertain[-8:]:
        lines.append(f"• {short(filename, 80)} — {short(issue, 130)}")
    return "\n".join(lines)


async def handle_album_upload(message: Message) -> None:
    global album_upload
    target = album_upload_target(message)
    if target is None:
        return
    if message.media_group_id:
        album_media_groups[message.media_group_id] = target
        if len(album_media_groups) > 32:
            album_media_groups.pop(next(iter(album_media_groups)))
    batch_id, album_id = target
    file = message.audio or message.document
    markup = album_upload_controls(batch_id, album_id)
    async with ALBUM_UPLOAD_LOCK:
        if album_upload is None or (album_upload.batch_id, album_upload.album_id) != target:
            album_upload = AlbumUpload(batch_id, album_id)
        try:
            if file.file_size and file.file_size > album_review.TELEGRAM_DOWNLOAD_LIMIT:
                raise ValueError("Telegram позволяет боту принять до 20 МБ за файл. "
                                 "Распакуйте ZIP и отправьте MP3 группой.")
            name = album_upload_name(message)
            await render_panel(message, f"Сопоставляю MP3 из файла «{short(name, 100)}»…", markup=markup, edit=False)
            with TemporaryDirectory(prefix="fm-album-") as folder:
                upload = Path(folder) / "upload"
                await message.bot.download(file, destination=upload)
                result = await album_review.attach_files(upload, name, batch_id, album_id)
            album_upload.result.attached.extend(result.attached)
            album_upload.result.ignored.extend(result.ignored)
            album_upload.result.uncertain.extend(result.uncertain)
            notice = album_upload_summary(album_upload.result)
        except ValueError as exc:
            notice = short(str(exc), 300)
        except Exception:
            logger.exception("Ошибка загрузки альбома %s в партии %s", album_id, batch_id)
            notice = "Не удалось принять файл. Повторите отправку или пришлите MP3 отдельными файлами."
        await render_panel(message, notice, markup=markup, edit=False)


async def finish_album_upload(message: Message, batch_id: int, album_id: str) -> None:
    global album_upload
    async with ALBUM_UPLOAD_LOCK:
        notice = ""
        if album_upload and (album_upload.batch_id, album_upload.album_id) == (batch_id, album_id):
            notice = album_upload_summary(album_upload.result)
            album_upload = None
        await show_album(message, batch_id, album_id, notice=notice)


def is_import_reply(message: Message) -> bool:
    reply = message.reply_to_message
    return bool(is_admin_private(message, message.chat) and reply and reply.from_user
                and reply.from_user.id == message.bot.id
                and ((VERSION_MARKER.search(reply.text or "") and message.text)
                     or (REPLY_MARKER.search(reply.text or "") and (message.audio or message.document or message.text))))


async def handle_import_reply(message: Message) -> None:
    version = VERSION_MARKER.search(message.reply_to_message.text)
    if version:
        user = await db.get_user(message.from_user.id)
        try:
            item = await imports.review(*map(int, version.groups()), True, user["id"], version_label=message.text)
        except ValueError as exc:
            await message.answer(short(str(exc), 350))
            return
        await dashboard(message, item["batch_id"], edit=False,
                        notice=f"Опубликована отдельная версия «{short(display_title(item['title']))}».")
        return
    match = REPLY_MARKER.search(message.reply_to_message.text)
    item_id, revision = map(int, match.groups())
    item = await imports.get_item(item_id)
    if not item or item["attempt"] != revision or item["state"] not in {"found", "missing"}:
        await message.answer("Заявка уже изменилась. Откройте её заново.")
        return
    file = message.audio or message.document
    if not file and not is_soundcloud_url((message.text or "").strip()):
        await message.answer("Пришлите MP3 или ссылку на SoundCloud ответом на исходное сообщение.")
        return
    path = imports.staged_path(item_id)
    keep = False
    markup = keyboard([button("К партии", "status", item["batch_id"])])
    try:
        await render_panel(message, "Подготавливаю замену для прослушивания…", edit=False)
        if file:
            if file.file_size and file.file_size > imports.MAX_AUDIO_BYTES:
                raise ValueError("MP3 слишком большой для отправки на прослушивание.")
            await message.bot.download(file, destination=path)
            source, url = "Telegram", None
        else:
            url = message.text.strip()
            candidate, _, audio_url = await download_from_soundcloud_url(
                url, item["artist"], item["title"], uploads_dir=path.parent,
            )
            if not candidate:
                raise ValueError("SoundCloud не вернул полный MP3. Пришлите другой файл или ссылку.")
            Path(candidate).replace(path)
            source, url = "SoundCloud", audio_url if audio_url and is_soundcloud_url(audio_url) else url
        audio = await asyncio.to_thread(imports.prepare_audio, path, item, source, url)
        await imports.replace_candidate(item, audio)
        keep = True
        updated = await imports.get_item(item_id)
        if updated and updated["state"] == "found":
            await dashboard(message, item["batch_id"], edit=False, notice="Замена готова к прослушиванию.")
            await review_card(message, updated)
    except asyncio.CancelledError:
        keep = True
        raise
    except ValueError as exc:
        await render_panel(message, short(str(exc), 350), markup=markup, edit=False)
    except Exception:
        logger.exception("Не удалось прикрепить аудио к заявке %s", item_id)
        await render_panel(message, "Не удалось добавить замену. Повторите отправку ответом на исходное сообщение.",
                           markup=markup, edit=False)
    finally:
        if not keep:
            imports.remove_staged(path)


def register(dispatcher: Dispatcher) -> None:
    dispatcher.message.register(command_import, Command("import_artist_yandex"))
    dispatcher.message.register(handle_artist_prompt_reply, is_artist_prompt_reply)
    dispatcher.message.register(handle_album_upload, is_album_upload)
    dispatcher.message.register(handle_import_reply, is_import_reply)
    dispatcher.callback_query.register(action_import, F.data.startswith(PREFIX + ":"))
