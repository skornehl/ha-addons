"""Printable letters for requests that have to go by post.

The layout follows DIN 5008 form B, so a letter folded twice fits a DL window
envelope: return address and recipient sit in the address field (20 mm from
the left, 45 mm from the top, 85 x 45 mm), the information block with the
reference and the date on the right, the subject in bold below. The text uses
the bundled Liberation Sans (SIL OFL 1.1, see ``fonts/OFL.txt``) because the
PDF core fonts only know Latin-1 (no German quotes, en dash or euro sign).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from fpdf import FPDF
from fpdf.enums import Align, XPos, YPos

from . import letters
from .config import Identity
from .directory import Broker

_LOGGER = logging.getLogger(__name__)
# fontTools reports every font subset at INFO level, fpdf2 its output sizes at DEBUG
# level and missing glyphs (which can be letters of a name) at WARNING level. The
# letter replaces missing glyphs itself, and the rest is no news for the app log.
logging.getLogger("fontTools").setLevel(logging.WARNING)
logging.getLogger("fpdf").setLevel(logging.ERROR)

FONT_DIR = Path(__file__).with_name("fonts")
FONT_FAMILY = "LiberationSans"
FONT_FILES = {"": "LiberationSans-Regular.ttf", "B": "LiberationSans-Bold.ttf"}

CLOSING = "Mit freundlichen Grüßen"
REFERENCE_LABEL = "Mein Zeichen"
DOMESTIC_COUNTRIES = frozenset({"deutschland", "germany", "de", "bundesrepublik deutschland"})

# Geometry in mm, DIN 5008 form B on A4.
PAGE_WIDTH = 210.0
PAGE_HEIGHT = 297.0
LEFT = 25.0
RIGHT = 20.0
TEXT_WIDTH = PAGE_WIDTH - LEFT - RIGHT
TOP_NEXT_PAGES = 20.0
BOTTOM = 25.0
# The address field; text starts 5 mm inside it.
FIELD_X = 20.0
FIELD_Y = 45.0
FIELD_WIDTH = 85.0
FIELD_HEIGHT = 45.0
ADDRESS_WIDTH = FIELD_X + FIELD_WIDTH - LEFT
# Its top 17.7 mm are the zone for the return address and notes; the
# recipient goes into the 27.3 mm below.
RETURN_Y = FIELD_Y + 12.7
RETURN_HEIGHT = 5.0
RECIPIENT_Y = FIELD_Y + 17.7
RECIPIENT_HEIGHT = 27.3
INFO_X = 125.0
INFO_Y = 50.0
INFO_WIDTH = PAGE_WIDTH - RIGHT - INFO_X
SUBJECT_Y = 98.5
FOLD_MARKS = (105.0, 210.0)
HOLE_MARK = PAGE_HEIGHT / 2

FONT_SIZE = 11.0
LINE = 5.0
SMALL = 8.0
SIGNATURE_GAP = 3 * LINE
# Font size and line height for the recipient, from normal to the smallest
# that still fits a long address into the window.
RECIPIENT_STEPS = ((FONT_SIZE, 4.5), (10.0, 4.0), (9.0, 3.4))

_POSTCODE_RE = re.compile(r"^(?:[A-Z]{1,2}-)?\d{4,5}\s+")


class LetterLayoutError(ValueError):
    """The letter cannot be laid out, e.g. the address does not fit the window."""


@dataclass(frozen=True)
class PostalLetter:
    """What goes on the paper. All text is plain; lines are split on newlines.

    ``body`` runs from the salutation to the last paragraph; the closing and
    the signature lines (typed under the handwritten signature) come apart so
    they stay together on one page.
    """

    sender: tuple[str, ...]
    recipient: tuple[str, ...]
    day: date
    subject: str
    body: str
    signature: tuple[str, ...]
    closing: str = CLOSING
    place: str = ""
    info: tuple[tuple[str, str], ...] = ()
    # The line above the recipient; None: the sender lines without e-mail addresses.
    return_address: tuple[str, ...] | None = None


def address_lines(address: str) -> tuple[str, ...]:
    """Lines of a postal address given with newlines or on one line with commas."""
    parts = address.splitlines() if "\n" in address else address.split(",")
    return tuple(part.strip() for part in parts if part.strip())


def recipient_lines(name: str, address: str) -> tuple[str, ...]:
    """Name and address for the window, with the country line as DIN 5008 wants it.

    A German address gets no country line; another country is written in capitals.
    """
    lines = list(address_lines(address))
    if len(lines) >= 3 and not any(ch.isdigit() for ch in lines[-1]):
        if lines[-1].casefold() in DOMESTIC_COUNTRIES:
            lines.pop()
        else:
            lines[-1] = lines[-1].upper()
    return (name.strip(), *lines)


def place_of(lines: Sequence[str]) -> str:
    """The town of an address ("12345 Musterstadt" -> "Musterstadt") for the date line."""
    for line in reversed(lines):
        if _POSTCODE_RE.match(line):
            return _POSTCODE_RE.sub("", line).strip()
    return ""


def split_closing(text: str, closing: str = CLOSING) -> tuple[str, str]:
    """The text without a trailing closing line, and that line ('' if it has none)."""
    stripped = text.rstrip()
    if stripped.endswith(closing):
        return stripped[: -len(closing)].rstrip(), closing
    return stripped, ""


def from_letter(
    letter: letters.Letter, broker: Broker, identity: Identity, day: date
) -> PostalLetter:
    """The paper version of a request or admonition from ``letters``.

    The text is the same as in the e-mail, with the "im Namen von" paragraph and
    the signature of a represented person; the reference and the date move into
    the information block. The sender is whoever signs, at the person's address.
    """
    text = letter.body
    head = f"{REFERENCE_LABEL}: {letter.reference}\n"
    if text.startswith(head):
        text = text.partition("\n\n")[2]
    signature = letters.signature(identity)
    text = text.rstrip("\n")
    if text.endswith(signature):
        text = text[: -len(signature)]
    body, closing = split_closing(text)
    address = address_lines(identity.address)
    sender = (identity.sender, *address, identity.email)
    subject = letter.subject.replace(f" ({REFERENCE_LABEL}: {letter.reference})", "")
    return PostalLetter(
        sender=tuple(line for line in sender if line),
        recipient=recipient_lines(broker.name, broker.postal_address or ""),
        day=day,
        subject=subject,
        body=body,
        signature=tuple(signature.splitlines()),
        closing=closing,
        place=place_of(address),
        info=((REFERENCE_LABEL, letter.reference),),
        return_address=tuple(line for line in (identity.sender, *address) if line),
    )


def german_date(day: date) -> str:
    return day.strftime("%d.%m.%Y")


def _split(lines: Iterable[str]) -> list[str]:
    return [part for line in lines for part in str(line).splitlines()]


class _Document(FPDF):
    def __init__(self, pages: int = 0) -> None:
        super().__init__(orientation="portrait", unit="mm", format="A4")
        self.total_pages = pages  # with two or more, each page gets "Seite n von m"
        for style, filename in FONT_FILES.items():
            self.add_font(FONT_FAMILY, style, FONT_DIR / filename)
        self.set_margins(LEFT, TOP_NEXT_PAGES, RIGHT)
        self.c_margin = 0  # text starts exactly at the DIN 5008 positions
        self.set_auto_page_break(auto=True, margin=BOTTOM)
        self.set_lang("de")
        self.set_creator("GDPR Data Broker Requests")

    def glyphs(self) -> set[int]:
        """Characters every style of the font can show."""
        maps = [set(font.cmap) for font in self.fonts.values() if hasattr(font, "cmap")]
        return set.intersection(*maps) if maps else set()

    def footer(self) -> None:
        if self.total_pages < 2:
            return
        self.font(SMALL)
        self.set_xy(LEFT, PAGE_HEIGHT - 15)
        self.cell(TEXT_WIDTH, 4, f"Seite {self.page_no()} von {self.total_pages}", align=Align.R)

    def font(self, size: float = FONT_SIZE, *, bold: bool = False) -> None:
        self.set_font(FONT_FAMILY, "B" if bold else "", size)

    def lines(self, x: float, y: float, width: float, text: str, height: float) -> None:
        self.set_xy(x, y)
        self.multi_cell(width, height, text, align=Align.L, new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    def wrapped(self, width: float, text: str) -> list[str]:
        result = self.multi_cell(width, LINE, text, dry_run=True, output="LINES")
        return list(result)  # type: ignore[arg-type]

    def fits(self, width: float, text: str) -> bool:
        return self.get_string_width(text) <= width


def _marks(pdf: _Document) -> None:
    pdf.set_draw_color(150)
    pdf.set_line_width(0.2)
    for y in FOLD_MARKS:
        pdf.line(4, y, 9, y)
    pdf.line(4, HOLE_MARK, 12, HOLE_MARK)
    pdf.set_draw_color(0)


def _header(pdf: _Document, sender: list[str]) -> None:
    if not sender:
        return
    pdf.font(13, bold=True)
    pdf.set_xy(LEFT, 18)
    pdf.cell(TEXT_WIDTH, 6, sender[0], align=Align.R, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.font(9)
    for line in sender[1:]:
        pdf.cell(TEXT_WIDTH, 4, line, align=Align.R, new_x=XPos.LMARGIN, new_y=YPos.NEXT)


def _return_address(pdf: _Document, lines: list[str]) -> None:
    text = " · ".join(lines)
    if not text:
        return
    size = 7.0
    pdf.font(size)
    while size > 5 and not pdf.fits(ADDRESS_WIDTH, text):
        size -= 0.5
        pdf.font(size)
    while text and not pdf.fits(ADDRESS_WIDTH, text):
        text = text[:-2] + "…"
    pdf.set_xy(LEFT, RETURN_Y)
    pdf.cell(ADDRESS_WIDTH, RETURN_HEIGHT, text)
    pdf.set_line_width(0.1)
    width = pdf.get_string_width(text)
    pdf.line(LEFT, RETURN_Y + RETURN_HEIGHT - 0.6, LEFT + width, RETURN_Y + RETURN_HEIGHT - 0.6)


def _recipient(pdf: _Document, recipient: list[str]) -> None:
    text = "\n".join(recipient)
    for size, height in RECIPIENT_STEPS:
        pdf.font(size)
        if len(pdf.wrapped(ADDRESS_WIDTH, text)) * height <= RECIPIENT_HEIGHT:
            pdf.lines(LEFT, RECIPIENT_Y, ADDRESS_WIDTH, text, height)
            return
    raise LetterLayoutError("the recipient address does not fit the window of the envelope")


def _info(pdf: _Document, letter: PostalLetter) -> None:
    rows = [f"{label}: {value}" for label, value in letter.info]
    dated = german_date(letter.day)
    rows.append(f"{letter.place}, {dated}" if letter.place else f"Datum: {dated}")
    pdf.font(10)
    pdf.lines(INFO_X, INFO_Y, INFO_WIDTH, "\n".join(rows), 4.5)


def _closing(pdf: _Document, letter: PostalLetter) -> None:
    signature = _split(letter.signature)
    needed = LINE + (SIGNATURE_GAP + len(signature) * LINE if signature else 0)
    if pdf.get_y() + LINE + needed > pdf.page_break_trigger:
        pdf.add_page()
    else:
        pdf.ln(LINE)
    pdf.font()
    if letter.closing:
        pdf.multi_cell(0, LINE, letter.closing, align=Align.L, new_x=XPos.LMARGIN)
    if signature:
        pdf.ln(SIGNATURE_GAP)
        pdf.multi_cell(0, LINE, "\n".join(signature), align=Align.L, new_x=XPos.LMARGIN)


def _printable(letter: PostalLetter, glyphs: set[int]) -> PostalLetter:
    """The letter with characters the font cannot show as "?" (logged without them)."""
    missing = 0

    def clean(text: str) -> str:
        nonlocal missing
        out = []
        for char in text.replace("\t", " "):
            if char == "\n" or ord(char) in glyphs:
                out.append(char)
            else:
                missing += 1
                out.append("?")
        return "".join(out)

    def lines(values: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(clean(value) for value in values)

    printable = replace(
        letter,
        sender=lines(letter.sender),
        recipient=lines(letter.recipient),
        subject=clean(letter.subject),
        body=clean(letter.body),
        signature=lines(letter.signature),
        closing=clean(letter.closing),
        place=clean(letter.place),
        info=tuple((clean(label), clean(value)) for label, value in letter.info),
        return_address=None if letter.return_address is None else lines(letter.return_address),
    )
    if missing:
        _LOGGER.warning(
            "The letter font cannot show %d character(s); they are printed as '?'", missing
        )
    return printable


def render(letter: PostalLetter) -> bytes:
    """The letter as PDF bytes (A4, DIN 5008 form B)."""
    pdf = _Document()
    letter = _printable(letter, pdf.glyphs())
    _layout(pdf, letter)
    if pdf.pages_count > 1:  # once more, now that the number of pages is known
        pdf = _Document(pdf.pages_count)
        _layout(pdf, letter)
    return bytes(pdf.output())


def _layout(pdf: _Document, letter: PostalLetter) -> None:
    sender = _split(letter.sender)
    pdf.set_title(letter.subject)
    pdf.add_page()
    _marks(pdf)
    _header(pdf, sender)
    if letter.return_address is None:
        _return_address(pdf, [line for line in sender if "@" not in line])
    else:
        _return_address(pdf, _split(letter.return_address))
    _recipient(pdf, _split(letter.recipient))
    _info(pdf, letter)
    pdf.font(bold=True)
    pdf.lines(LEFT, SUBJECT_Y, TEXT_WIDTH, letter.subject, LINE)
    pdf.ln(LINE)
    pdf.font()
    pdf.multi_cell(0, LINE, letter.body.strip("\n"), align=Align.L, new_x=XPos.LMARGIN)
    _closing(pdf, letter)
