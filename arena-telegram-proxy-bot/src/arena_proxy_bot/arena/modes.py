from dataclasses import dataclass


@dataclass(frozen=True)
class ArenaModeDefinition:
    key: str
    label: str
    route_path: str
    model_category: str
    summary: str
    capabilities: str
    purpose: str
    force_model: str | None = None


@dataclass(frozen=True)
class ArenaModelOption:
    label: str
    description: str = ""


@dataclass(frozen=True)
class ArenaModePanel:
    mode: ArenaModeDefinition
    current_model: str
    models: tuple[ArenaModelOption, ...]


DEFAULT_MODE_KEY = "text"
ARENA_MODE_ORDER = ("text", "image", "search", "vip")

ARENA_MODES: dict[str, ArenaModeDefinition] = {
    "text": ArenaModeDefinition(
        key="text",
        label="Text",
        route_path="/text/direct",
        model_category="Text",
        summary="Обычный текстовый чат Arena с ручным выбором LLM.",
        capabilities="Диалог, reasoning, анализ, код, длинные ответы.",
        purpose="Когда нужен обычный чат без веб-поиска и без генерации изображений.",
    ),
    "image": ArenaModeDefinition(
        key="image",
        label="Image",
        route_path="/image/direct",
        model_category="Image",
        summary="Режим генерации изображений Arena.",
        capabilities="Иллюстрации, концепты, визуальные идеи, референсы.",
        purpose="Когда результат нужен в виде картинки, а не текстового ответа.",
    ),
    "search": ArenaModeDefinition(
        key="search",
        label="Search",
        route_path="/search/direct",
        model_category="Search",
        summary="Режим Arena с веб-поиском и search-capable моделями.",
        capabilities="Актуальные данные, поиск по сайтам, новости, свежие факты.",
        purpose="Когда важна свежая информация и ответы с учетом веб-источников.",
    ),
    "vip": ArenaModeDefinition(
        key="vip",
        label="Vip",
        route_path="/text/direct",
        model_category="Text",
        summary="Пресет Arena Max с автоматическим выбором сильнейшей модели.",
        capabilities="Лучшее качество по умолчанию без ручного перебора моделей.",
        purpose="Когда нужен максимально сильный режим одним нажатием.",
        force_model="Max",
    ),
}


def get_mode_definition(mode_key: str | None) -> ArenaModeDefinition:
    if not mode_key:
        return ARENA_MODES[DEFAULT_MODE_KEY]
    return ARENA_MODES.get(mode_key.lower(), ARENA_MODES[DEFAULT_MODE_KEY])
