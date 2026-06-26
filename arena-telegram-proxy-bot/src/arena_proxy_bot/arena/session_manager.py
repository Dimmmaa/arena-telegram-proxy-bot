import asyncio
import json
import os
import re
import secrets
import shutil
import string
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from loguru import logger
from playwright.async_api import Browser, BrowserContext, Locator, Page, Playwright, async_playwright

from arena_proxy_bot.config import Settings
from arena_proxy_bot.arena.fallback_catalog import FALLBACK_MODEL_CATALOG
from arena_proxy_bot.arena.modes import (
    DEFAULT_MODE_KEY,
    ARENA_MODE_ORDER,
    ArenaModePanel,
    ArenaModelOption,
    get_mode_definition,
)


class ArenaAutomationError(RuntimeError):
    pass


class ArenaVerificationRequired(ArenaAutomationError):
    pass


@dataclass
class ArenaUserSession:
    context: BrowserContext | None = None
    page: Page | None = None
    ready_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    chat_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class RemoteVerificationSession:
    user_id: int
    display: int
    vnc_port: int
    web_port: int
    password: str
    public_url: str
    browser: Browser
    context: BrowserContext
    page: Page
    processes: list[asyncio.subprocess.Process]
    created_at: datetime


@dataclass(frozen=True)
class VerificationStartResult:
    public_url: str
    password: str
    web_port: int
    reused: bool


class ArenaSessionManager:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._sessions: dict[int, ArenaUserSession] = {}
        self._verification_sessions: dict[int, RemoteVerificationSession] = {}
        self._verification_lock = asyncio.Lock()
        self._catalog_cache: dict[str, tuple[float, tuple[ArenaModelOption, ...]]] = {}
        self._catalog_lock = asyncio.Lock()
        self._catalog_ttl_sec = 1800

    async def close(self) -> None:
        for user_session in self._sessions.values():
            if user_session.context:
                await user_session.context.close()
        for user_id in list(self._verification_sessions):
            await self.cancel_verification(user_id)
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()
        self._sessions.clear()
        self._browser = None
        self._playwright = None

    async def current_panel(self, user_id: int) -> ArenaModePanel:
        return await self._build_mode_panel(user_id)

    def has_verified_session(self, user_id: int) -> bool:
        return self._storage_state_path(user_id).exists()

    async def set_mode(self, user_id: int, mode_key: str) -> ArenaModePanel:
        return await self._build_mode_panel(user_id, selected_mode=mode_key, persist=True)

    async def set_model_by_index(self, user_id: int, mode_key: str, index: int) -> ArenaModePanel:
        panel = await self._build_mode_panel(user_id, selected_mode=mode_key, persist=True)
        models = list(panel.models)
        if index < 0 or index >= len(models):
            raise ArenaAutomationError("Выбранная модель не найдена в текущем списке Arena.")

        metadata = self._read_account_metadata(user_id) or {}
        selected_models = self._read_selected_models(metadata)
        selected_models[panel.mode.key] = models[index].label
        if panel.mode.force_model:
            selected_models[panel.mode.key] = panel.mode.force_model
        self._write_account_metadata(
            user_id,
            selected_mode=panel.mode.key,
            selected_models=selected_models,
        )
        return await self._build_mode_panel(user_id, selected_mode=panel.mode.key, persist=False)

    async def ensure_ready(self, user_id: int) -> None:
        user_session = self._get_user_session(user_id)
        async with user_session.ready_lock:
            storage_state_path = self._storage_state_path(user_id)
            has_persisted_state = storage_state_path.exists()
            if not user_session.page or user_session.page.is_closed():
                await self._start_browser()
                assert self._browser is not None

                if user_session.context:
                    await user_session.context.close()

                context_kwargs: dict[str, object] = {}
                if has_persisted_state:
                    context_kwargs["storage_state"] = str(storage_state_path)
                user_session.context = await self._browser.new_context(**context_kwargs)
                user_session.page = await user_session.context.new_page()
                await self._goto(user_session.page, self._preferred_mode_url(user_id))
                storage_state_path.parent.mkdir(parents=True, exist_ok=True)
                if has_persisted_state and await self._dismiss_interstitials(user_session.page):
                    await self._save_storage_state(user_session.context, storage_state_path)

            assert user_session.page is not None
            try:
                await self._dismiss_interstitials(user_session.page)
                await self._raise_if_blocked(user_session.page)
            except ArenaVerificationRequired:
                if storage_state_path.exists():
                    logger.warning("Stored Arena session for user {} is no longer valid", user_id)
                    self._clear_user_state(user_id)
                raise
            await self._apply_user_selection_to_page(user_id, user_session.page)

    async def status(self, user_id: int) -> dict[str, object]:
        user_session = self._sessions.get(user_id)
        metadata = self._read_account_metadata(user_id)
        return {
            "browser_started": bool(self._browser and self._browser.is_connected()),
            "page_open": bool(user_session and user_session.page and not user_session.page.is_closed()),
            "storage_state_exists": self._storage_state_path(user_id).exists(),
            "storage_state_path": str(self._storage_state_path(user_id)),
            "verification_active": user_id in self._verification_sessions,
            "account": metadata,
        }

    async def register_with_credentials(self, user_id: int, email: str, password: str) -> Path:
        user_session = self._get_user_session(user_id)
        async with user_session.ready_lock:
            await self._start_browser()
            assert self._browser is not None

            if user_session.context:
                await user_session.context.close()

            user_session.context = await self._browser.new_context()
            user_session.page = await user_session.context.new_page()
            page = user_session.page

            await self._goto(page, self._preferred_mode_url(user_id))
            await self._dismiss_interstitials(page, timeout_sec=8.0)

            input_box = await self._find_chat_input(page)
            if input_box:
                await self._submit_prompt(page, "привет")
                await page.wait_for_timeout(1200)
                await self._dismiss_interstitials(page, timeout_sec=8.0)

            await self._open_auth_or_signup(page)
            await self._complete_email_registration(page, email, password)
            await self._dismiss_interstitials(page, timeout_sec=12.0)

            if await self._is_auth_required(page):
                await self._capture_failure(page, "registration-auth-required")
                raise ArenaVerificationRequired(
                    "Arena не завершила регистрацию автоматически. "
                    "Отправьте /verify, завершите вход или регистрацию в браузере, затем /verify_done."
                )

            self._ensure_user_storage_dir_writable(user_id)
            storage_state_path = self._storage_state_path(user_id)
            storage_state_path.parent.mkdir(parents=True, exist_ok=True)
            validation_path = storage_state_path.with_name("storage_state.pending.json")
            await self._save_storage_state(user_session.context, validation_path)
            await self._validate_storage_state(validation_path)
            validation_path.replace(storage_state_path)
            self._write_account_metadata(user_id, mode="auto_registered")

            await user_session.context.close()
            user_session.context = None
            user_session.page = None
            logger.info("Saved auto-registered Arena storage_state for user {}", user_id)
            return storage_state_path

    async def new_dialog(self, user_id: int) -> None:
        await self.ensure_ready(user_id)
        user_session = self._get_user_session(user_id)
        assert user_session.page is not None
        async with user_session.chat_lock:
            clicked = await self._click_by_text(
                user_session.page,
                ["New Chat", "New chat", "Start new chat", "Новый чат"],
                timeout_ms=2500,
            )
            if not clicked:
                await self._goto(user_session.page, self._preferred_mode_url(user_id))
            await self._dismiss_interstitials(user_session.page)
            await self._raise_if_blocked(user_session.page)

    async def stream_answer(self, user_id: int, prompt: str) -> AsyncIterator[str]:
        await self.ensure_ready(user_id)
        user_session = self._get_user_session(user_id)
        assert user_session.page is not None
        selected_mode = self._selected_mode_key(self._read_account_metadata(user_id))

        async with user_session.chat_lock:
            page = user_session.page
            try:
                await self._dismiss_interstitials(page)
                await self._raise_if_blocked(page)
                baseline = {
                    self._candidate_key(candidate)
                    for candidate in await self._answer_candidates(page, prompt)
                }
                baseline_images = {
                    image["src"] for image in await self._image_candidates(page)
                } if selected_mode == "image" else set()
                await self._submit_prompt(page, prompt)
                await self._dismiss_interstitials(page)
                await self._raise_if_blocked(page)

                deadline = time.monotonic() + self._settings.message_timeout_sec
                last_answer = ""
                stable_ticks = 0

                while time.monotonic() < deadline:
                    await self._raise_if_blocked(page)
                    if selected_mode == "image":
                        image_urls = await self._extract_latest_images(page, baseline_images)
                        if image_urls:
                            yield "\n".join(image_urls)
                            return
                    answer = await self._extract_latest_answer(page, baseline, prompt)
                    if answer and answer != last_answer:
                        last_answer = answer
                        stable_ticks = 0
                        yield answer
                    elif last_answer:
                        stable_ticks += 1

                    if stable_ticks >= 5:
                        return

                    await asyncio.sleep(1)

                if last_answer:
                    return
                await self._capture_timeout(page, prompt, baseline, last_answer)
                raise ArenaAutomationError("Arena response timeout")
            except ArenaVerificationRequired:
                await self._invalidate_user_session(user_id)
                raise

    async def start_verification(self, user_id: int) -> VerificationStartResult:
        self._ensure_verification_tools()
        async with self._verification_lock:
            existing = self._verification_sessions.get(user_id)
            if existing:
                return VerificationStartResult(
                    public_url=existing.public_url,
                    password=existing.password,
                    web_port=existing.web_port,
                    reused=True,
                )

            await self._start_playwright()
            assert self._playwright is not None

            slot = self._allocate_verification_slot()
            display = 90 + slot
            vnc_port = self._settings.verification_vnc_port_start + slot
            web_port = self._settings.verification_port_start + slot
            password = secrets.token_urlsafe(9)
            public_url = self._verification_url(web_port)
            processes: list[asyncio.subprocess.Process] = []

            try:
                env = {**os.environ, "DISPLAY": f":{display}"}
                processes.append(
                    await asyncio.create_subprocess_exec(
                        "Xvfb",
                        f":{display}",
                        "-screen",
                        "0",
                        "1365x768x24",
                        "-ac",
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                )
                await asyncio.sleep(0.6)

                processes.append(
                    await asyncio.create_subprocess_exec(
                        "openbox",
                        env=env,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                )
                await asyncio.sleep(0.3)

                processes.append(
                    await asyncio.create_subprocess_exec(
                        "x11vnc",
                        "-display",
                        f":{display}",
                        "-localhost",
                        "-forever",
                        "-shared",
                        "-rfbport",
                        str(vnc_port),
                        "-passwd",
                        password,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                )
                await asyncio.sleep(0.5)

                processes.append(
                    await asyncio.create_subprocess_exec(
                        "websockify",
                        "--web=/usr/share/novnc/",
                        str(web_port),
                        f"127.0.0.1:{vnc_port}",
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                )
                await asyncio.sleep(0.5)

                storage_state_path = self._storage_state_path(user_id)
                launch_env = {**os.environ, "DISPLAY": f":{display}"}
                browser = await self._playwright.chromium.launch(
                    headless=False,
                    env=launch_env,
                    args=["--disable-dev-shm-usage", "--no-sandbox"],
                )
                context_kwargs: dict[str, object] = {"viewport": {"width": 1365, "height": 768}}
                if storage_state_path.exists():
                    context_kwargs["storage_state"] = str(storage_state_path)
                context = await browser.new_context(**context_kwargs)
                page = await context.new_page()
                await self._goto(page, self._preferred_mode_url(user_id))

                self._verification_sessions[user_id] = RemoteVerificationSession(
                    user_id=user_id,
                    display=display,
                    vnc_port=vnc_port,
                    web_port=web_port,
                    password=password,
                    public_url=public_url,
                    browser=browser,
                    context=context,
                    page=page,
                    processes=processes,
                    created_at=datetime.now(UTC),
                )
                logger.info("Started Arena verification session for user {}", user_id)
                return VerificationStartResult(
                    public_url=public_url,
                    password=password,
                    web_port=web_port,
                    reused=False,
                )
            except Exception:
                for process in processes:
                    await self._terminate_process(process)
                raise

    async def finish_verification(self, user_id: int) -> Path:
        session = self._verification_sessions.get(user_id)
        if not session:
            raise ArenaAutomationError("Активная проверка не найдена. Сначала отправьте /verify.")

        await self._dismiss_interstitials(session.page, timeout_sec=12.0)
        await self._raise_if_blocked(session.page)

        self._ensure_user_storage_dir_writable(user_id)
        storage_state_path = self._storage_state_path(user_id)
        storage_state_path.parent.mkdir(parents=True, exist_ok=True)
        validation_path = storage_state_path.with_name("storage_state.pending.json")
        await self._save_storage_state(session.context, validation_path)
        await self._validate_storage_state(validation_path)
        validation_path.replace(storage_state_path)
        self._write_account_metadata(user_id, mode="manual_verified")
        await self.cancel_verification(user_id)

        user_session = self._sessions.get(user_id)
        if user_session and user_session.context:
            await user_session.context.close()
            user_session.context = None
            user_session.page = None

        logger.info("Saved verified Arena storage_state for user {}", user_id)
        return storage_state_path

    async def _validate_storage_state(self, storage_state_path: Path) -> None:
        await self._start_browser()
        assert self._browser is not None

        context = await self._browser.new_context(storage_state=str(storage_state_path))
        try:
            page = await context.new_page()
            await self._goto(page, self._settings.arena_base_url)
            await self._dismiss_interstitials(page, timeout_sec=12.0)
            await self._raise_if_blocked(page)

            input_box = await self._find_chat_input(page)
            if not input_box:
                await self._capture_failure(page, "verify-validation-chat-input")
                raise ArenaVerificationRequired(
                    "Arena-сессия ещё не готова. В verification browser нужно закончить вход "
                    "и дождаться обычного поля ввода Arena."
                )
        except Exception:
            storage_state_path.unlink(missing_ok=True)
            raise
        finally:
            await context.close()

    async def _save_storage_state(self, context: BrowserContext, path: Path) -> None:
        try:
            await context.storage_state(path=str(path), indexed_db=True)
        except TypeError:
            await context.storage_state(path=str(path))

    async def cancel_verification(self, user_id: int) -> None:
        session = self._verification_sessions.pop(user_id, None)
        if not session:
            return
        await session.context.close()
        await session.browser.close()
        for process in reversed(session.processes):
            await self._terminate_process(process)
        logger.info("Stopped Arena verification session for user {}", user_id)

    async def _start_browser(self) -> None:
        if self._browser and self._browser.is_connected():
            return
        await self._start_playwright()
        assert self._playwright is not None
        self._browser = await self._playwright.chromium.launch(
            headless=self._settings.headless,
            slow_mo=self._settings.browser_slow_mo_ms,
            args=["--disable-dev-shm-usage", "--no-sandbox"],
        )

    async def _start_playwright(self) -> None:
        if not self._playwright:
            self._playwright = await async_playwright().start()

    async def _goto(self, page: Page, url: str) -> None:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            current_url = page.url or ""
            if not current_url.startswith("http"):
                raise
            logger.warning("Navigation to {} did not fully settle: {}", url, exc)

        try:
            await page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            logger.debug("Arena page did not reach networkidle; continuing")

    async def _submit_prompt(self, page: Page, prompt: str) -> None:
        input_box = await self._find_chat_input(page)
        if not input_box:
            await self._capture_failure(page, "chat-input")
            raise ArenaAutomationError("could not find Arena chat input")

        await self._fill_prompt(page, input_box, prompt)

        await page.wait_for_timeout(800)
        if await self._click_send_control(page, input_box):
            await page.wait_for_timeout(1000)
            if await self._dismiss_interstitials(page, timeout_sec=12.0):
                if await self._is_auth_required(page):
                    return
                await page.wait_for_timeout(1000)
                await self._fill_prompt(page, input_box, prompt)
                await page.wait_for_timeout(800)
                await self._click_send_control_until(page, input_box, timeout_sec=12.0)
                await page.wait_for_timeout(1000)
            return

        await input_box.press("Enter")
        await page.wait_for_timeout(800)
        if await self._dismiss_interstitials(page, timeout_sec=12.0):
            if await self._is_auth_required(page):
                return
            await page.wait_for_timeout(1000)
            await self._fill_prompt(page, input_box, prompt)
            await page.wait_for_timeout(800)
            await self._click_send_control_until(page, input_box, timeout_sec=12.0)
            await page.wait_for_timeout(1000)

    async def _find_chat_input(self, page: Page) -> Locator | None:
        selectors = [
            "textarea:not([disabled])",
            "[contenteditable='true']",
            "[role='textbox']",
            "input[type='text']:not([disabled])",
        ]
        for selector in selectors:
            locator = await self._first_visible(page.locator(selector))
            if locator:
                return locator
        return None

    async def _fill_prompt(self, page: Page, input_box: Locator, prompt: str) -> None:
        await input_box.click(timeout=5000)
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")
        await page.keyboard.insert_text(prompt)

    async def _click_send_control(self, page: Page, input_box: Locator) -> bool:
        if await self._click_by_text(
            page,
            ["Send message", "Send prompt", "Send", "Submit", "Ask", "Run"],
            timeout_ms=1200,
        ):
            return True

        try:
            result = await input_box.evaluate(
                """(input) => {
                    const normalize = (value) => (value || '').replace(/\\s+/g, ' ').trim();
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== 'none'
                            && style.visibility !== 'hidden'
                            && rect.width >= 20
                            && rect.height >= 20
                            && !el.disabled
                            && el.getAttribute('aria-disabled') !== 'true';
                    };
                    const inputRect = input.getBoundingClientRect();
                    const blockedText = [
                        'add files',
                        'dismiss banner',
                        'follow us',
                        'privacy and legal',
                        'toggle sidebar',
                    ];
                    const nearInput = (button) => {
                        const rect = button.getBoundingClientRect();
                        return rect.top >= inputRect.top - 120
                            && rect.bottom <= inputRect.bottom + 120
                            && rect.left >= inputRect.left - 20
                            && rect.right <= inputRect.right + 20;
                    };
                    const score = (button) => {
                        const rect = button.getBoundingClientRect();
                        const label = normalize(
                            button.innerText
                            || button.getAttribute('aria-label')
                            || button.getAttribute('title')
                            || ''
                        ).toLowerCase();
                        let value = rect.left;
                        if (label.includes('send') || label.includes('submit')) value += 10000;
                        if (!label) value += 500;
                        return value;
                    };
                    const buttons = Array.from(document.querySelectorAll('button, [role="button"]'))
                        .filter((button) => visible(button) && nearInput(button))
                        .filter((button) => {
                            const label = normalize(
                                button.innerText
                                || button.getAttribute('aria-label')
                                || button.getAttribute('title')
                                || ''
                            ).toLowerCase();
                            return !blockedText.some((blocked) => label.includes(blocked));
                        })
                        .sort((left, right) => score(right) - score(left));

                    const target = buttons[0];
                    if (!target) return null;
                    const rect = target.getBoundingClientRect();
                    return {
                        x: rect.left + rect.width / 2,
                        y: rect.top + rect.height / 2,
                        label: normalize(
                            target.innerText
                            || target.getAttribute('aria-label')
                            || target.getAttribute('title')
                            || 'icon-button'
                        ),
                    };
                }""",
            )
            if result:
                await page.mouse.click(float(result["x"]), float(result["y"]))
                logger.debug("Clicked Arena send control: {}", result["label"])
                return True
        except Exception as exc:
            logger.debug("Could not click Arena icon send control: {}", exc)
        return False

    async def _click_send_control_until(
        self,
        page: Page,
        input_box: Locator,
        *,
        timeout_sec: float,
    ) -> bool:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if await self._click_send_control(page, input_box):
                return True
            await page.wait_for_timeout(700)
        logger.warning("Arena send control did not become clickable after interstitial")
        return False

    async def _dismiss_interstitials(self, page: Page, *, timeout_sec: float = 6.0) -> bool:
        labels = [
            "Agree",
            "I Agree",
            "Accept Cookies",
            "Accept",
            "Hide this",
            "Not now",
            "Maybe later",
            "Skip",
            "OK",
            "Got it",
            "Close",
        ]
        clicked_any = False
        deadline = time.monotonic() + timeout_sec

        while time.monotonic() < deadline:
            if await self._is_auth_required(page):
                return clicked_any
            clicked = await self._click_by_text(page, labels, timeout_ms=1000)
            if clicked:
                clicked_any = True
                await page.wait_for_timeout(900)
                continue
            if await self._click_dialog_close(page):
                clicked_any = True
                await page.wait_for_timeout(900)
                continue
            await page.wait_for_timeout(300)

        return clicked_any

    async def _click_dialog_close(self, page: Page) -> bool:
        try:
            target = await page.evaluate(
                """() => {
                    const normalize = (value) => (value || '').replace(/\\s+/g, ' ').trim();
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== 'none'
                            && style.visibility !== 'hidden'
                            && rect.width >= 12
                            && rect.height >= 12
                            && !el.disabled
                            && el.getAttribute('aria-disabled') !== 'true';
                    };
                    const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'))
                        .filter(visible);
                    for (const dialog of dialogs) {
                        const dialogRect = dialog.getBoundingClientRect();
                        const buttons = Array.from(dialog.querySelectorAll('button, [role="button"]'))
                            .filter(visible)
                            .map((button) => {
                                const rect = button.getBoundingClientRect();
                                const label = normalize(
                                    button.innerText
                                    || button.getAttribute('aria-label')
                                    || button.getAttribute('title')
                                    || ''
                                ).toLowerCase();
                                const topRightScore =
                                    Math.abs(rect.right - dialogRect.right)
                                    + Math.abs(rect.top - dialogRect.top);
                                return { button, rect, label, topRightScore };
                            });
                        const explicit = buttons.find(({ label }) =>
                            ['close', 'dismiss', 'hide this', 'not now', 'maybe later', 'skip'].some((text) =>
                                label.includes(text)
                            )
                        );
                        const icon = buttons
                            .filter(({ label, rect }) =>
                                !label
                                && rect.width <= 48
                                && rect.height <= 48
                                && rect.top <= dialogRect.top + 80
                                && rect.right >= dialogRect.right - 100
                            )
                            .sort((left, right) => left.topRightScore - right.topRightScore)[0];
                        const target = explicit || icon;
                        if (target) {
                            return {
                                x: target.rect.left + target.rect.width / 2,
                                y: target.rect.top + target.rect.height / 2,
                                label: target.label || 'dialog-icon-close',
                            };
                        }
                    }
                    return null;
                }""",
            )
            if target:
                await page.mouse.click(float(target["x"]), float(target["y"]))
                logger.debug("Closed Arena dialog: {}", target["label"])
                return True
        except Exception as exc:
            logger.debug("Could not close Arena dialog: {}", exc)
        return False

    async def _extract_latest_answer(
        self,
        page: Page,
        baseline: set[str],
        prompt: str,
    ) -> str:
        candidates = await self._answer_candidates(page, prompt)
        fresh = [
            candidate
            for candidate in candidates
            if self._candidate_key(candidate) not in baseline
            and self._candidate_key(candidate) != self._candidate_key(prompt)
        ]
        return fresh[-1] if fresh else ""

    async def _extract_latest_images(self, page: Page, baseline: set[str]) -> list[str]:
        images = await self._image_candidates(page)
        return [image["src"] for image in images if image["src"] not in baseline]

    async def _image_candidates(self, page: Page) -> list[dict[str, str]]:
        return await page.evaluate(
            """() => {
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && rect.width >= 128
                        && rect.height >= 128;
                };
                return Array.from(document.querySelectorAll('img'))
                    .filter(visible)
                    .map((img) => ({
                        src: img.currentSrc || img.src || '',
                        alt: img.alt || '',
                    }))
                    .filter((img) => img.src && !img.src.startsWith('data:'));
            }""",
        )

    async def _answer_candidates(self, page: Page, prompt: str) -> list[str]:
        raw_texts = await page.evaluate(
            """() => {
                const normalize = (value) => (value || '').replace(/\\s+/g, ' ').trim();
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && rect.width > 0
                        && rect.height > 0;
                };
                const ignoredTags = new Set([
                    'SCRIPT', 'STYLE', 'NOSCRIPT', 'TEXTAREA', 'INPUT', 'BUTTON',
                    'HEADER', 'NAV', 'FOOTER', 'ASIDE', 'SVG', 'PATH'
                ]);
                const root = document.querySelector('main') || document.body;
                return Array.from(root.querySelectorAll('article, p, li, pre, code, div, span, [role], [data-testid]'))
                    .filter((el) => !ignoredTags.has(el.tagName) && visible(el))
                    .map((el) => {
                        const text = normalize(el.innerText || el.textContent);
                        const childTexts = Array.from(el.children)
                            .filter((child) => visible(child))
                            .map((child) => normalize(child.innerText || child.textContent))
                            .filter(Boolean);
                        return { text, childTexts };
                    })
                    .filter(({ text, childTexts }) => {
                        if (text.length < 2 || text.length > 5000) return false;
                        return !childTexts.some((childText) =>
                            childText === text || (text.length > 80 && childText.length / text.length > 0.75)
                        );
                    })
                    .map(({ text }) => text)
                    .slice(-120);
            }""",
        )
        candidates: list[str] = []
        seen: set[str] = set()
        for raw_text in raw_texts:
            candidate = self._clean_answer(str(raw_text), prompt)
            key = self._candidate_key(candidate)
            if candidate and key not in seen and not self._is_chrome_text(candidate, prompt):
                seen.add(key)
                candidates.append(candidate)
        return candidates

    async def _click_by_text(self, page: Page, labels: list[str], *, timeout_ms: int) -> bool:
        for label in labels:
            pattern = re.compile(rf"^\s*{re.escape(label)}\s*$", re.IGNORECASE)
            for role in ("button", "link"):
                locator = page.get_by_role(role, name=pattern)
                target = await self._first_visible(locator)
                if target and await self._is_enabled(target):
                    await target.click(timeout=timeout_ms)
                    return True

            text_locator = page.get_by_text(pattern)
            target = await self._first_visible(text_locator)
            if target and await self._is_enabled(target):
                await target.click(timeout=timeout_ms)
                return True
        return False

    async def _first_visible(self, locator: Locator) -> Locator | None:
        count = await locator.count()
        for index in range(min(count, 20)):
            candidate = locator.nth(index)
            try:
                if await candidate.is_visible(timeout=500):
                    return candidate
            except Exception:
                continue
        return None

    async def _is_enabled(self, locator: Locator) -> bool:
        try:
            return await locator.is_enabled(timeout=200)
        except Exception:
            return False

    async def _visible_texts(self, locator: Locator) -> list[str]:
        texts: list[str] = []
        count = await locator.count()
        for index in range(min(count, 30)):
            candidate = locator.nth(index)
            try:
                if await candidate.is_visible(timeout=300):
                    text = (await candidate.inner_text(timeout=1000)).strip()
                    if text:
                        texts.append(text)
            except Exception:
                continue
        return texts

    async def _body_text(self, page: Page) -> str:
        return (await page.locator("body").inner_text(timeout=5000)).strip()

    async def _is_auth_required(self, page: Page) -> bool:
        body = await self._body_text(page)
        lower = body.lower()
        return (
            "log in or create account" in lower
            or "continue with google" in lower
            or "continue with email" in lower
        )

    async def _open_auth_or_signup(self, page: Page) -> None:
        if await self._click_by_text(
            page,
            [
                "Log in or create account",
                "Sign up",
                "Create account",
                "Register",
                "Continue with email",
                "Email",
            ],
            timeout_ms=2500,
        ):
            await page.wait_for_timeout(1000)
            return

        if not await self._is_auth_required(page):
            return

        await self._capture_failure(page, "registration-auth-entry")
        raise ArenaVerificationRequired(
            "Arena попросила авторизацию, но бот не нашел кнопку входа или регистрации. "
            "Отправьте /verify, зарегистрируйтесь в браузере, затем /verify_done."
        )

    async def _complete_email_registration(self, page: Page, email: str, password: str) -> None:
        for label in (
            "Sign up",
            "Create account",
            "Register",
            "Continue with email",
            "Email",
        ):
            await self._click_by_text(page, [label], timeout_ms=1500)
            await page.wait_for_timeout(500)
            if await self._fill_auth_credentials(page, email, password):
                break
        else:
            if not await self._fill_auth_credentials(page, email, password):
                await self._capture_failure(page, "registration-form")
                raise ArenaVerificationRequired(
                    "Arena не показала форму регистрации с email и паролем. "
                    "Отправьте /verify и завершите регистрацию вручную."
                )

        if not await self._click_by_text(
            page,
            [
                "Sign up",
                "Create account",
                "Register",
                "Continue",
                "Submit",
                "Next",
            ],
            timeout_ms=4000,
        ):
            password_box = await self._find_password_input(page)
            if password_box:
                await password_box.press("Enter")

        await page.wait_for_timeout(4000)
        await self._dismiss_interstitials(page, timeout_sec=10.0)

        body = (await self._body_text(page)).lower()
        if any(marker in body for marker in ("verify your email", "check your email", "magic link")):
            raise ArenaVerificationRequired(
                "Arena отправила подтверждение на email. Подтвердите письмо и затем отправьте /verify_done "
                "или используйте /verify для ручного завершения регистрации."
            )

    async def _fill_auth_credentials(self, page: Page, email: str, password: str) -> bool:
        email_box = await self._first_visible(
            page.locator(
                "input[type='email'], input[name*='email' i], "
                "input[autocomplete='email'], input[placeholder*='email' i]"
            )
        )
        password_box = await self._find_password_input(page)
        if not email_box or not password_box:
            return False

        await email_box.click(timeout=3000)
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")
        await page.keyboard.insert_text(email)

        await password_box.click(timeout=3000)
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")
        await page.keyboard.insert_text(password)
        return True

    async def _find_password_input(self, page: Page) -> Locator | None:
        return await self._first_visible(
            page.locator(
                "input[type='password'], input[name*='password' i], "
                "input[autocomplete='new-password'], input[autocomplete='current-password']"
            )
        )

    async def _raise_if_blocked(self, page: Page) -> None:
        if await self._is_auth_required(page):
            raise ArenaVerificationRequired(
                "Arena просит войти или создать аккаунт. "
                "Отправьте /verify, в открывшемся браузере войдите или создайте аккаунт Arena, "
                "затем вернитесь в Telegram и отправьте /verify_done."
            )

        body = await self._body_text(page)
        lower = body.lower()
        if (
            "security verification" in lower
            or "please complete this quick security check" in lower
        ):
            raise ArenaVerificationRequired(
                "Arena требует ручную reCAPTCHA/security verification. "
                "Отправьте /verify, пройдите проверку в браузере и затем /verify_done."
            )
        if "failed to accept terms-of-use" in lower or "connecting to arena has failed" in lower:
            raise ArenaVerificationRequired(
                "Arena отклонила эту browser-сессию при принятии Terms. "
                "Отправьте /verify и пройдите проверку в ручном браузере."
            )
        if "by clicking \"agree\"" in lower and "agree" in lower:
            logger.debug("Arena terms dialog is still visible")

    async def _capture_failure(self, page: Page, label: str) -> None:
        diagnostics_dir = Path("logs") / "diagnostics"
        diagnostics_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        screenshot = diagnostics_dir / f"{stamp}-{label}.png"
        html = diagnostics_dir / f"{stamp}-{label}.html"
        try:
            await page.screenshot(path=str(screenshot), full_page=True)
            html.write_text(await page.content(), encoding="utf-8")
            logger.error("Saved Arena diagnostics to {} and {}", screenshot, html)
        except Exception as exc:
            logger.warning("Could not save Arena diagnostics: {}", exc)

    async def _capture_timeout(
        self,
        page: Page,
        prompt: str,
        baseline: set[str],
        last_answer: str,
    ) -> None:
        await self._capture_failure(page, "response-timeout")

        diagnostics_dir = Path("logs") / "diagnostics"
        diagnostics_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        report = diagnostics_dir / f"{stamp}-response-timeout.txt"

        try:
            candidates = await self._answer_candidates(page, prompt)
            fresh_candidates = [
                candidate
                for candidate in candidates
                if self._candidate_key(candidate) not in baseline
            ]
            body = await self._body_text(page)
            title = await page.title()
            report.write_text(
                "\n".join(
                    [
                        f"url: {page.url}",
                        f"title: {title}",
                        f"prompt: {prompt}",
                        f"last_answer: {last_answer}",
                        "",
                        "fresh_candidates:",
                        *[f"- {candidate}" for candidate in fresh_candidates[-20:]],
                        "",
                        "all_candidates:",
                        *[f"- {candidate}" for candidate in candidates[-40:]],
                        "",
                        "body:",
                        body[:12000],
                    ]
                ),
                encoding="utf-8",
            )
            logger.error("Arena response timeout diagnostics saved to {}", report)
            if fresh_candidates:
                logger.error("Fresh Arena candidates before timeout: {}", fresh_candidates[-5:])
        except Exception as exc:
            logger.warning("Could not save Arena timeout diagnostics: {}", exc)

    def _get_user_session(self, user_id: int) -> ArenaUserSession:
        if user_id not in self._sessions:
            self._sessions[user_id] = ArenaUserSession()
        return self._sessions[user_id]

    def _user_dir(self, user_id: int) -> Path:
        return self._settings.sessions_root / str(user_id)

    def _storage_state_path(self, user_id: int) -> Path:
        return self._user_dir(user_id) / "storage_state.json"

    def _account_metadata_path(self, user_id: int) -> Path:
        return self._user_dir(user_id) / "account.json"

    def _write_account_metadata(
        self,
        user_id: int,
        *,
        mode: str | None = None,
        selected_mode: str | None = None,
        selected_models: dict[str, str] | None = None,
    ) -> None:
        current = self._read_account_metadata(user_id) or {}
        effective_mode = mode if mode is not None else current.get("mode")
        effective_selected_mode = (
            get_mode_definition(selected_mode).key
            if selected_mode is not None
            else self._selected_mode_key(current)
        )
        effective_selected_models = (
            self._read_selected_models({"selected_models": selected_models})
            if selected_models is not None
            else self._read_selected_models(current)
        )
        effective_selected_models["vip"] = get_mode_definition("vip").force_model or "Max"
        effective_selected_model = effective_selected_models.get(effective_selected_mode, "Max")

        metadata_path = self._account_metadata_path(user_id)
        metadata_path.parent.mkdir(parents=True, exist_ok=True)
        metadata_path.write_text(
            json.dumps(
                {
                    "telegram_user_id": user_id,
                    "mode": effective_mode,
                    "selected_mode": effective_selected_mode,
                    "selected_model": effective_selected_model,
                    "selected_models": effective_selected_models,
                    "updated_at": datetime.now(UTC).isoformat(),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def _read_account_metadata(self, user_id: int) -> dict[str, object] | None:
        metadata_path = self._account_metadata_path(user_id)
        if not metadata_path.exists():
            return None
        try:
            return json.loads(metadata_path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _selected_mode_key(self, metadata: dict[str, object] | None) -> str:
        return get_mode_definition(
            str((metadata or {}).get("selected_mode") or DEFAULT_MODE_KEY)
        ).key

    def _read_selected_models(self, metadata: dict[str, object] | None) -> dict[str, str]:
        selected_models = {mode_key: "Max" for mode_key in ARENA_MODE_ORDER}
        raw = (metadata or {}).get("selected_models")
        if isinstance(raw, dict):
            for mode_key, model_name in raw.items():
                normalized_mode = get_mode_definition(str(mode_key)).key
                if isinstance(model_name, str) and model_name.strip():
                    selected_models[normalized_mode] = model_name.strip()

        selected_mode = self._selected_mode_key(metadata)
        legacy_model = (metadata or {}).get("selected_model")
        if isinstance(legacy_model, str) and legacy_model.strip():
            selected_models[selected_mode] = legacy_model.strip()

        vip_mode = get_mode_definition("vip")
        selected_models[vip_mode.key] = vip_mode.force_model or "Max"
        return selected_models

    async def _build_mode_panel(
        self,
        user_id: int,
        *,
        selected_mode: str | None = None,
        persist: bool = True,
    ) -> ArenaModePanel:
        metadata = self._read_account_metadata(user_id) or {}
        mode = get_mode_definition(selected_mode or self._selected_mode_key(metadata))
        selected_models = self._read_selected_models(metadata)
        models = await self._get_models_for_mode(mode.key)
        model_labels = {model.label for model in models}

        current_model = selected_models.get(mode.key, "Max")
        if mode.force_model:
            current_model = mode.force_model
        elif current_model not in model_labels and models:
            current_model = models[0].label

        selected_models[mode.key] = current_model
        if persist:
            self._write_account_metadata(
                user_id,
                mode=metadata.get("mode") if isinstance(metadata.get("mode"), str) else None,
                selected_mode=mode.key,
                selected_models=selected_models,
            )

        return ArenaModePanel(mode=mode, current_model=current_model, models=models)

    async def _get_models_for_mode(self, mode_key: str) -> tuple[ArenaModelOption, ...]:
        mode = get_mode_definition(mode_key)
        if mode.key == "vip":
            text_models = await self._get_models_for_mode("text")
            filtered = tuple(model for model in text_models if model.label == (mode.force_model or "Max"))
            return filtered or text_models[:1]

        cached = self._catalog_cache.get(mode.key)
        now = time.monotonic()
        if cached and now - cached[0] <= self._catalog_ttl_sec:
            return cached[1]

        async with self._catalog_lock:
            cached = self._catalog_cache.get(mode.key)
            now = time.monotonic()
            if cached and now - cached[0] <= self._catalog_ttl_sec:
                return cached[1]

            models: tuple[ArenaModelOption, ...]
            try:
                models = await self._scrape_mode_models(mode.key)
            except Exception as exc:
                fallback = FALLBACK_MODEL_CATALOG.get(mode.key)
                if not fallback:
                    raise
                logger.warning(
                    "Falling back to bundled Arena model catalog for mode {}: {}",
                    mode.key,
                    exc,
                )
                models = fallback

            fallback = FALLBACK_MODEL_CATALOG.get(mode.key)
            if fallback and self._catalog_looks_incomplete(mode.key, models):
                logger.warning(
                    "Arena live catalog for mode {} looked incomplete ({} items); using bundled snapshot",
                    mode.key,
                    len(models),
                )
                models = fallback

            self._catalog_cache[mode.key] = (time.monotonic(), models)
            return models

    async def _scrape_mode_models(self, mode_key: str) -> tuple[ArenaModelOption, ...]:
        await self._start_browser()
        assert self._browser is not None

        mode = get_mode_definition(mode_key)
        context = await self._browser.new_context()
        try:
            page = await context.new_page()
            await self._goto(page, self._mode_url("text"))
            await self._dismiss_interstitials(page, timeout_sec=12.0)
            await self._raise_if_blocked(page)
            await self._open_model_menu(page)
            await self._select_model_category(page, mode.model_category)
            models = await self._read_model_options(page)
            if not models:
                raise ArenaAutomationError("Arena не вернула список моделей для выбранного режима.")
            return models
        finally:
            await context.close()

    async def _apply_user_selection_to_page(self, user_id: int, page: Page) -> None:
        panel = await self._build_mode_panel(user_id, persist=False)
        target_url = self._mode_url(panel.mode.key)
        if not self._route_matches(page.url, target_url):
            await self._goto(page, target_url)
            await self._dismiss_interstitials(page, timeout_sec=12.0)
            await self._raise_if_blocked(page)

        current_model = await self._current_model_label(page)
        if panel.current_model and current_model != panel.current_model:
            await self._select_model_on_page(page, panel.current_model)

    async def _open_model_menu(self, page: Page) -> None:
        target = await page.evaluate(
            """() => {
                const normalize = (value) => (value || '').replace(/\\s+/g, ' ').trim();
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && rect.width >= 24
                        && rect.height >= 24;
                };
                const blocked = new Set(['direct', 'new chat', 'leaderboard', 'search']);
                const buttons = Array.from(document.querySelectorAll('button'))
                    .filter(visible)
                    .map((button) => {
                        const rect = button.getBoundingClientRect();
                        const text = normalize(button.innerText || button.textContent || '');
                        return { button, rect, text };
                    })
                    .filter(({ rect, text }) =>
                        rect.top <= 72
                        && rect.left >= 150
                        && text
                        && !blocked.has(text.toLowerCase())
                    )
                    .sort((left, right) => left.rect.left - right.rect.left);
                const target = buttons[0];
                if (!target) {
                    return null;
                }
                return {
                    x: target.rect.left + target.rect.width / 2,
                    y: target.rect.top + target.rect.height / 2,
                };
            }""",
        )
        if not target:
            raise ArenaAutomationError("Не удалось найти селектор моделей Arena.")

        await page.mouse.click(float(target["x"]), float(target["y"]))
        await page.wait_for_timeout(500)

    async def _read_model_options(self, page: Page) -> tuple[ArenaModelOption, ...]:
        option_locator = page.locator('[role="option"]')
        count = await option_locator.count()
        models: list[ArenaModelOption] = []
        seen: set[str] = set()
        for index in range(count):
            option = option_locator.nth(index)
            raw_text = (await option.inner_text(timeout=2000)).strip()
            lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
            if not lines:
                continue
            label = lines[0]
            if label in seen:
                continue
            seen.add(label)
            models.append(ArenaModelOption(label=label, description=" ".join(lines[1:])))
        return tuple(models)

    async def _select_model_category(self, page: Page, category_label: str) -> None:
        buttons = page.locator("button")
        count = await buttons.count()
        for index in range(count):
            button = buttons.nth(index)
            try:
                if not await button.is_visible():
                    continue
                if (await button.inner_text(timeout=1000)).strip() != category_label:
                    continue
                await button.click(timeout=3000)
                await page.wait_for_timeout(600)
                return
            except Exception:
                continue
        raise ArenaAutomationError(f"Arena не показала вкладку моделей '{category_label}'.")

    async def _current_model_label(self, page: Page) -> str:
        result = await page.evaluate(
            """() => {
                const normalize = (value) => (value || '').replace(/\\s+/g, ' ').trim();
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && rect.width >= 24
                        && rect.height >= 24;
                };
                const blocked = new Set(['direct', 'new chat', 'leaderboard', 'search']);
                const buttons = Array.from(document.querySelectorAll('button'))
                    .filter(visible)
                    .map((button) => {
                        const rect = button.getBoundingClientRect();
                        const text = normalize(button.innerText || button.textContent || '');
                        return { rect, text };
                    })
                    .filter(({ rect, text }) =>
                        rect.top <= 72
                        && rect.left >= 150
                        && text
                        && !blocked.has(text.toLowerCase())
                    )
                    .sort((left, right) => left.rect.left - right.rect.left);
                return buttons[0]?.text || '';
            }""",
        )
        return str(result or "").strip()

    async def _select_model_on_page(self, page: Page, model_name: str) -> None:
        await self._open_model_menu(page)
        options = page.locator('[role="option"]')
        count = await options.count()
        for index in range(count):
            option = options.nth(index)
            raw_text = (await option.inner_text(timeout=1500)).strip()
            lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
            if lines and lines[0] == model_name:
                await option.click(timeout=4000)
                await page.wait_for_timeout(600)
                return
        raise ArenaAutomationError(f"Arena не нашла модель '{model_name}' в текущем режиме.")

    def _preferred_mode_url(self, user_id: int) -> str:
        return self._mode_url(self._selected_mode_key(self._read_account_metadata(user_id)))

    def _mode_url(self, mode_key: str) -> str:
        mode = get_mode_definition(mode_key)
        parsed = urlsplit(self._settings.arena_base_url)
        return f"{parsed.scheme}://{parsed.netloc}{mode.route_path}"

    @staticmethod
    def _catalog_looks_incomplete(mode_key: str, models: tuple[ArenaModelOption, ...]) -> bool:
        if mode_key == "text":
            return len(models) < 20
        if mode_key == "search":
            return len(models) < 5
        if mode_key == "image":
            return len(models) < 5
        return not models

    @staticmethod
    def _route_matches(current_url: str, target_url: str) -> bool:
        current = urlsplit(current_url)
        target = urlsplit(target_url)
        return (
            current.scheme == target.scheme
            and current.netloc == target.netloc
            and current.path.rstrip("/") == target.path.rstrip("/")
        )

    def _clear_user_state(self, user_id: int) -> None:
        self._storage_state_path(user_id).unlink(missing_ok=True)
        self._account_metadata_path(user_id).unlink(missing_ok=True)

    def _ensure_user_storage_dir_writable(self, user_id: int) -> None:
        user_dir = self._user_dir(user_id)
        user_dir.mkdir(parents=True, exist_ok=True)
        if os.access(user_dir, os.W_OK):
            return
        raise ArenaAutomationError(
            "Каталог Arena-сессии недоступен для записи: "
            f"{user_dir}. На VPS нужно выполнить chown -R arena-bot:arena-bot "
            "/opt/arena-telegram-proxy-bot/sessions /opt/arena-telegram-proxy-bot/logs"
        )

    async def _invalidate_user_session(self, user_id: int) -> None:
        self._clear_user_state(user_id)
        user_session = self._sessions.get(user_id)
        if user_session and user_session.context:
            await user_session.context.close()
            user_session.context = None
            user_session.page = None

    def _ensure_verification_tools(self) -> None:
        missing = [
            tool
            for tool in ("Xvfb", "openbox", "x11vnc", "websockify")
            if not shutil.which(tool)
        ]
        if missing:
            raise ArenaAutomationError(
                "На VPS не установлены инструменты verification browser: "
                + ", ".join(missing)
                + ". Нужно установить xvfb openbox x11vnc novnc websockify."
            )

    def _allocate_verification_slot(self) -> int:
        used_ports = {session.web_port for session in self._verification_sessions.values()}
        total = self._settings.verification_port_end - self._settings.verification_port_start + 1
        for slot in range(total):
            port = self._settings.verification_port_start + slot
            if port not in used_ports and self._port_available(port):
                return slot
        raise ArenaAutomationError("Нет свободных verification browser портов. Попробуйте позже.")

    def _verification_url(self, web_port: int) -> str:
        host = self._settings.verification_public_host or "127.0.0.1"
        scheme = self._settings.verification_public_scheme
        return (
            f"{scheme}://{host}:{web_port}/vnc.html"
            f"?host={host}&port={web_port}&autoconnect=true&resize=scale"
        )

    @staticmethod
    def _port_available(port: int) -> bool:
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("0.0.0.0", port))
            except OSError:
                return False
        return True

    @staticmethod
    async def _terminate_process(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()

    @staticmethod
    def _clean_answer(text: str, prompt: str) -> str:
        cleaned = text.strip()
        prompt_key = ArenaSessionManager._candidate_key(prompt)
        if prompt and ArenaSessionManager._candidate_key(cleaned) == prompt_key:
            return ""
        if prompt and cleaned.startswith(prompt):
            cleaned = cleaned[len(prompt) :].strip()
        lines = [
            line.strip()
            for line in cleaned.splitlines()
            if line.strip()
            and line.strip().lower()
            not in {
                "send",
                "submit",
                "new chat",
                "battle mode",
                "add files",
                "direct",
                "max",
                "generating...",
                "assistant a",
                "assistant b",
            }
        ]
        return "\n".join(lines).strip()

    @staticmethod
    def _candidate_key(text: str) -> str:
        return re.sub(r"\s+", " ", text or "").strip().casefold()

    @staticmethod
    def _is_chrome_text(text: str, prompt: str) -> bool:
        key = ArenaSessionManager._candidate_key(text)
        prompt_key = ArenaSessionManager._candidate_key(prompt)
        if not key or key == prompt_key:
            return True
        if prompt_key and prompt_key in key and len(key) <= len(prompt_key) + 20:
            return True

        chrome_markers = (
            "experience the frontier",
            "follow us for the latest",
            "inputs are processed",
            "third-party ai",
            "leaderboard",
            "get more done with agents",
            "terms of use",
            "privacy policy",
            "cookies",
            "security verification",
            "protected by recaptcha",
            "please complete this quick security check",
            "visit id:",
            "trace id:",
            "something unexpected happened",
            "we gave clear instructions",
        )
        if any(marker in key for marker in chrome_markers):
            return True
        if key in {"direct", "max", "add files", "assistant a", "assistant b", "generating"}:
            return True
        return False
