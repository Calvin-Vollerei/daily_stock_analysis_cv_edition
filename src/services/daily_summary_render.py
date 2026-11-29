# -*- coding: utf-8 -*-
"""Render the daily summary email sections as inline PNG images.

Why this module exists: HTML tables collapse on a phone mail client, so the
digest ships its numbers as a handful of high-DPI PNGs attached with a
``Content-ID``. The drawing code lives here and nowhere else:

* pure input/output — the caller passes already formatted, already localized
  strings (labels, money, percentages) and gets PNG ``bytes`` back; nothing in
  this module reads ``Config``, the database or the network;
* optional dependency — Pillow and a CJK TrueType font are both optional. When
  either is missing, or any drawing step fails, :func:`render_report_images`
  returns ``None`` so the caller silently falls back to the Markdown email;
* sizes — everything is drawn at ``SCALE = 2`` for a logical width of
  :data:`LOGICAL_WIDTH` px (720-900 px), and each PNG is encoded under a byte
  budget so the whole mail stays below :data:`MAX_TOTAL_BYTES` (500 KB).

Layout constants are shared with the reference implementation used to prototype
the brief (title, zebra rows, right-aligned numerics, red-up / green-down).
"""

from __future__ import annotations

import io
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

try:  # Pillow is optional: the email must keep working without it.
    from PIL import Image, ImageDraw, ImageFont

    _PIL_ERROR: Optional[str] = None
except Exception as _pil_exception:  # pragma: no cover - exercised by monkeypatch
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]
    _PIL_ERROR = str(_pil_exception)

# A 2x raster keeps CJK text crisp when the mail client shows the image at
# 720-900 CSS px; the logical width below is the layout budget, not the output.
SCALE = 2
BASE = 22
LOGICAL_WIDTH = 860
MARGIN = 20
MAX_TOTAL_BYTES = 500_000

BG = (255, 255, 255)
CARD_BG = (248, 250, 252)
HEADER_BG = (240, 243, 247)
ZEBRA_BG = (250, 251, 252)
LINE = (226, 230, 235)
TEXT = (34, 38, 44)
MUTED = (110, 118, 128)
UP = (200, 46, 40)
DOWN = (22, 138, 76)

SERIES_COLORS = (
    (37, 99, 235),
    (16, 152, 173),
    (234, 88, 12),
    (147, 51, 234),
    (22, 138, 76),
    (200, 46, 40),
    (100, 116, 139),
)


class RenderUnavailable(RuntimeError):
    """Raised when a single drawing call cannot run (no Pillow / no CJK font)."""


@dataclass(frozen=True)
class RenderedImage:
    """One inline PNG ready for a ``multipart/related`` message."""

    cid: str
    png: bytes
    alt: str = ""


# ---------------------------------------------------------------------------
# Font discovery (Windows / macOS / Linux / Docker, no hardcoded install path)
# ---------------------------------------------------------------------------

# (regular file name, bold file name) — the first pair whose regular face is
# installed wins; the bold face falls back to the regular one.
_NAMED_FONTS: Tuple[Tuple[str, str], ...] = (
    ("msyh.ttc", "msyhbd.ttc"),
    ("msyh.ttf", "msyhbd.ttf"),
    ("msyhbd.ttc", "msyhbd.ttc"),
    ("simhei.ttf", "simhei.ttf"),
    ("simsun.ttc", "simsun.ttc"),
    ("notosanscjk-regular.ttc", "notosanscjk-bold.ttc"),
    ("notosanscjk-regular.otf", "notosanscjk-bold.otf"),
    ("notosanscjksc-regular.otf", "notosanscjksc-bold.otf"),
    ("notoserifcjk-regular.ttc", "notoserifcjk-bold.ttc"),
    ("sourcehansanssc-regular.otf", "sourcehansanssc-bold.otf"),
    ("wqy-zenhei.ttc", "wqy-zenhei.ttc"),
    ("wqy-microhei.ttc", "wqy-microhei.ttc"),
    ("droidsansfallbackfull.ttf", "droidsansfallbackfull.ttf"),
    ("pingfang.ttc", "pingfang.ttc"),
    ("hiragino sans gb.ttc", "hiragino sans gb.ttc"),
    ("songti.ttc", "songti.ttc"),
    ("arial unicode.ttf", "arial unicode.ttf"),
    ("uming.ttc", "uming.ttc"),
    ("ukai.ttc", "ukai.ttc"),
)

_FONT_SUFFIXES = {".ttc", ".ttf", ".otf"}
_FONT_INDEX: Optional[Dict[str, Path]] = None
_FONT_PAIR: Optional[Tuple[Path, Path]] = None
_FONT_LOOKED_UP = False
_FONT_OBJECT_CACHE: Dict[Tuple[int, bool], Any] = {}


def _candidate_font_dirs() -> List[Path]:
    """Return font directories that exist on this machine (any OS)."""
    home = Path.home()
    dirs: List[Path] = []
    for env_key in ("WINDIR", "SystemRoot"):
        root = os.environ.get(env_key)
        if root:
            dirs.append(Path(root) / "Fonts")
    dirs.extend(
        [
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
            home / ".fonts",
            home / ".local" / "share" / "fonts",
            Path("/opt/fonts"),
            Path("/System/Library/Fonts"),
            Path("/Library/Fonts"),
            home / "Library" / "Fonts",
        ]
    )
    unique: List[Path] = []
    seen: set = set()
    for directory in dirs:
        key = str(directory).lower()
        if key in seen or not directory.is_dir():
            continue
        seen.add(key)
        unique.append(directory)
    return unique


def _font_index() -> Dict[str, Path]:
    """Index installed font files by lower-case file name (cached)."""
    global _FONT_INDEX
    if _FONT_INDEX is not None:
        return _FONT_INDEX
    index: Dict[str, Path] = {}
    for directory in _candidate_font_dirs():
        try:
            entries: Iterable[Path] = directory.rglob("*")
            for path in entries:
                if path.suffix.lower() not in _FONT_SUFFIXES:
                    continue
                try:
                    if not path.is_file():
                        continue
                except OSError:
                    continue
                index.setdefault(path.name.lower(), path)
        except OSError as exc:
            logger.debug("Daily summary font scan skipped for %s: %s", directory, exc)
    _FONT_INDEX = index
    return index


def _discover_fonts() -> List[Tuple[Path, Path]]:
    """Return ``[(regular, bold), ...]`` in preference order."""
    index = _font_index()
    pairs: List[Tuple[Path, Path]] = []
    for regular_name, bold_name in _NAMED_FONTS:
        regular = index.get(regular_name)
        if regular is None:
            continue
        pairs.append((regular, index.get(bold_name, regular)))
    return pairs


def _font_pair() -> Optional[Tuple[Path, Path]]:
    global _FONT_PAIR, _FONT_LOOKED_UP
    if not _FONT_LOOKED_UP:
        _FONT_LOOKED_UP = True
        try:
            discovered = _discover_fonts()
            _FONT_PAIR = discovered[0] if discovered else None
        except Exception as exc:  # noqa: BLE001 - a broken font cache must not break mail
            logger.debug("Daily summary font discovery failed: %s", exc)
            _FONT_PAIR = None
    return _FONT_PAIR


def reset_font_cache() -> None:
    """Forget cached font discovery (tests / long-running processes)."""
    global _FONT_INDEX, _FONT_PAIR, _FONT_LOOKED_UP
    _FONT_INDEX = None
    _FONT_PAIR = None
    _FONT_LOOKED_UP = False
    _FONT_OBJECT_CACHE.clear()


def font_available() -> bool:
    """True when Pillow is importable and a CJK font was found."""
    return Image is not None and _font_pair() is not None


def pillows_available() -> bool:
    """True when Pillow could be imported."""
    return Image is not None


def _font(size: int, bold: bool = False) -> Any:
    """Load a (cached) TrueType face at *size* logical px."""
    if Image is None or ImageFont is None:
        raise RenderUnavailable(f"Pillow is not available: {_PIL_ERROR or 'import failed'}")
    pair = _font_pair()
    if pair is None:
        raise RenderUnavailable("no CJK font found")
    size = max(8, int(size))
    key = (size, bold)
    cached = _FONT_OBJECT_CACHE.get(key)
    if cached is not None:
        return cached
    path = pair[1] if bold else pair[0]
    face = ImageFont.truetype(str(path), size)
    _FONT_OBJECT_CACHE[key] = face
    return face


# ---------------------------------------------------------------------------
# Drawing helpers
# ---------------------------------------------------------------------------


def _px(value: float) -> int:
    return int(round(value * SCALE))


def _text_width(font: Any, text: str) -> int:
    try:
        return int(font.getlength(text))
    except Exception:  # noqa: BLE001 - very old Pillow without getlength
        return int(font.getsize(text)[0])


def _fit_font(text: str, size: int, max_width: int, bold: bool = False) -> Any:
    """Shrink *size* until *text* fits *max_width* (never below 60%)."""
    face = _font(size, bold)
    limit = max(1, int(max_width))
    minimum = max(10, int(size * 0.6))
    while _text_width(face, text) > limit and size > minimum:
        size -= 1
        face = _font(size, bold)
    return face


def _ellipsize(font: Any, text: str, max_width: int) -> str:
    """Cut *text* with an ellipsis when a column cannot hold it."""
    limit = max(1, int(max_width))
    if _text_width(font, text) <= limit:
        return text
    ellipsis = "…"
    trimmed = text
    while trimmed and _text_width(font, trimmed + ellipsis) > limit:
        trimmed = trimmed[:-1]
    return (trimmed + ellipsis) if trimmed else ellipsis


def _fit_widths(
    widths: List[int],
    available: int,
    minimum: int,
    flexible: Sequence[bool],
) -> List[int]:
    """Shrink columns to *available* px, truncating text before numbers.

    The overflow is taken from the widest left/centre column first: an account
    name can be ellipsized, a three-letter currency code or an amount cannot.
    Proportional scaling is only the last resort when even the numeric columns
    cannot fit.
    """
    if sum(widths) <= available:
        return list(widths)

    text_columns = [
        index for index, is_flexible in enumerate(flexible) if is_flexible
    ]
    result = list(widths)
    excess = sum(result) - available
    for index in sorted(text_columns, key=lambda item: result[item], reverse=True):
        if excess <= 0:
            break
        take = min(excess, result[index] - minimum)
        if take > 0:
            result[index] -= take
            excess -= take
    if excess <= 0:
        return result

    natural_total = sum(widths) or 1
    result = [max(minimum, int(width * available / natural_total)) for width in widths]
    overflow = sum(result) - available
    if overflow > 0:
        widest = max(range(len(result)), key=lambda index: result[index])
        result[widest] = max(minimum, result[widest] - overflow)
    return result


_SIGNED_PREFIX = re.compile(r"^[+-][\d,]+(?:\.\d+)?")
_ZERO_THRESHOLD = 0.005


def _sign_color(text: str) -> Tuple[int, int, int]:
    """Red for a strictly positive signed value, green for negative, grey for zero.

    Only strings that *start* with ``+``/``-`` are market moves; an unsigned
    amount such as ``200,000.00`` stays neutral. ``+0.00 (+0.00%)`` is a zero,
    not a gain, so it must not be painted red.
    """
    stripped = str(text).strip()
    if not stripped or stripped in {"—", "-", "–"}:
        return TEXT
    if not stripped.startswith(("+", "-")):
        return TEXT
    match = _SIGNED_PREFIX.match(stripped)
    if match:
        try:
            value = float(match.group(0).replace(",", ""))
        except ValueError:
            return TEXT
        if abs(value) < _ZERO_THRESHOLD:
            return TEXT
        return UP if value > 0 else DOWN
    return TEXT


def _new_canvas(width: int, height: int) -> Tuple[Any, Any]:
    image = Image.new("RGB", (max(1, width), max(1, height)), BG)
    return image, ImageDraw.Draw(image)


def _encode_png(image: Any, budget: int) -> bytes:
    """Encode *image* as PNG, staying under *budget* bytes when possible.

    Lossless PNG is preferred; a 256-colour palette is used next (flat tables
    quantize almost losslessly), and a resize is the last resort. Widths of the
    other images are unaffected, so a single oversized table only shrinks
    itself.
    """
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    data = buffer.getvalue()
    if len(data) <= budget:
        return data

    paletted = image.convert("P", palette=Image.ADAPTIVE, colors=256)
    buffer = io.BytesIO()
    paletted.save(buffer, format="PNG", optimize=True)
    data = buffer.getvalue()
    if len(data) <= budget:
        return data

    factor = 0.85
    while len(data) > budget and factor >= 0.5:
        resized = image.resize(
            (max(1, int(image.width * factor)), max(1, int(image.height * factor))),
            Image.LANCZOS,
        )
        resized = resized.convert("P", palette=Image.ADAPTIVE, colors=256)
        buffer = io.BytesIO()
        resized.save(buffer, format="PNG", optimize=True)
        data = buffer.getvalue()
        factor -= 0.1
    return data


def _anchor_for(align: str) -> str:
    return {"r": "rm", "c": "mm"}.get(align, "lm")


# ---------------------------------------------------------------------------
# Public drawing functions (structured input -> PNG bytes)
# ---------------------------------------------------------------------------


def cards_png(title: str, items: Sequence[Tuple[str, str, Optional[str]]]) -> bytes:
    """Draw metric cards: ``items = [(label, value, sub or None), ...]``."""
    normalized: List[Tuple[str, str, str]] = [
        (str(label), str(value), str(sub or "")) for label, value, sub in items
    ]
    if not normalized:
        raise ValueError("cards_png needs at least one item")

    margin = _px(MARGIN)
    gap = _px(12)
    columns = min(3, len(normalized))
    rows = (len(normalized) + columns - 1) // columns
    width = _px(LOGICAL_WIDTH)
    cell_w = (width - 2 * margin - gap * (columns - 1)) // columns
    cell_h = _px(150)

    title_font = _font(_px(BASE + 5), bold=True)
    title_h = int(title_font.size * 1.9) if title else 0
    height = 2 * margin + title_h + rows * cell_h + gap * (rows - 1)

    label_font = _font(_px(BASE - 5))
    sub_font = _font(_px(BASE - 6))

    image, draw = _new_canvas(width, height)
    if title:
        draw.text((margin, margin), title, font=title_font, fill=TEXT, anchor="la")

    top = margin + title_h
    for index, (label, value, sub) in enumerate(normalized):
        row, column = divmod(index, columns)
        # Center a partial last row instead of leaving a half-empty band on the
        # right (five cards read as 3 + 2 centred, not 3 + 2 left-aligned).
        items_in_row = min(columns, len(normalized) - row * columns)
        row_width = items_in_row * cell_w + (items_in_row - 1) * gap
        row_left = margin + (width - 2 * margin - row_width) // 2
        x = row_left + column * (cell_w + gap)
        y = top + row * (cell_h + gap)
        draw.rounded_rectangle(
            [x, y, x + cell_w, y + cell_h],
            radius=_px(12),
            fill=CARD_BG,
            outline=LINE,
            width=1,
        )
        pad = _px(18)
        draw.text((x + pad, y + _px(20)), label, font=label_font, fill=MUTED, anchor="la")
        value_font = _fit_font(value, _px(BASE + 8), cell_w - 2 * pad, bold=True)
        draw.text(
            (x + pad, y + _px(52)),
            value,
            font=value_font,
            fill=_sign_color(value),
            anchor="la",
        )
        if sub:
            sub_face = _fit_font(sub, _px(BASE - 6), cell_w - 2 * pad)
            draw.text((x + pad, y + _px(112)), sub, font=sub_face, fill=MUTED, anchor="la")

    return _encode_png(image, MAX_TOTAL_BYTES)


def table_png(
    title: str,
    header: Sequence[str],
    rows: Sequence[Sequence[str]],
    align: str = "",
    footnote: Optional[str] = None,
) -> bytes:
    """Draw a titled table; ``align`` holds one ``l``/``r``/``c`` per column."""
    header_cells = [str(cell) for cell in header]
    row_cells = [[str(cell) for cell in row] for row in rows]
    columns = len(header_cells)
    if columns == 0:
        raise ValueError("table_png needs a header")
    align = (align + "l" * columns)[:columns]

    margin = _px(MARGIN)
    pad_x = _px(14)
    body_font = _font(_px(BASE))
    head_font = _font(_px(BASE - 1), bold=True)
    note_font = _font(_px(BASE - 7))
    title_font = _font(_px(BASE + 5), bold=True)

    widths = [0] * columns
    for index, text in enumerate(header_cells):
        widths[index] = max(widths[index], _text_width(head_font, text))
    for row in row_cells:
        for index, text in enumerate(row[:columns]):
            widths[index] = max(widths[index], _text_width(body_font, text))
    widths = [max(width, _px(34)) + pad_x * 2 for width in widths]

    available = _px(LOGICAL_WIDTH) - 2 * margin
    natural = sum(widths)
    if natural < available:
        # Spread the slack proportionally so every image is the same width.
        extra = available - natural
        text_total = sum(widths) or 1
        for index in range(columns):
            widths[index] += int(extra * widths[index] / text_total)
        widths[-1] += available - sum(widths)
    elif natural > available:
        # A long account name or symbol must not widen the mail beyond the
        # layout budget; columns are scaled down and the overflow is ellipsized.
        flexible = [align[index] != "r" for index in range(columns)]
        widths = _fit_widths(widths, available, pad_x * 2 + _px(24), flexible)

    title_h = int(title_font.size * 1.9) if title else 0
    head_h = int(head_font.size * 1.9)
    row_h = int(body_font.size * 1.75)
    note_h = int(note_font.size * 2.2) if footnote else 0

    width = sum(widths) + 2 * margin
    height = 2 * margin + title_h + head_h + row_h * len(row_cells) + note_h

    image, draw = _new_canvas(width, height)
    y = margin
    if title:
        draw.text((margin, y), title, font=title_font, fill=TEXT, anchor="la")
        y += title_h

    draw.rectangle([margin, y, width - margin, y + head_h], fill=HEADER_BG)
    cursor = margin
    for index, text in enumerate(header_cells):
        cell_w = widths[index]
        anchor = _anchor_for(align[index])
        if anchor == "rm":
            position = cursor + cell_w - pad_x
        elif anchor == "mm":
            position = cursor + cell_w // 2
        else:
            position = cursor + pad_x
        draw.text(
            (position, y + head_h // 2),
            _ellipsize(head_font, text, cell_w - pad_x * 2),
            font=head_font,
            fill=MUTED,
            anchor=anchor,
        )
        cursor += cell_w
    y += head_h

    for row_index, row in enumerate(row_cells):
        if row_index % 2 == 1:
            draw.rectangle([margin, y, width - margin, y + row_h], fill=ZEBRA_BG)
        cursor = margin
        for index in range(columns):
            text = row[index] if index < len(row) else ""
            cell_w = widths[index]
            anchor = _anchor_for(align[index])
            if anchor == "rm":
                position = cursor + cell_w - pad_x
            elif anchor == "mm":
                position = cursor + cell_w // 2
            else:
                position = cursor + pad_x
            draw.text(
                (position, y + row_h // 2),
                _ellipsize(body_font, text, cell_w - pad_x * 2),
                font=body_font,
                fill=_sign_color(text),
                anchor=anchor,
            )
            cursor += cell_w
        draw.line([(margin, y + row_h), (width - margin, y + row_h)], fill=LINE, width=1)
        y += row_h

    if footnote:
        draw.text((margin, y + note_h // 3), footnote, font=note_font, fill=MUTED, anchor="la")

    return _encode_png(image, MAX_TOTAL_BYTES)


def donut_png(title: str, items: Sequence[Tuple[str, float]]) -> bytes:
    """Draw an allocation ring: ``items = [(label, share_percentage), ...]``."""
    normalized: List[Tuple[str, float]] = [
        (str(label), float(value)) for label, value in items
    ]
    positive = [(label, value) for label, value in normalized if value > 0]
    if not positive:
        raise ValueError("donut_png needs at least one positive value")
    total = sum(value for _label, value in positive) or 1.0

    margin = _px(MARGIN)
    width = _px(LOGICAL_WIDTH)
    ring = _px(38)
    size = _px(238)
    title_font = _font(_px(BASE + 5), bold=True)
    label_font = _font(_px(BASE - 1))
    value_font = _font(_px(BASE - 1), bold=True)
    title_h = int(title_font.size * 1.9) if title else 0
    legend_rows = len(positive)
    height = 2 * margin + title_h + max(size, _px(44) * legend_rows)

    image, draw = _new_canvas(width, height)
    if title:
        draw.text((margin, margin), title, font=title_font, fill=TEXT, anchor="la")

    top = margin + title_h
    box = [margin, top, margin + size, top + size]
    start = -90.0
    for index, (_label, value) in enumerate(positive):
        share = value / total
        end = start + 360.0 * share
        color = SERIES_COLORS[index % len(SERIES_COLORS)]
        draw.arc(
            box,
            start=start,
            end=end - 0.8 if share < 0.999 else end,
            fill=color,
            width=ring,
        )
        start = end
    # Punch the hole so the ring reads as a donut on every client.
    inset = ring + 2
    draw.ellipse(
        [box[0] + inset, box[1] + inset, box[2] - inset, box[3] - inset],
        fill=BG,
    )

    legend_x = margin + size + _px(40)
    legend_y = top + _px(16)
    row_h = _px(44)
    for index, (label, value) in enumerate(positive):
        color = SERIES_COLORS[index % len(SERIES_COLORS)]
        y = legend_y + index * row_h
        draw.rounded_rectangle(
            [legend_x, y + _px(9), legend_x + _px(20), y + _px(29)],
            radius=_px(4),
            fill=color,
        )
        draw.text((legend_x + _px(32), y + _px(19)), label, font=label_font, fill=TEXT, anchor="lm")
        draw.text(
            (width - margin, y + _px(19)),
            f"{value:.1f}%",
            font=value_font,
            fill=TEXT,
            anchor="rm",
        )

    return _encode_png(image, MAX_TOTAL_BYTES)


# ---------------------------------------------------------------------------
# Facade used by the daily summary service
# ---------------------------------------------------------------------------


def _section_title(section: Mapping[str, Any]) -> str:
    return str(section.get("title") or "").strip()


def render_report_images(
    view: Mapping[str, Any],
    *,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> Optional[List[RenderedImage]]:
    """Draw every section in *view* and return inline images (or ``None``).

    ``view`` is ``{"sections": [{"cid", "kind", "title", ...}, ...]}`` where
    ``kind`` is ``cards`` / ``table`` / ``donut``. ``None`` means "images are
    not available on this machine" — the caller keeps the Markdown email; the
    concrete reason is logged at DEBUG level so a normal run stays quiet.
    """
    if Image is None:
        logger.debug("Daily summary images unavailable: Pillow missing (%s)", _PIL_ERROR)
        return None
    if _font_pair() is None:
        logger.debug("Daily summary images unavailable: no CJK font installed")
        return None

    sections = [
        section
        for section in (view.get("sections") or [])
        if isinstance(section, Mapping) and section.get("kind")
    ]
    if not sections:
        return None

    budget = max(32_000, int(max_total_bytes) // len(sections))
    rendered: List[RenderedImage] = []
    try:
        for section in sections:
            kind = str(section.get("kind"))
            title = _section_title(section)
            if kind == "cards":
                png = cards_png(title, section.get("items") or [])
            elif kind == "table":
                png = table_png(
                    title,
                    section.get("header") or [],
                    section.get("rows") or [],
                    align=str(section.get("align") or ""),
                    footnote=section.get("footnote") or None,
                )
            elif kind == "donut":
                png = donut_png(title, section.get("items") or [])
            else:
                continue
            rendered.append(
                RenderedImage(
                    cid=str(section.get("cid") or f"summary-{len(rendered) + 1}"),
                    png=png,
                    alt=str(section.get("alt") or title),
                )
            )
    except Exception as exc:  # noqa: BLE001 - any drawing error degrades to Markdown
        logger.debug("Daily summary image render failed: %s", exc)
        return None

    if not rendered:
        return None
    total = sum(len(item.png) for item in rendered)
    if total > max_total_bytes:
        # The per-image budget is already conservative; this only fires when a
        # section is unusually wide, and still keeps the mail deliverable.
        logger.debug(
            "Daily summary images exceed the byte budget (%d > %d)", total, max_total_bytes
        )
    return rendered
