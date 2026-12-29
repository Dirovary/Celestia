"""PNG-карточки Celestia (v5): 900x420, Pillow в asyncio.to_thread.

Публичное API:
    await render_user_card(user_data: dict, avatar_bytes: bytes | None) -> bytes
    await render_system_card(stats: dict) -> bytes
    status_label(status, is_bot=False) -> str

user_data: name, username, id, dc_id, is_premium, is_bot, is_owner, status
stats:     uptime, ping_ms, modules_active, prefix, version,
           ram_percent, ram_used_mb, cpu_percent, online

Шрифты (шаг 4):
• поиск НЕ выполняется на импорте — только при первом рисовании, то есть
  внутри asyncio.to_thread, а не в event loop;
• первым просматривается assets/fonts/ проекта: положите туда DejaVuSans.ttf
  и DejaVuSans-Bold.ttf, и кириллица будет работать на любой системе;
• если настоящего шрифта нет, встроенный фолбэк Pillow не знает кириллицы —
  имена транслитерируются (Anna вместо ????), а не превращаются в вопросы;
• если фолбэк bitmap (Pillow без FreeType), якоря ls/lm/mm/rs считаются
  вручную: такой шрифт понимает только "la".

Фон и звёзды детерминированы, поэтому кэшируются и копируются.
Никаких Unicode-глифов интерфейса: звёзды/ромбы/маркеры рисуются вектором.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import random
import threading
from pathlib import Path
from typing import Any, Iterable

from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 900, 420

BG_TOP = (6, 7, 10)
BG_BOTTOM = (15, 20, 36)
BENTO_FILL = (13, 18, 32)
BENTO_LINE = (30, 41, 59)
TRACK_BG = (26, 34, 54)
TRACK_LINE = (42, 54, 85)
BAR_FROM = (99, 102, 241)
BAR_TO = (6, 182, 212)

TEXT_MAIN = (233, 238, 250)
TEXT_DIM = (139, 152, 178)
TEXT_FAINT = (96, 110, 138)
ACCENT = (99, 102, 241)
CYAN = (56, 189, 248)

OWNER_BG, OWNER_LINE, OWNER_TEXT = (46, 36, 13), (245, 158, 11), (251, 191, 36)
PREMIUM_BG, PREMIUM_LINE, PREMIUM_TEXT = (38, 30, 62), (139, 92, 246), (196, 181, 253)
BOT_BG, BOT_LINE, BOT_TEXT = (12, 38, 46), (14, 165, 233), (125, 211, 252)
USER_BG, USER_LINE, USER_TEXT = (22, 28, 44), (51, 65, 85), (148, 163, 184)

ONLINE_DOT = (34, 197, 94)
OFFLINE_DOT = (100, 116, 139)

_RESAMPLING = getattr(Image, "Resampling", Image)
_BASE_DIR = Path(__file__).resolve().parent.parent


def _font_dirs() -> tuple[Path, ...]:
    dirs = [
        _BASE_DIR / "assets" / "fonts",       # шрифты проекта — высший приоритет
        Path("C:/Windows/Fonts"),
        Path("/usr/share/fonts"),
        Path("/usr/local/share/fonts"),
        Path("/system/fonts"),
        Path("/data/data/com.termux/files/usr/share/fonts"),
    ]
    with contextlib.suppress(Exception):
        dirs.append(Path.home() / ".fonts")
    return tuple(dirs)


# Первыми идут шрифты с кириллицей.
_REGULAR_NAMES = (
    "DejaVuSans.ttf", "NotoSans-Regular.ttf", "Roboto-Regular.ttf",
    "LiberationSans-Regular.ttf", "FreeSans.ttf", "segoeui.ttf", "arial.ttf",
)
_BOLD_NAMES = (
    "DejaVuSans-Bold.ttf", "NotoSans-Bold.ttf", "Roboto-Bold.ttf",
    "LiberationSans-Bold.ttf", "FreeSansBold.ttf", "segoeuib.ttf", "arialbd.ttf",
)

_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "і": "i", "ї": "yi", "є": "ye", "ґ": "g",
}


def _find_font(names: Iterable[str]) -> Path | None:
    """Сначала дешёвые прямые попадания, и только потом рекурсивный обход."""
    dirs = _font_dirs()
    for directory in dirs:
        for name in names:
            direct = directory / name
            with contextlib.suppress(OSError):
                if direct.is_file():
                    return direct
    wanted = {n.lower() for n in names}
    for directory in dirs:
        try:
            if not directory.is_dir():
                continue
            for path in directory.rglob("*.ttf"):
                if path.name.lower() in wanted:
                    return path
        except OSError:
            continue
    return None


def _warn_no_fonts() -> None:
    try:
        from core.logs import log_event
        log_event(
            "WARNING",
            "Шрифты не найдены: карточки используют встроенный фолбэк "
            "(кириллица транслитерируется). Положи DejaVuSans.ttf и "
            "DejaVuSans-Bold.ttf в assets/fonts/ — см. assets/fonts/README.md",
            source="renderer",
        )
    except Exception:  # noqa: BLE001 — renderer работает и без ядра
        pass


class _Fonts:
    """Ленивый потокобезопасный кэш шрифтов."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._resolved = False
        self.regular_path: Path | None = None
        self.bold_path: Path | None = None
        self._fallback_truetype = False
        self._cache: dict[tuple[int, bool], Any] = {}

    def _resolve(self) -> None:
        if self._resolved:
            return
        with self._lock:
            if self._resolved:
                return
            self.regular_path = _find_font(_REGULAR_NAMES)
            self.bold_path = _find_font(_BOLD_NAMES) or self.regular_path
            if self.regular_path is None:
                try:
                    probe = ImageFont.load_default(size=20)
                except TypeError:
                    probe = ImageFont.load_default()
                self._fallback_truetype = isinstance(probe, ImageFont.FreeTypeFont)
                _warn_no_fonts()
            self._resolved = True

    @property
    def truetype(self) -> bool:
        """FreeType-шрифт: можно пользоваться якорями draw.text."""
        self._resolve()
        return self.regular_path is not None or self._fallback_truetype

    @property
    def limited(self) -> bool:
        """Нет настоящего шрифта → кириллицы нет, нужна транслитерация."""
        self._resolve()
        return self.regular_path is None

    def get(self, size: int, bold: bool = False) -> Any:
        self._resolve()
        key = (size, bold)
        font = self._cache.get(key)
        if font is not None:
            return font
        with self._lock:
            font = self._cache.get(key)
            if font is not None:
                return font
            path = self.bold_path if bold else self.regular_path
            if path is not None:
                try:
                    font = ImageFont.truetype(str(path), size)
                except Exception:  # noqa: BLE001 — битый файл шрифта
                    font = None
            if font is None:
                try:
                    font = ImageFont.load_default(size=size)
                except TypeError:
                    font = ImageFont.load_default()
            self._cache[key] = font
            return font

    def report(self) -> dict[str, Any]:
        self._resolve()
        return {
            "regular": str(self.regular_path) if self.regular_path else None,
            "bold": str(self.bold_path) if self.bold_path else None,
            "truetype": self.truetype,
            "limited": self.limited,
        }


FONTS = _Fonts()


def _sanitize(text: Any) -> str:
    """Фолбэк без кириллицы: транслитерация вместо '?'."""
    text = "" if text is None else str(text)
    if not FONTS.limited:
        return text
    out: list[str] = []
    for ch in text:
        low = ch.lower()
        if low in _TRANSLIT:
            piece = _TRANSLIT[low]
            if ch.isupper() and piece:
                piece = piece[0].upper() + piece[1:]
            out.append(piece)
        else:
            out.append(ch)
    return "".join(out).encode("latin-1", "replace").decode("latin-1")


def _metrics(font: Any) -> tuple[int, int]:
    try:
        return font.getmetrics()
    except AttributeError:
        size = int(getattr(font, "size", 12) or 12)
        return size, max(2, size // 4)


def _text(draw: ImageDraw.ImageDraw, xy: tuple[float, float], value: Any,
          size: int, fill: tuple[int, int, int], bold: bool = False,
          anchor: str = "ls") -> None:
    text = _sanitize(value)
    if not text:
        return
    font = FONTS.get(size, bold)
    if FONTS.truetype:
        draw.text(xy, text, font=font, fill=fill, anchor=anchor)
        return

    # Bitmap-фолбэк понимает только anchor="la" — считаем смещение сами.
    x, y = float(xy[0]), float(xy[1])
    try:
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    except Exception:  # noqa: BLE001
        width, height = font.getsize(text)
        left, top, right, bottom = 0, 0, width, height
    width, height = right - left, bottom - top
    ha = anchor[0] if anchor else "l"
    va = anchor[1] if len(anchor) > 1 else "a"
    ascent, descent = _metrics(font)

    if ha == "m":
        x -= left + width / 2
    elif ha == "r":
        x -= left + width
    else:
        x -= left

    if va == "s":
        y -= ascent
    elif va == "m":
        y -= (top + bottom) / 2
    elif va == "t":
        y -= top
    elif va == "b":
        y -= bottom
    elif va == "d":
        y -= ascent + descent

    draw.text((x, y), text, font=font, fill=fill)


def _width(value: Any, size: int, bold: bool = False) -> float:
    font = FONTS.get(size, bold)
    text = _sanitize(value)
    try:
        return float(font.getlength(text))
    except AttributeError:
        return float(font.getsize(text)[0])


def _fit(value: Any, size: int, max_w: float, bold: bool = False) -> str:
    """Обрезает строку по пиксельной ширине с многоточием (ASCII '...')."""
    text = _sanitize(value)
    if _width(text, size, bold) <= max_w:
        return text
    ellipsis = "..."
    while text and _width(text + ellipsis, size, bold) > max_w:
        text = text[:-1]
    return (text + ellipsis) if text else ellipsis


def _baseline_y(font: Any, top: float) -> float:
    ascent, _descent = _metrics(font)
    return top + ascent


def _lerp(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return tuple(int(round(x + (y - x) * t)) for x, y in zip(a, b))  # type: ignore[return-value]


def _background() -> Image.Image:
    img = Image.new("RGB", (W, H), BG_TOP)
    draw = ImageDraw.Draw(img)
    for y in range(H):
        draw.line([(0, y), (W, y)], fill=_lerp(BG_TOP, BG_BOTTOM, y / (H - 1)))
    return img


def _star4(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float,
           fill: tuple[int, ...], waist: float = 0.26) -> None:
    w = r * waist
    draw.polygon(
        [(cx, cy - r), (cx + w, cy - w), (cx + r, cy), (cx + w, cy + w),
         (cx, cy + r), (cx - w, cy + w), (cx - r, cy), (cx - w, cy - w)],
        fill=fill,
    )


def _diamond(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float,
             fill: tuple[int, ...]) -> None:
    draw.polygon([(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)], fill=fill)


def _marker(draw: ImageDraw.ImageDraw, x: float, cy: float,
            fill: tuple[int, ...]) -> None:
    draw.polygon([(x, cy - 4), (x + 5, cy), (x, cy + 4)], fill=fill)


def _stars(img: Image.Image, keep_out: list[tuple[int, int, int, int]],
           count: int = 90, seed: int = 7) -> None:
    """Звёзды rejection-sampling: не залезают в текстовые зоны."""
    rng = random.Random(seed)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    placed = 0
    for _ in range(count * 12):
        if placed >= count:
            break
        x = rng.randint(4, W - 5)
        y = rng.randint(4, H - 5)
        if any(x0 <= x <= x1 and y0 <= y <= y1 for x0, y0, x1, y1 in keep_out):
            continue
        r = rng.choice((1, 1, 1, 2))
        alpha = rng.randint(26, 96)
        if r == 2 and rng.random() < 0.35:
            _star4(draw, x, y, 3.2, (190, 210, 255, alpha))
        else:
            draw.ellipse([x - r, y - r, x + r, y + r], fill=(200, 216, 255, alpha))
        placed += 1
    img.paste(Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB"), (0, 0))


_BASE_CACHE: dict[str, Image.Image] = {}
_BASE_LOCK = threading.Lock()


def _base(kind: str, keep_out: list[tuple[int, int, int, int]]) -> Image.Image:
    """Градиент + звёзды одинаковы между вызовами — считаем один раз."""
    with _BASE_LOCK:
        cached = _BASE_CACHE.get(kind)
        if cached is None:
            cached = _background()
            _stars(cached, keep_out)
            _BASE_CACHE[kind] = cached
        return cached.copy()


def _bento(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int],
           radius: int = 16) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=BENTO_FILL, outline=BENTO_LINE, width=1)


def _badge(draw: ImageDraw.ImageDraw, right: float, cy: float, label: str,
           bg: tuple[int, int, int], line: tuple[int, int, int],
           fg: tuple[int, int, int], star: bool = False) -> float:
    """Бейдж с правым якорем; возвращает левый край (для стыковки бейджей)."""
    size = 13
    text = _sanitize(label)
    tw = _width(text, size, True)
    pad_x, pad_y = 12, 7
    icon = 16 if star else 0
    width = tw + pad_x * 2 + icon
    height = size + pad_y * 2
    x0 = right - width
    y0 = cy - height / 2
    draw.rounded_rectangle([x0, y0, right, y0 + height], radius=int(height / 2),
                           fill=bg, outline=line, width=1)
    tx = x0 + pad_x
    if star:
        _star4(draw, tx + 5, cy, 5.4, fg)
        tx += icon
    _text(draw, (tx, cy), text, size, fg, bold=True, anchor="lm")
    return x0


def _scale(draw: ImageDraw.ImageDraw, img: Image.Image,
           box: tuple[int, int, int, int], ratio: float) -> None:
    """Трек + градиентный бар + glow кончика."""
    x0, y0, x1, y1 = box
    ratio = max(0.0, min(1.0, float(ratio)))
    height = y1 - y0
    draw.rounded_rectangle(box, radius=height // 2, fill=TRACK_BG, outline=TRACK_LINE, width=1)
    fill_w = int((x1 - x0) * ratio)
    if fill_w < 3:
        return
    bar = Image.new("RGB", (fill_w, height))
    bd = ImageDraw.Draw(bar)
    for x in range(fill_w):
        bd.line([(x, 0), (x, height)], fill=_lerp(BAR_FROM, BAR_TO, x / max(1, fill_w - 1)))
    mask = Image.new("L", (fill_w, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, fill_w - 1, height - 1],
                                           radius=height // 2, fill=255)
    img.paste(bar, (x0, y0), mask)
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    tip_x = x0 + fill_w - 2
    tip_y = (y0 + y1) // 2
    gd.ellipse([tip_x - 7, tip_y - 7, tip_x + 7, tip_y + 7], fill=(*BAR_TO, 110))
    glow = glow.filter(ImageFilter.GaussianBlur(4))
    img.paste(Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB"), (0, 0))


def _avatar(img: Image.Image, avatar_bytes: bytes | None,
            box: tuple[int, int, int, int], initials: str) -> None:
    x0, y0, x1, y1 = box
    size = (x1 - x0, y1 - y0)
    tile = Image.new("RGB", size, (18, 24, 40))
    if avatar_bytes:
        try:
            photo = Image.open(io.BytesIO(avatar_bytes)).convert("RGB")
            side = min(photo.size)
            left = (photo.width - side) // 2
            top = (photo.height - side) // 2
            photo = photo.crop((left, top, left + side, top + side))
            tile = photo.resize(size, _RESAMPLING.LANCZOS)
        except Exception:  # noqa: BLE001 — битые байты не роняют карточку
            tile = Image.new("RGB", size, (18, 24, 40))
    else:
        td = ImageDraw.Draw(tile)
        _text(td, (size[0] / 2, size[1] / 2), initials[:2].upper() or "?",
              44, TEXT_DIM, bold=True, anchor="mm")
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, size[0] - 1, size[1] - 1], radius=20, fill=255)
    img.paste(tile, (x0, y0), mask)
    ImageDraw.Draw(img).rounded_rectangle(box, radius=20, outline=BENTO_LINE, width=1)


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# --------------------------------------------------------------------------
# Нормализация значений
# --------------------------------------------------------------------------
_STATUS_LABELS = {
    "online": "Online",
    "offline": "Offline",
    "recently": "Recently",
    "last_week": "Last week",
    "last_month": "Last month",
    "long_ago": "Long ago",
}


def status_label(status: Any, is_bot: bool = False) -> str:
    """enums.UserStatus | str | None -> читаемая латинская подпись."""
    if is_bot:
        return "Bot"
    if status is None:
        return "Unknown"
    value = getattr(status, "value", status)
    key = str(value).strip().lower()
    if key.startswith("userstatus."):
        key = key.split(".", 1)[1]
    if not key or key in {"none", "null"}:
        return "Unknown"
    return _STATUS_LABELS.get(key, key.replace("_", " ").capitalize())


def _dash(value: Any) -> str:
    if value is None:
        return "-"
    text = str(value).strip()
    return text if text and text.lower() not in {"none", "null"} else "-"


def _initials(name: str) -> str:
    parts = [p for p in str(name or "").split() if p]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2]
    return parts[0][0] + parts[1][0]


# --------------------------------------------------------------------------
# Карточка пользователя
# --------------------------------------------------------------------------
def _render_user_sync(user_data: dict[str, Any], avatar_bytes: bytes | None) -> bytes:
    name = _dash(user_data.get("name"))
    username = user_data.get("username")
    username_text = "-" if not username or username == "-" else f"@{str(username).lstrip('@')}"
    is_owner = bool(user_data.get("is_owner"))
    is_premium = bool(user_data.get("is_premium"))
    is_bot = bool(user_data.get("is_bot"))
    status_text = status_label(user_data.get("status"), is_bot=is_bot)
    online = status_text == "Online"

    img = _base("user", [(24, 24, 620, 200), (24, 210, 876, 400)])
    draw = ImageDraw.Draw(img)

    # --- шапка ---
    _star4(draw, 40, 46, 9, ACCENT)
    _text(draw, (58, 46), "CELESTIA", 15, TEXT_DIM, bold=True, anchor="lm")
    _text(draw, (58 + _width("CELESTIA", 15, True) + 12, 46), "/ PROFILE",
          15, TEXT_FAINT, anchor="lm")

    badge_right = W - 32
    if is_owner:
        badge_right = _badge(draw, badge_right, 46, "OWNER",
                             OWNER_BG, OWNER_LINE, OWNER_TEXT, star=True) - 8
    elif is_bot:
        badge_right = _badge(draw, badge_right, 46, "BOT", BOT_BG, BOT_LINE, BOT_TEXT) - 8
    elif is_premium:
        badge_right = _badge(draw, badge_right, 46, "PREMIUM",
                             PREMIUM_BG, PREMIUM_LINE, PREMIUM_TEXT) - 8
    else:
        badge_right = _badge(draw, badge_right, 46, "USER", USER_BG, USER_LINE, USER_TEXT) - 8

    # --- аватар + имя ---
    _avatar(img, avatar_bytes, (32, 78, 158, 204), _initials(name))
    draw = ImageDraw.Draw(img)
    name_x = 180
    name_max = max(120, badge_right - name_x - 8)
    _text(draw, (name_x, 118), _fit(name, 30, name_max, True), 30, TEXT_MAIN,
          bold=True, anchor="ls")
    _text(draw, (name_x, 148), _fit(username_text, 17, 320), 17, CYAN, anchor="ls")

    dot_x, dot_y = name_x + 4, 176
    dot_color = ONLINE_DOT if online else OFFLINE_DOT
    draw.ellipse([dot_x - 4, dot_y - 4, dot_x + 4, dot_y + 4], fill=dot_color)
    _text(draw, (dot_x + 14, dot_y), _fit(status_text, 15, 300), 15, TEXT_DIM, anchor="lm")

    # --- bento 2x2: ID / DC / Type / Status ---
    cells = [
        ("ID", _dash(user_data.get("id")), TEXT_MAIN),
        ("DC", _dash(user_data.get("dc_id")), TEXT_MAIN),
        ("Type",
         "Owner" if is_owner else ("Bot" if is_bot else ("Premium" if is_premium else "User")),
         OWNER_TEXT if is_owner else (BOT_TEXT if is_bot else
                                      (PREMIUM_TEXT if is_premium else TEXT_MAIN))),
        ("Status", status_text, ONLINE_DOT if online else TEXT_MAIN),
    ]
    grid_x0, grid_y0 = 32, 226
    cell_w, cell_h, gap = 408, 76, 16
    for index, (label, value, color) in enumerate(cells):
        col, row = index % 2, index // 2
        x0 = grid_x0 + col * (cell_w + gap)
        y0 = grid_y0 + row * (cell_h + gap)
        x1, y1 = x0 + cell_w, y0 + cell_h
        _bento(draw, (x0, y0, x1, y1))
        cy = (y0 + y1) / 2
        _marker(draw, x0 + 18, cy, ACCENT)
        label_font = FONTS.get(15, False)
        _text(draw, (x0 + 32, _baseline_y(label_font, cy - 9)), label, 15, TEXT_DIM, anchor="ls")
        value_size = 20
        value_max = cell_w - 32 - 24 - _width(label, 15) - 24
        value_font = FONTS.get(value_size, True)
        _text(draw, (x1 - 24, _baseline_y(value_font, cy - 12)),
              _fit(value, value_size, value_max, True), value_size, color,
              bold=True, anchor="rs")

    _text(draw, (W - 32, H - 18), "Celestia userbot", 12, TEXT_FAINT, anchor="rs")
    return _png(img)


async def render_user_card(user_data: dict[str, Any], avatar_bytes: bytes | None = None) -> bytes:
    return await asyncio.to_thread(_render_user_sync, dict(user_data or {}), avatar_bytes)


# --------------------------------------------------------------------------
# Системная карточка
# --------------------------------------------------------------------------
def _render_system_sync(stats: dict[str, Any]) -> bytes:
    online = bool(stats.get("online", True))
    version = _dash(stats.get("version"))
    uptime = _dash(stats.get("uptime"))
    ping = stats.get("ping_ms")
    ping_text = "-" if ping is None else f"{int(ping)} ms"
    modules = _dash(stats.get("modules_active"))
    prefix = _dash(stats.get("prefix"))
    ram_percent = float(stats.get("ram_percent") or 0.0)
    ram_used_mb = float(stats.get("ram_used_mb") or 0.0)
    cpu_percent = float(stats.get("cpu_percent") or 0.0)

    img = _base("system", [(24, 24, 700, 190), (24, 200, 876, 400)])
    draw = ImageDraw.Draw(img)

    _star4(draw, 40, 46, 9, ACCENT)
    _text(draw, (58, 46), "CELESTIA", 15, TEXT_DIM, bold=True, anchor="lm")
    _text(draw, (58 + _width("CELESTIA", 15, True) + 12, 46), "/ SYSTEM",
          15, TEXT_FAINT, anchor="lm")

    right = W - 32
    state_bg, state_line, state_fg = (
        ((12, 38, 26), (34, 197, 94), (74, 222, 128)) if online
        else ((44, 20, 24), (239, 68, 68), (252, 165, 165))
    )
    right = _badge(draw, right, 46, "ONLINE" if online else "OFFLINE",
                   state_bg, state_line, state_fg) - 8
    _badge(draw, right, 46, f"v{version}", USER_BG, USER_LINE, USER_TEXT)

    # --- верхний ряд: Uptime / Ping / Modules ---
    top_cells = [("Uptime", uptime), ("Ping", ping_text), ("Modules", modules)]
    x0, y0 = 32, 78
    cell_w, cell_h, gap = 268, 92, 16
    for index, (label, value) in enumerate(top_cells):
        cx0 = x0 + index * (cell_w + gap)
        cx1, cy1 = cx0 + cell_w, y0 + cell_h
        _bento(draw, (cx0, y0, cx1, cy1))
        _marker(draw, cx0 + 18, y0 + 28, ACCENT)
        _text(draw, (cx0 + 32, y0 + 34), label, 14, TEXT_DIM, anchor="ls")
        _text(draw, (cx1 - 24, y0 + 70), _fit(value, 26, cell_w - 48, True),
              26, TEXT_MAIN, bold=True, anchor="rs")

    # --- префикс мини-бейдж ---
    px0, py0 = 32, 186
    prefix_label = f"[ {prefix} ]"
    pw = _width(prefix_label, 15, True) + 24
    draw.rounded_rectangle([px0, py0, px0 + pw, py0 + 30], radius=15,
                           fill=(10, 26, 38), outline=(14, 116, 144), width=1)
    _text(draw, (px0 + pw / 2, py0 + 15), prefix_label, 15, CYAN, bold=True, anchor="mm")
    _text(draw, (px0 + pw + 12, py0 + 15), "command prefix", 13, TEXT_FAINT, anchor="lm")

    # --- шкалы RAM / CPU ---
    bars = (("RAM", ram_percent, f"{ram_used_mb:.0f} MB"),
            ("CPU", cpu_percent, f"{cpu_percent:.0f}%"))
    by0 = 240
    for index, (label, percent, value) in enumerate(bars):
        y = by0 + index * 74
        _bento(draw, (32, y, W - 32, y + 62))
        _marker(draw, 50, y + 22, ACCENT)
        _text(draw, (64, y + 27), label, 15, TEXT_DIM, anchor="ls")
        _text(draw, (W - 56, y + 27), value, 16, TEXT_MAIN, bold=True, anchor="rs")
        _scale(draw, img, (64, y + 38, W - 56, y + 50), percent / 100.0)
        draw = ImageDraw.Draw(img)

    _text(draw, (W - 32, H - 18), "Celestia core", 12, TEXT_FAINT, anchor="rs")
    return _png(img)


async def render_system_card(stats: dict[str, Any]) -> bytes:
    return await asyncio.to_thread(_render_system_sync, dict(stats or {}))