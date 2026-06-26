import asyncio
import html
import time

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message
from aiogram.utils.chat_action import ChatActionSender
from loguru import logger

from arena_proxy_bot.arena.modes import ArenaModePanel
from arena_proxy_bot.arena.session_manager import (
    ArenaAutomationError,
    ArenaSessionManager,
    ArenaVerificationRequired,
)
from arena_proxy_bot.bot.ui import (
    MODE_CALLBACK_PREFIX,
    MODEL_CALLBACK_PREFIX,
    PAGE_CALLBACK_PREFIX,
    build_mode_keyboard,
    render_mode_panel,
)
from arena_proxy_bot.config import Settings


def build_router(manager: ArenaSessionManager, settings: Settings) -> Router:
    router = Router()
    pending_registration_user_ids: set[int] = set()

    @router.message(CommandStart())
    async def start(message: Message) -> None:
        user_id = _user_id(message)
        if not manager.has_verified_session(user_id):
            pending_registration_user_ids.add(user_id)
            await message.answer(
                "Для этого Telegram-аккаунта еще нет активной Arena-сессии.\n\n"
                "Перед началом работы нужно зарегистрироваться в Arena. "
                "Отправьте email/login и пароль одним сообщением:\n\n"
                "<pre>email@example.com\npassword</pre>\n\n"
                "Используйте новый уникальный пароль, не пароль от Telegram или почты.",
                parse_mode="HTML",
            )
            return

        try:
            async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
                await manager.ensure_ready(user_id)
                panel = await manager.current_panel(user_id)
            await message.answer(
                "✅ Бот готов к работе. Задавайте любой вопрос.\n\n"
                f"{render_mode_panel(panel)}",
                reply_markup=build_mode_keyboard(panel),
            )
        except ArenaVerificationRequired as exc:
            await message.answer(
                f"{html.escape(str(exc))}\n\n"
                "Если direct-страница у вас открывается без проверки, отправьте вопрос еще раз. "
                "Если проверка повторяется, используйте /verify."
            )
        except Exception as exc:
            logger.exception("Start command failed")
            await message.answer(f"Не удалось подготовить Arena-сессию: {html.escape(str(exc))}")

    @router.message(Command("verify"))
    async def verify(message: Message) -> None:
        user_id = _user_id(message)
        try:
            async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
                result = await manager.start_verification(user_id)
            reused = " уже запущен" if result.reused else " запущен"
            await message.answer(
                f"Личный verification browser{reused}.\n\n"
                f"Ссылка: {html.escape(result.public_url)}\n"
                f"VNC password: <code>{html.escape(result.password)}</code>\n\n"
                "Откройте ссылку, введите пароль, пройдите Arena Security Verification, "
                "дождитесь обычного поля чата Arena и отправьте сюда /verify_done.",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.exception("Verify command failed")
            await message.answer(
                f"Не удалось запустить verification browser: {html.escape(str(exc))}"
            )

    @router.message(Command("verify_done"))
    async def verify_done(message: Message) -> None:
        user_id = _user_id(message)
        try:
            async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
                await manager.finish_verification(user_id)
                panel = await manager.current_panel(user_id)
            await message.answer(
                "✅ Личная Arena-сессия сохранена. Теперь можно задавать вопросы.\n\n"
                f"{render_mode_panel(panel)}",
                reply_markup=build_mode_keyboard(panel),
            )
        except ArenaVerificationRequired as exc:
            await message.answer(
                "Проверка еще не завершена на стороне Arena.\n\n"
                f"{html.escape(str(exc))}\n\n"
                "Вернитесь по ссылке из /verify, завершите проверку и снова отправьте /verify_done."
            )
        except Exception as exc:
            logger.exception("Verify done command failed")
            await message.answer(f"Не удалось сохранить сессию: {html.escape(str(exc))}")

    @router.message(Command("verify_cancel"))
    async def verify_cancel(message: Message) -> None:
        await manager.cancel_verification(_user_id(message))
        await message.answer("Verification browser остановлен.")

    @router.message(Command("register"))
    async def register(message: Message) -> None:
        user_id = _user_id(message)
        pending_registration_user_ids.add(user_id)
        await message.answer(
            "Отправьте email/login и пароль одним сообщением:\n\n"
            "<pre>email@example.com\npassword</pre>\n\n"
            "Пароль будет использован только для попытки регистрации и не будет сохранен.",
            parse_mode="HTML",
        )

    @router.message(Command("new"))
    async def new_dialog(message: Message) -> None:
        user_id = _user_id(message)
        try:
            async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
                await manager.new_dialog(user_id)
            await message.answer("Новый диалог создан.")
        except ArenaVerificationRequired as exc:
            await message.answer(f"{html.escape(str(exc))}")
        except Exception as exc:
            logger.exception("New dialog command failed")
            await message.answer(f"Не удалось создать новый диалог: {html.escape(str(exc))}")

    @router.message(Command("status"))
    async def status(message: Message) -> None:
        user_id = _user_id(message)
        data = await manager.status(user_id)
        account = data.get("account") or {}
        account_mode = account.get("mode") if isinstance(account, dict) else None
        selected_mode = account.get("selected_mode") if isinstance(account, dict) else None
        selected_model = account.get("selected_model") if isinstance(account, dict) else None
        text = (
            "Arena status\n"
            f"telegram_user_id: {user_id}\n"
            f"browser_started: {data['browser_started']}\n"
            f"page_open: {data['page_open']}\n"
            f"storage_state_exists: {data['storage_state_exists']}\n"
            f"verification_active: {data['verification_active']}\n"
            f"storage_state_path: {data['storage_state_path']}\n"
            f"account_mode: {account_mode or '-'}\n"
            f"selected_mode: {selected_mode or '-'}\n"
            f"selected_model: {selected_model or '-'}"
        )
        await message.answer(f"<pre>{html.escape(text)}</pre>", parse_mode="HTML")

    @router.callback_query(F.data.startswith(f"{MODE_CALLBACK_PREFIX}:"))
    async def choose_mode(callback: CallbackQuery) -> None:
        user_id = _callback_user_id(callback)
        mode_key = (callback.data or "").split(":", 2)[-1]
        try:
            panel = await manager.set_mode(user_id, mode_key)
            await _update_mode_panel(callback, panel)
            await callback.answer(f"Режим: {panel.mode.label}")
        except Exception as exc:
            logger.exception("Mode selection failed")
            await callback.answer(f"Не удалось переключить режим: {str(exc)}", show_alert=True)

    @router.callback_query(F.data.startswith(f"{MODEL_CALLBACK_PREFIX}:"))
    async def choose_model(callback: CallbackQuery) -> None:
        user_id = _callback_user_id(callback)
        parts = (callback.data or "").split(":")
        if len(parts) != 4:
            await callback.answer("Некорректный выбор модели.", show_alert=True)
            return

        _, _, mode_key, index_raw = parts
        try:
            panel = await manager.set_model_by_index(user_id, mode_key, int(index_raw))
            await _update_mode_panel(callback, panel)
            await callback.answer(f"Модель: {panel.current_model}")
        except Exception as exc:
            logger.exception("Model selection failed")
            await callback.answer(f"Не удалось выбрать модель: {str(exc)}", show_alert=True)

    @router.callback_query(F.data.startswith(f"{PAGE_CALLBACK_PREFIX}:"))
    async def paginate_models(callback: CallbackQuery) -> None:
        user_id = _callback_user_id(callback)
        parts = (callback.data or "").split(":")
        if len(parts) != 4:
            await callback.answer()
            return

        _, _, mode_key, page_raw = parts
        try:
            page = max(0, int(page_raw))
            panel = await manager.set_mode(user_id, mode_key)
            await _update_mode_panel(callback, panel, page=page)
            await callback.answer()
        except Exception as exc:
            logger.exception("Model pagination failed")
            await callback.answer(
                f"Не удалось открыть список моделей: {str(exc)}",
                show_alert=True,
            )

    @router.message(F.text, lambda message: _user_id(message) in pending_registration_user_ids)
    async def registration_credentials(message: Message) -> None:
        user_id = _user_id(message)
        credentials = _parse_credentials(message.text or "")
        if not credentials:
            await message.answer(
                "Не понял формат. Отправьте email/login и пароль одним сообщением:\n\n"
                "<pre>email@example.com\npassword</pre>",
                parse_mode="HTML",
            )
            return

        email, password = credentials
        try:
            async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
                await manager.register_with_credentials(user_id, email, password)
                panel = await manager.current_panel(user_id)
            pending_registration_user_ids.discard(user_id)
            await message.answer(
                "✅ Arena-сессия создана и сохранена. Теперь можно задавать вопросы.\n\n"
                f"{render_mode_panel(panel)}",
                reply_markup=build_mode_keyboard(panel),
            )
        except ArenaVerificationRequired as exc:
            pending_registration_user_ids.discard(user_id)
            await message.answer(
                f"{html.escape(str(exc))}\n\n"
                "Если автоматическая регистрация не прошла, используйте /verify."
            )
        except Exception as exc:
            logger.exception("Arena registration failed")
            await message.answer(
                f"Не удалось автоматически зарегистрировать Arena-аккаунт: {html.escape(str(exc))}\n\n"
                "Можно попробовать еще раз или использовать /verify."
            )

    @router.message(F.text)
    async def proxy_message(message: Message) -> None:
        user_id = _user_id(message)
        prompt = message.text or ""
        sent: Message | None = None
        last_edit = 0.0
        final_answer = ""

        try:
            async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
                async for partial in manager.stream_answer(user_id, prompt):
                    final_answer = partial
                    now = time.monotonic()
                    if sent is None:
                        sent = await message.answer(_telegram_preview(partial))
                        last_edit = now
                    elif now - last_edit >= settings.telegram_edit_interval_sec:
                        await _safe_edit(sent, _telegram_preview(partial))
                        last_edit = now

            if not final_answer:
                await message.answer("Arena не вернула ответ.")
                return

            if sent is None:
                await _send_long(message, final_answer)
            elif len(final_answer) <= 4000:
                await _safe_edit(sent, final_answer)
            else:
                chunks = _split_telegram(final_answer)
                await _safe_edit(sent, chunks[0])
                for chunk in chunks[1:]:
                    await message.answer(chunk)
        except ArenaVerificationRequired as exc:
            await message.answer(f"{html.escape(str(exc))}")
        except ArenaAutomationError as exc:
            logger.exception("Arena automation failed")
            await message.answer(f"Ошибка автоматизации Arena: {html.escape(str(exc))}")
        except Exception as exc:
            logger.exception("Unexpected proxy error")
            await message.answer(f"Внутренняя ошибка бота: {html.escape(str(exc))}")

    return router


def _user_id(message: Message) -> int:
    if not message.from_user:
        raise ArenaAutomationError("Не удалось определить Telegram user id.")
    return message.from_user.id


def _callback_user_id(callback: CallbackQuery) -> int:
    if not callback.from_user:
        raise ArenaAutomationError("Не удалось определить Telegram user id.")
    return callback.from_user.id


def _parse_credentials(text: str) -> tuple[str, str] | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) >= 2:
        email = lines[0]
        password = "\n".join(lines[1:]).strip()
    else:
        parts = text.strip().split(maxsplit=1)
        if len(parts) != 2:
            return None
        email, password = parts[0].strip(), parts[1].strip()

    if "@" not in email or len(password) < 8:
        return None
    return email, password


async def _update_mode_panel(
    callback: CallbackQuery,
    panel: ArenaModePanel,
    *,
    page: int = 0,
) -> None:
    if not callback.message:
        return
    try:
        await callback.message.edit_text(
            render_mode_panel(panel),
            reply_markup=build_mode_keyboard(panel, page=page),
        )
    except Exception as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def _safe_edit(message: Message, text: str) -> None:
    try:
        await message.edit_text(text)
    except Exception:
        await asyncio.sleep(0.5)


async def _send_long(message: Message, text: str) -> None:
    for chunk in _split_telegram(text):
        await message.answer(chunk)


def _telegram_preview(text: str) -> str:
    if len(text) <= 4000:
        return text
    return text[:3990].rstrip() + "\n..."


def _split_telegram(text: str, limit: int = 4000) -> list[str]:
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    return chunks
