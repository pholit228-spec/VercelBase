"""
Small compatibility facade for the old synchronous bot.py.

Telegram transport is aiogram 3.x. The legacy handler functions remain
synchronous so the 3.6 MB bot does not need a risky manual rewrite.
"""

from __future__ import annotations

import asyncio
import io
import os
import traceback
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable

from aiogram import Bot as AiogramBot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    URLInputFile,
    Update,
)


class _ApiHelper:
    RETRY_ON_ERROR = True
    MAX_RETRIES = 4


apihelper = _ApiHelper()


class _Types:
    Update = Update


types = _Types()


@dataclass
class _MessageHandler:
    func: Callable[[Any], bool] | None = None
    commands: list[str] | None = None
    regexp: str | None = None
    content_types: list[str] | None = None
    chat_types: list[str] | None = None
    handler: Callable[[Any], Any] | None = None


@dataclass
class _CallbackHandler:
    func: Callable[[Any], bool] | None = None
    handler: Callable[[Any], Any] | None = None


@dataclass
class _ChatMemberHandler:
    handler: Callable[[Any], Any] | None = None


class TeleBot:
    """Legacy-shaped facade backed entirely by aiogram.Bot."""

    def __init__(self, token: str, *args, **kwargs):
        self.token = token
        self._bot: AiogramBot | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._message_handlers: list[_MessageHandler] = []
        self._channel_post_handlers: list[_MessageHandler] = []
        self._callback_handlers: list[_CallbackHandler] = []
        self._chat_member_handlers: list[_ChatMemberHandler] = []

    def bind(self, bot: AiogramBot, loop: asyncio.AbstractEventLoop) -> None:
        self._bot = bot
        self._loop = loop

    def _require_bound(self) -> tuple[AiogramBot, asyncio.AbstractEventLoop]:
        if self._bot is None or self._loop is None:
            raise RuntimeError("aiogram bot is not bound to the current webhook loop")
        return self._bot, self._loop

    def _run(self, coro):
        _, loop = self._require_bound()
        if loop.is_closed():
            raise RuntimeError("webhook event loop is closed")
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=50)

    def message_handler(self, **kwargs):
        def decorator(fn):
            commands = kwargs.get("commands")
            self._message_handlers.append(
                _MessageHandler(
                    func=kwargs.get("func"),
                    commands=list(commands) if commands else None,
                    regexp=kwargs.get("regexp"),
                    content_types=list(kwargs.get("content_types") or []) or None,
                    chat_types=list(kwargs.get("chat_types") or []) or None,
                    handler=fn,
                )
            )
            return fn
        return decorator

    def channel_post_handler(self, **kwargs):
        """Register a legacy handler for Telegram channel posts."""
        def decorator(fn):
            commands = kwargs.get("commands")
            self._channel_post_handlers.append(
                _MessageHandler(
                    func=kwargs.get("func"),
                    commands=list(commands) if commands else None,
                    regexp=kwargs.get("regexp"),
                    content_types=list(kwargs.get("content_types") or []) or None,
                    chat_types=list(kwargs.get("chat_types") or []) or None,
                    handler=fn,
                )
            )
            return fn
        return decorator

    def callback_query_handler(self, **kwargs):
        def decorator(fn):
            self._callback_handlers.append(
                _CallbackHandler(func=kwargs.get("func"), handler=fn)
            )
            return fn
        return decorator

    def chat_member_handler(self, **kwargs):
        def decorator(fn):
            self._chat_member_handlers.append(_ChatMemberHandler(handler=fn))
            return fn
        return decorator

    @staticmethod
    def _command_matches(message, commands):
        if not commands:
            return False
        text = getattr(message, "text", None) or ""
        if not text.startswith("/"):
            return False
        command = text.split()[0][1:].split("@", 1)[0].lower()
        return command in {str(x).lstrip("/").lower() for x in commands}

    def _message_matches(self, entry, message):
        if entry.commands and not self._command_matches(message, entry.commands):
            return False

        if entry.regexp:
            try:
                import re
                text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
                if not re.search(entry.regexp, text):
                    return False
            except Exception:
                print(
                    f"[legacy] regexp filter crashed for {getattr(entry.handler, '__name__', repr(entry.handler))}",
                    flush=True,
                )
                traceback.print_exc()
                return False

        if entry.content_types:
            content_type = getattr(message, "content_type", None)
            if content_type is None:
                if getattr(message, "photo", None):
                    content_type = "photo"
                elif getattr(message, "video", None):
                    content_type = "video"
                elif getattr(message, "document", None):
                    content_type = "document"
                elif getattr(message, "audio", None):
                    content_type = "audio"
                elif getattr(message, "voice", None):
                    content_type = "voice"
                elif getattr(message, "sticker", None):
                    content_type = "sticker"
                else:
                    content_type = "text" if getattr(message, "text", None) else "unknown"
            if content_type not in entry.content_types:
                return False

        if entry.chat_types:
            chat = getattr(message, "chat", None)
            chat_type = getattr(chat, "type", None)
            if chat_type not in entry.chat_types:
                return False

        if entry.func is not None:
            try:
                if not bool(entry.func(message)):
                    return False
            except Exception:
                print(
                    f"[legacy] handler filter crashed for {getattr(entry.handler, '__name__', repr(entry.handler))}",
                    flush=True,
                )
                traceback.print_exc()
                return False
        return True

    async def dispatch_message(self, message) -> None:
        text = (getattr(message, "text", None) or "").strip()
        command = text.split()[0].split("@", 1)[0].lower() if text.startswith("/") else ""
        matched = 0

        for entry in self._message_handlers:
            if self._message_matches(entry, message):
                matched += 1
                name = getattr(entry.handler, "__name__", repr(entry.handler))
                print(
                    f"[legacy] dispatch command={command or '<text>'} handler={name} "
                    f"commands={entry.commands}",
                    flush=True,
                )
                try:
                    await asyncio.to_thread(entry.handler, message)
                except Exception:
                    print(
                        f"[legacy] HANDLER ERROR command={command or '<text>'} handler={name}",
                        flush=True,
                    )
                    traceback.print_exc()
                    # Do not let one legacy handler failure kill the whole
                    # webhook. This also exposes the real exception in Vercel.
                    continue
                return

        print(
            f"[legacy] NO HANDLER command={command or '<text>'} "
            f"registered={len(self._message_handlers)} matched={matched}",
            flush=True,
        )

    async def dispatch_channel_post(self, message) -> None:
        """Dispatch channel posts through the legacy-compatible handler filters."""
        text = (getattr(message, "text", None) or "").strip()
        command = text.split()[0].split("@", 1)[0].lower() if text.startswith("/") else ""
        matched = 0

        for entry in self._channel_post_handlers:
            if self._message_matches(entry, message):
                matched += 1
                name = getattr(entry.handler, "__name__", repr(entry.handler))
                print(
                    f"[legacy] dispatch channel_post command={command or '<text>'} "
                    f"handler={name} commands={entry.commands}",
                    flush=True,
                )
                try:
                    await asyncio.to_thread(entry.handler, message)
                except Exception:
                    print(
                        f"[legacy] CHANNEL POST HANDLER ERROR handler={name}",
                        flush=True,
                    )
                    traceback.print_exc()
                    continue
                return

        print(
            f"[legacy] NO CHANNEL POST HANDLER command={command or '<text>'} "
            f"registered={len(self._channel_post_handlers)} matched={matched}",
            flush=True,
        )

    async def dispatch_callback(self, call) -> None:
        for entry in self._callback_handlers:
            try:
                matched = entry.func is None or bool(entry.func(call))
            except Exception:
                matched = False
            if matched:
                try:
                    await asyncio.to_thread(entry.handler, call)
                except Exception:
                    print(
                        f"[legacy] CALLBACK HANDLER ERROR handler={getattr(entry.handler, '__name__', repr(entry.handler))}",
                        flush=True,
                    )
                    traceback.print_exc()
                return

    async def dispatch_chat_member(self, update) -> None:
        for entry in self._chat_member_handlers:
            try:
                await asyncio.to_thread(entry.handler, update)
            except Exception:
                print(
                    f"[legacy] CHAT MEMBER HANDLER ERROR handler={getattr(entry.handler, '__name__', repr(entry.handler))}",
                    flush=True,
                )
                traceback.print_exc()

    def process_new_updates(self, updates):
        # Kept only for compatibility with any legacy startup code.
        async def runner():
            for raw in updates:
                update = raw if isinstance(raw, Update) else Update.model_validate(raw)
                if update.message:
                    await self.dispatch_message(update.message)
                if update.channel_post:
                    await self.dispatch_channel_post(update.channel_post)
                if update.callback_query:
                    await self.dispatch_callback(update.callback_query)
                if update.chat_member:
                    await self.dispatch_chat_member(update.chat_member)
        return self._run(runner())

    def reply_to(self, message, text, *args, **kwargs):
        chat_id = message.chat.id
        reply_to = getattr(message, "message_id", None)

        # Keep /setmsg confirmations and error reports in the chat permanently.
        # The actual broadcast messages already use _skip_auto_delete=True.
        command_text = (getattr(message, "text", None) or "").strip()
        command = command_text.split(maxsplit=1)[0].split("@", 1)[0].lower() if command_text.startswith("/") else ""
        skip_auto_delete = command == "/setmsg"

        async def send():
            try:
                return await self._bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_to_message_id=reply_to,
                    _skip_auto_delete=skip_auto_delete,
                    **kwargs,
                )
            except TelegramBadRequest as exc:
                if "message to be replied not found" not in str(exc).lower():
                    raise
                print(
                    "[telegram] reply target unavailable; retrying without reply",
                    flush=True,
                )
                return await self._bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    _skip_auto_delete=skip_auto_delete,
                    **kwargs,
                )

        return self._run(send())

    def send_message(self, chat_id, text, **kwargs):
        return self._run(self._bot.send_message(chat_id=chat_id, text=text, **kwargs))

    def send_document(self, chat_id, document, **kwargs):
        return self._run(
            self._bot.send_document(
                chat_id=chat_id,
                document=self._input_file(document, "document.bin"),
                **kwargs,
            )
        )

    def delete_message(self, chat_id, message_id, **kwargs):
        return self._run(
            self._bot.delete_message(chat_id=chat_id, message_id=message_id, **kwargs)
        )

    def edit_message_text(self, text, chat_id=None, message_id=None, **kwargs):
        return self._run(
            self._bot.edit_message_text(
                text=text,
                chat_id=chat_id,
                message_id=message_id,
                **kwargs,
            )
        )

    def get_file(self, file_id, **kwargs):
        return self._run(self._bot.get_file(file_id=file_id, **kwargs))

    def download_file(self, file_path, destination, **kwargs):
        async def _download():
            if hasattr(destination, "write"):
                await self._bot.download_file(file_path, destination=destination, **kwargs)
                return destination
            return await self._bot.download_file(file_path, destination=destination, **kwargs)
        return self._run(_download())

    def get_user_profile_photos(self, user_id, **kwargs):
        return self._run(
            self._bot.get_user_profile_photos(user_id=user_id, **kwargs)
        )

    @staticmethod
    def _input_file(source, default_name="file.bin"):
        if isinstance(source, (BufferedInputFile, FSInputFile, URLInputFile)):
            return source
        if isinstance(source, bytes):
            return BufferedInputFile(source, filename=default_name)
        if isinstance(source, bytearray):
            return BufferedInputFile(bytes(source), filename=default_name)
        if isinstance(source, io.BytesIO):
            return BufferedInputFile(source.getvalue(), filename=default_name)
        if hasattr(source, "read"):
            try:
                pos = source.tell()
            except Exception:
                pos = None
            try:
                if pos is not None:
                    source.seek(0)
                data = source.read()
            finally:
                if pos is not None:
                    try:
                        source.seek(pos)
                    except Exception:
                        pass
            return BufferedInputFile(data, filename=default_name)
        if isinstance(source, str):
            if source.startswith(("http://", "https://")):
                return URLInputFile(source)
            return FSInputFile(source)
        raise TypeError(f"Unsupported Telegram file source: {type(source).__name__}")

    def send_photo(self, chat_id, photo, **kwargs):
        return self._run(
            self._bot.send_photo(
                chat_id=chat_id,
                photo=self._input_file(photo, "photo.jpg"),
                **kwargs,
            )
        )

    def send_video(self, chat_id, video, **kwargs):
        return self._run(
            self._bot.send_video(
                chat_id=chat_id,
                video=self._input_file(video, "video.mp4"),
                **kwargs,
            )
        )

    def send_animation(self, chat_id, animation, **kwargs):
        return self._run(
            self._bot.send_animation(
                chat_id=chat_id,
                animation=self._input_file(animation, "animation.gif"),
                **kwargs,
            )
        )

    def answer_callback_query(self, callback_query_id, text=None, **kwargs):
        return self._run(
            self._bot.answer_callback_query(
                callback_query_id=callback_query_id,
                text=text,
                **kwargs,
            )
        )

    def get_chat(self, chat_id):
        return self._run(self._bot.get_chat(chat_id=chat_id))

    def get_chat_member(self, chat_id, user_id):
        return self._run(
            self._bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        )

    def leave_chat(self, chat_id):
        return self._run(self._bot.leave_chat(chat_id=chat_id))

    def get_webhook_info(self):
        return self._run(self._bot.get_webhook_info())

    def set_webhook(self, *args, **kwargs):
        return self._run(self._bot.set_webhook(*args, **kwargs))
