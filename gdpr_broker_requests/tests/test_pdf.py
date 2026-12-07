"""Printable letters. Placeholder data only (Max Mustermann, example.org)."""

from __future__ import annotations

import io
from dataclasses import replace
from datetime import date

import pytest
from pypdf import PdfReader

from broker_requests import directory, pdf
from broker_requests.pdf import PostalLetter

PT = 25.4 / 72  # mm per point
# DL envelope (110 x 220 mm) with its window 20 mm from the left and 15 mm
# from the bottom, 90 x 45 mm. The top panel of the letter (105 mm, folded
# at the DIN 5008 form B mark) can slide 5 mm up and down in it, so text in
# the window has to stay between 50 and 90 mm from the top of the sheet.
WINDOW_LEFT, WINDOW_RIGHT = 20.0, 110.0
WINDOW_TOP, WINDOW_BOTTOM = 50.0, 90.0

SENDER = ("Max Mustermann", "Musterstraße 1", "12345 Musterstadt", "max.mustermann@example.org")
RECIPIENT = ("Muster Adress GmbH", "Hauptstraße 5", "10115 Berlin")
# German quotes, apostrophe, en dash, euro sign: outside Latin-1
TYPOGRAPHY = (
    "\u201eAnf\u00fchrungszeichen\u201c, Apostroph \u2019, Gedankenstrich \u2013 "
    "100 \u20ac Stra\u00dfe \u00c4\u00d6\u00dc\u00e4\u00f6\u00fc"
)


def letter(**overrides: object) -> PostalLetter:
    base = PostalLetter(
        sender=SENDER,
        recipient=RECIPIENT,
        day=date(2026, 12, 7),
        subject="Antrag auf Löschung personenbezogener Daten gemäß Art. 17 DSGVO",
        body=f"Guten Tag,\n\nich stelle hiermit Antrag auf Löschung.\n\n{TYPOGRAPHY}",
        signature=("Max Mustermann", "(gesetzlicher Vertreter von Erika Mustermann)"),
        place="Musterstadt",
        info=(("Mein Zeichen", "2026-ABCDEFGH"),),
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def read(data: bytes) -> PdfReader:
    assert data.startswith(b"%PDF-")
    return PdfReader(io.BytesIO(data))


def placed(reader: PdfReader, page: int = 0) -> list[tuple[str, float, float, float]]:
    """(text, x mm from the left, baseline mm from the top, font size) per text run."""
    out: list[tuple[str, float, float, float]] = []
    height = float(reader.pages[page].mediabox.height)

    def visit(text: str, cm: list[float], tm: list[float], _font: object, size: float) -> None:
        if text.strip():
            x = tm[4] * cm[0] + cm[4]
            y = tm[5] * cm[3] + cm[5]
            out.append((text.strip(), x * PT, (height - y) * PT, size))

    reader.pages[page].extract_text(visitor_text=visit)
    return out


def at(runs: list[tuple[str, float, float, float]], text: str) -> tuple[float, float, float]:
    for found, x, y, size in runs:
        if found == text:
            return x, y, size
    raise AssertionError(f"{text!r} not on the page: {[r[0] for r in runs]}")


def page_texts(data: bytes) -> list[str]:
    return [page.extract_text() for page in read(data).pages]


def test_letter_opens_and_contains_the_texts() -> None:
    data = pdf.render(letter())
    reader = read(data)
    assert len(reader.pages) == 1
    assert reader.pages[0].mediabox.width == pytest.approx(595.28, abs=0.1)  # A4
    text = page_texts(data)[0]
    for expected in (
        *SENDER,
        *RECIPIENT,
        "Mein Zeichen: 2026-ABCDEFGH",
        "Musterstadt, 07.12.2026",
        "Antrag auf Löschung personenbezogener Daten gemäß Art. 17 DSGVO",
        "ich stelle hiermit Antrag auf Löschung.",
        "Mit freundlichen Grüßen",
        "Max Mustermann",
        "(gesetzlicher Vertreter von Erika Mustermann)",
    ):
        assert expected in text
    assert "Seite" not in text  # one page needs no page numbers


def test_german_typography_renders() -> None:
    text = page_texts(pdf.render(letter()))[0]
    assert TYPOGRAPHY in text


def test_fonts_and_their_license_ship_with_the_package() -> None:
    for name in pdf.FONT_FILES.values():
        assert (pdf.FONT_DIR / name).stat().st_size > 100_000
    assert "SIL OPEN FONT LICENSE Version 1.1" in (pdf.FONT_DIR / "OFL.txt").read_text("utf-8")


def test_recipient_sits_in_the_window_of_a_dl_envelope() -> None:
    runs = placed(read(pdf.render(letter())))
    for line in RECIPIENT:
        x, baseline, size = at(runs, line)
        assert x == pytest.approx(pdf.LEFT, abs=0.1)
        top = baseline - size * PT * 0.75  # cap height of Liberation Sans is about 0.73 em
        assert top >= pdf.RECIPIENT_Y
        assert baseline <= pdf.FIELD_Y + pdf.FIELD_HEIGHT
        assert top >= WINDOW_TOP and baseline <= WINDOW_BOTTOM
        assert x >= WINDOW_LEFT
    # the lines run in order, top to bottom
    baselines = [at(runs, line)[1] for line in RECIPIENT]
    assert baselines == sorted(baselines)


def test_return_address_sits_above_the_recipient_in_the_window() -> None:
    runs = placed(read(pdf.render(letter())))
    x, baseline, size = at(runs, "Max Mustermann · Musterstraße 1 · 12345 Musterstadt")
    assert size <= 8
    assert x == pytest.approx(pdf.LEFT, abs=0.1)
    assert WINDOW_TOP <= baseline - size * PT <= baseline <= pdf.RECIPIENT_Y
    # no e-mail address on the envelope
    assert not [run for run in runs if "@" in run[0] and run[2] > pdf.FIELD_Y]


def test_info_block_and_subject_positions() -> None:
    runs = placed(read(pdf.render(letter())))
    x, baseline, _size = at(runs, "Musterstadt, 07.12.2026")
    assert x == pytest.approx(pdf.INFO_X, abs=0.1)
    assert pdf.INFO_Y < baseline < pdf.SUBJECT_Y
    x, baseline, _size = at(runs, "Antrag auf Löschung personenbezogener Daten gemäß Art. 17 DSGVO")
    assert x == pytest.approx(pdf.LEFT, abs=0.1)
    assert pdf.SUBJECT_Y < baseline < pdf.SUBJECT_Y + pdf.LINE
    # the subject is below the address field and above the first fold
    assert pdf.FIELD_Y + pdf.FIELD_HEIGHT < baseline < pdf.FOLD_MARKS[0]


def test_long_recipient_lines_wrap_inside_the_field() -> None:
    long_name = "Datenschutzbeauftragter der Muster Adresshandel Gesellschaft mbH & Co. KG"
    data = pdf.render(letter(recipient=(long_name, "Postfach 12 34", "10115 Berlin")))
    runs = placed(read(data))
    in_field = [r for r in runs if pdf.RECIPIENT_Y <= r[2] <= pdf.FIELD_Y + pdf.FIELD_HEIGHT]
    assert len(in_field) == 4  # the name took two lines
    assert " ".join(r[0] for r in in_field[:2]) == long_name
    measure = pdf._Document()
    measure.font(in_field[0][3])
    for text, x, _baseline, _size in in_field:
        assert x + measure.get_string_width(text) <= pdf.FIELD_X + pdf.FIELD_WIDTH
        assert x + measure.get_string_width(text) <= WINDOW_RIGHT


def test_many_recipient_lines_shrink_to_fit_or_fail() -> None:
    seven = ("Muster GmbH", "z. Hd. Datenschutz", "Abteilung 7", "Haus B", "Postfach 1", "Hof 2")
    data = pdf.render(letter(recipient=(*seven, "10115 Berlin")))
    runs = placed(read(data))
    baseline = at(runs, "10115 Berlin")[1]
    assert baseline <= pdf.FIELD_Y + pdf.FIELD_HEIGHT
    assert at(runs, "Muster GmbH")[2] < pdf.FONT_SIZE
    with pytest.raises(pdf.LetterLayoutError):
        pdf.render(letter(recipient=tuple(f"Zeile {n}" for n in range(12))))


def test_long_body_spans_pages_with_numbers() -> None:
    paragraph = "Dies ist ein langer Absatz mit Umlauten (ä, ö, ü) und Text. " * 6
    body = "Guten Tag,\n\n" + "\n\n".join(f"{n}. {paragraph}" for n in range(1, 31))
    data = pdf.render(letter(body=body))
    texts = page_texts(data)
    total = len(texts)
    assert total >= 3
    for number, text in enumerate(texts, start=1):
        assert f"Seite {number} von {total}" in text
    joined = "\n".join(texts)
    for n in range(1, 31):
        assert f"{n}. Dies ist ein langer Absatz" in joined
    assert "(gesetzlicher Vertreter von Erika Mustermann)" in texts[-1]
    # later pages start at the top margin, not below an address field
    runs = placed(read(data), 1)
    assert min(r[2] for r in runs) < pdf.TOP_NEXT_PAGES + pdf.LINE
    # the page number is small on every page, the last one included
    reader = read(data)
    for number in range(total):
        _x, y, size = at(placed(reader, number), f"Seite {number + 1} von {total}")
        assert size == 8
        assert y > 297 - 25  # in the bottom margin


@pytest.mark.parametrize("lines", range(20, 46))
def test_closing_and_signature_stay_together(lines: int) -> None:
    body = "Guten Tag,\n\n" + "\n".join(f"Zeile {n}" for n in range(lines))
    texts = page_texts(pdf.render(letter(body=body)))
    closing = [i for i, t in enumerate(texts) if "Mit freundlichen Grüßen" in t]
    signature = [i for i, t in enumerate(texts) if "(gesetzlicher Vertreter von" in t]
    assert closing == signature
    assert len(closing) == 1


def test_letter_without_info_place_or_signature() -> None:
    data = pdf.render(letter(info=(), place="", signature=(), closing=""))
    text = page_texts(data)[0]
    assert "Datum: 07.12.2026" in text
    assert "Mein Zeichen" not in text
    assert "Mit freundlichen Grüßen" not in text


def test_very_long_return_address_is_shortened_to_the_field() -> None:
    street = "Sehr lange Musterstraße mit noch mehr Namen 123 a"
    for sender, shortened in (
        (("Max Mustermann", street, "12345 Musterstadt"), False),
        (("Max Mustermann", street, street, street, "12345 Musterstadt"), True),
    ):
        runs = placed(read(pdf.render(letter(sender=sender))))
        small = [
            r
            for r in runs
            if pdf.FIELD_Y < r[2] < pdf.RECIPIENT_Y and r[1] < pdf.FIELD_X + pdf.FIELD_WIDTH
        ]
        assert len(small) == 1
        text, x, _baseline, size = small[0]
        assert 5 <= size < 7
        assert text.endswith("…") is shortened
        measure = pdf._Document()
        measure.font(size)
        assert x + measure.get_string_width(text) <= pdf.FIELD_X + pdf.FIELD_WIDTH


def test_address_helpers() -> None:
    assert pdf.address_lines("Musterstraße 1, 12345 Musterstadt") == (
        "Musterstraße 1",
        "12345 Musterstadt",
    )
    assert pdf.address_lines("Weg 1\n\n10115 Berlin\n") == ("Weg 1", "10115 Berlin")
    assert pdf.recipient_lines("A GmbH", "Weg 1\n10115 Berlin\nDeutschland") == (
        "A GmbH",
        "Weg 1",
        "10115 Berlin",
    )
    assert pdf.recipient_lines("B AG", "Industriering 3\n9491 Ruggell\nLiechtenstein") == (
        "B AG",
        "Industriering 3",
        "9491 Ruggell",
        "LIECHTENSTEIN",
    )
    assert pdf.recipient_lines("C", "Weg 1, 10115 Berlin") == ("C", "Weg 1", "10115 Berlin")
    assert pdf.place_of(("Max Mustermann", "Musterstraße 1", "12345 Musterstadt")) == "Musterstadt"
    assert pdf.place_of(("Max Mustermann", "max@example.org")) == ""
    assert pdf.split_closing("Danke.\n\nMit freundlichen Grüßen\n") == (
        "Danke.",
        "Mit freundlichen Grüßen",
    )
    assert pdf.split_closing("Danke.\n") == ("Danke.", "")


def test_letter_only_broker_has_a_postal_address() -> None:
    snapshot = directory.load_bundled()
    by_post = [b for b in directory.brokers(snapshot) if not b.by_email]
    assert by_post
    for broker in by_post:
        assert broker.postal_address
        lines = pdf.recipient_lines(broker.name, broker.postal_address)
        assert lines[0] == broker.name
        assert "Deutschland" not in lines
        assert pdf.render(letter(recipient=lines)).startswith(b"%PDF-")


def test_characters_the_font_lacks_print_as_question_marks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")
    odd = "\u4e2d\u6587"  # two CJK characters, not in Liberation Sans
    body = "Guten Tag,\n\n" + "\n".join(f"Zeile {n} {odd}" for n in range(70))
    data = pdf.render(letter(body=body, recipient=("Muster " + odd + " GmbH", *RECIPIENT[1:])))
    texts = page_texts(data)
    assert len(texts) >= 2  # laid out twice, warned once
    assert "Muster ?? GmbH" in texts[0]
    assert odd not in "".join(texts)
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert [r.getMessage() for r in warnings] == [
        "The letter font cannot show 142 character(s); they are printed as '?'"
    ]
    assert all(odd[0] not in r.getMessage() for r in caplog.records)
    assert not [r for r in caplog.records if r.name.startswith(("fontTools", "fpdf"))]
