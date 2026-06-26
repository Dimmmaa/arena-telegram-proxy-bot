import asyncio
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from playwright.async_api import Locator, Page, async_playwright


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


async def _first_visible(locator: Locator) -> Locator | None:
    count = await locator.count()
    for index in range(min(count, 20)):
        candidate = locator.nth(index)
        try:
            if await candidate.is_visible(timeout=500):
                return candidate
        except Exception:
            continue
    return None


async def _find_input(page: Page) -> Locator:
    for selector in (
        "textarea:not([disabled])",
        "[contenteditable='true']",
        "[role='textbox']",
        "input[type='text']:not([disabled])",
    ):
        locator = await _first_visible(page.locator(selector))
        if locator:
            return locator
    raise RuntimeError("chat input not found")


async def _buttons_near_input(input_box: Locator) -> list[dict[str, object]]:
    return await input_box.evaluate(
        """(input) => {
            const normalize = (value) => (value || '').replace(/\\s+/g, ' ').trim();
            const inputRect = input.getBoundingClientRect();
            const visible = (el) => {
                const style = window.getComputedStyle(el);
                const rect = el.getBoundingClientRect();
                return style.display !== 'none'
                    && style.visibility !== 'hidden'
                    && rect.width >= 15
                    && rect.height >= 15;
            };
            return Array.from(document.querySelectorAll('button, [role="button"]'))
                .filter((button) => visible(button))
                .map((button) => {
                    const rect = button.getBoundingClientRect();
                    return {
                        text: normalize(button.innerText),
                        aria: normalize(button.getAttribute('aria-label')),
                        title: normalize(button.getAttribute('title')),
                        disabled: Boolean(button.disabled),
                        ariaDisabled: button.getAttribute('aria-disabled'),
                        dataDisabled: button.getAttribute('data-disabled'),
                        className: button.className,
                        rect: {
                            left: Math.round(rect.left),
                            top: Math.round(rect.top),
                            right: Math.round(rect.right),
                            bottom: Math.round(rect.bottom),
                            width: Math.round(rect.width),
                            height: Math.round(rect.height),
                        },
                        nearInput:
                            rect.top >= inputRect.top - 140
                            && rect.bottom <= inputRect.bottom + 140
                            && rect.left >= inputRect.left - 30
                            && rect.right <= inputRect.right + 30,
                    };
                });
        }""",
    )


async def _input_value(input_box: Locator) -> str:
    return await input_box.evaluate(
        """(input) => {
            if ('value' in input) return input.value;
            return input.innerText || input.textContent || '';
        }"""
    )


async def _fill_prompt(page: Page, input_box: Locator, prompt: str) -> None:
    await input_box.click()
    await page.keyboard.press("Control+A")
    await page.keyboard.press("Backspace")
    await page.keyboard.insert_text(prompt)


async def _click_send(page: Page) -> None:
    await page.get_by_role("button", name=re.compile("send", re.I)).last.click(timeout=5000)


async def _click_dialog_close(page: Page) -> bool:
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
            const dialogs = Array.from(document.querySelectorAll('[role="dialog"]')).filter(visible);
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
        }"""
    )
    if not target:
        return False
    print(f"CLICK_DIALOG_CLOSE: {target['label']}")
    await page.mouse.click(float(target["x"]), float(target["y"]))
    return True


async def main() -> int:
    prompt = os.getenv("ARENA_INSPECT_PROMPT", "How many hours are in a day? Answer briefly.")
    diagnostics_dir = Path("logs") / "diagnostics"
    diagnostics_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=_env_bool("ARENA_HEADLESS", False),
            args=["--disable-dev-shm-usage", "--no-sandbox"],
        )
        context = await browser.new_context(viewport={"width": 1365, "height": 768})
        page = await context.new_page()

        page.on("console", lambda msg: print(f"CONSOLE {msg.type}: {msg.text[:500]}", flush=True))
        page.on("pageerror", lambda exc: print(f"PAGEERROR: {exc}", flush=True))
        page.on(
            "requestfailed",
            lambda request: print(
                f"REQUEST_FAILED {request.method} {request.url} {request.failure}",
                flush=True,
            ),
        )
        page.on(
            "response",
            lambda response: print(
                f"RESPONSE {response.status} {response.url}",
                flush=True,
            )
            if any(part in response.url for part in ("/api/", "/rpc/", "/trpc/", "recaptcha"))
            else None,
        )

        await page.goto(
            os.getenv("ARENA_BASE_URL", "https://arena.ai/text/direct"),
            wait_until="domcontentloaded",
            timeout=60000,
        )
        await page.wait_for_timeout(8000)

        input_box = await _find_input(page)
        await _fill_prompt(page, input_box, prompt)
        await page.wait_for_timeout(1200)

        print("BEFORE_BUTTONS:")
        print(json.dumps(await _buttons_near_input(input_box), ensure_ascii=False, indent=2))

        print("CLICK_1_SEND")
        await _click_send(page)
        await page.wait_for_timeout(3000)

        agree = page.get_by_role("button", name=re.compile(r"^agree$", re.I))
        if await agree.count():
            visible_agree = await _first_visible(agree)
            if visible_agree:
                print("CLICK_AGREE")
                await visible_agree.click(timeout=5000)
                await page.wait_for_timeout(8000)
                await _click_dialog_close(page)
                await page.wait_for_timeout(2000)
                input_box = await _find_input(page)
                await _fill_prompt(page, input_box, prompt)
                await page.wait_for_timeout(1500)
                print("BUTTONS_AFTER_AGREE:")
                print(json.dumps(await _buttons_near_input(input_box), ensure_ascii=False, indent=2))
                print("CLICK_2_SEND")
                await _click_send(page)

        await page.wait_for_timeout(30000)

        print(f"URL_AFTER: {page.url}")
        print(f"INPUT_AFTER: {await _input_value(input_box)}")
        print("BODY_AFTER:")
        print((await page.locator("body").inner_text(timeout=5000))[:4000])
        print("AFTER_BUTTONS:")
        print(json.dumps(await _buttons_near_input(input_box), ensure_ascii=False, indent=2))

        screenshot = diagnostics_dir / f"{stamp}-inspect-submit.png"
        html = diagnostics_dir / f"{stamp}-inspect-submit.html"
        await page.screenshot(path=str(screenshot), full_page=True)
        html.write_text(await page.content(), encoding="utf-8")
        print(f"DIAGNOSTICS: {screenshot} {html}")

        await context.close()
        await browser.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
