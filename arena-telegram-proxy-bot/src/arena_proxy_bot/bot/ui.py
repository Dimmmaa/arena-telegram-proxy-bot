from math import ceil

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from arena_proxy_bot.arena.modes import ArenaModePanel, get_mode_definition

MODE_CALLBACK_PREFIX = "arena:mode"
MODEL_CALLBACK_PREFIX = "arena:model"
PAGE_CALLBACK_PREFIX = "arena:page"
MODELS_PER_PAGE = 8


def build_mode_keyboard(panel: ArenaModePanel, *, page: int = 0) -> InlineKeyboardMarkup:
    models = list(panel.models)
    total_pages = max(1, ceil(len(models) / MODELS_PER_PAGE)) if models else 1
    page = max(0, min(page, total_pages - 1))
    start = page * MODELS_PER_PAGE
    end = start + MODELS_PER_PAGE

    rows: list[list[InlineKeyboardButton]] = [
        [
            _mode_button("text", panel.mode.key == "text"),
            _mode_button("image", panel.mode.key == "image"),
        ],
        [
            _mode_button("search", panel.mode.key == "search"),
            _mode_button("vip", panel.mode.key == "vip"),
        ],
    ]

    for index, model in enumerate(models[start:end], start=start):
        label = model.label
        if model.label == panel.current_model:
            label = f"✓ {label}"
        rows.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"{MODEL_CALLBACK_PREFIX}:{panel.mode.key}:{index}",
                )
            ]
        )

    if total_pages > 1:
        nav_row = [
            InlineKeyboardButton(
                text="◀",
                callback_data=f"{PAGE_CALLBACK_PREFIX}:{panel.mode.key}:{max(page - 1, 0)}",
            ),
            InlineKeyboardButton(
                text=f"{page + 1}/{total_pages}",
                callback_data=f"{PAGE_CALLBACK_PREFIX}:{panel.mode.key}:{page}",
            ),
            InlineKeyboardButton(
                text="▶",
                callback_data=f"{PAGE_CALLBACK_PREFIX}:{panel.mode.key}:{min(page + 1, total_pages - 1)}",
            ),
        ]
        rows.append(nav_row)

    return InlineKeyboardMarkup(inline_keyboard=rows)


def render_mode_panel(panel: ArenaModePanel) -> str:
    selected = next((model for model in panel.models if model.label == panel.current_model), None)
    description = selected.description if selected else ""
    lines = [
        f"Режим: {panel.mode.label}",
        f"Модель: {panel.current_model}",
        f"Назначение: {panel.mode.summary}",
        f"Возможности: {panel.mode.capabilities}",
        f"Для чего: {panel.mode.purpose}",
        f"Маршрут Arena: {panel.mode.route_path}",
        f"Доступно моделей: {len(panel.models)}",
    ]
    if description:
        lines.append(f"Описание модели: {description}")
    lines.append("")
    lines.append("Выберите режим и модель кнопками ниже.")
    return "\n".join(lines)


def _mode_button(mode_key: str, selected: bool) -> InlineKeyboardButton:
    mode = get_mode_definition(mode_key)
    text = mode.label
    if selected:
        text = f"[{text}]"
    return InlineKeyboardButton(text=text, callback_data=f"{MODE_CALLBACK_PREFIX}:{mode.key}")
