from __future__ import annotations

from broker_requests import template


def test_flags_and_variables() -> None:
    text = "A[on>B {x}][off>C]D[unknown>E]"
    assert template.render(text, {"on": True, "off": False}, {"x": "1"}) == "AB 1D\n"


def test_negated_and_has_flags() -> None:
    text = "[!on>not][has:x>has x][has:y>has y]"
    assert template.render(text, {"on": False}, {"x": "1", "y": ""}) == "nothas x\n"


def test_unknown_variable_stays_visible() -> None:
    assert template.render("Hi {name}") == "Hi {name}\n"


def test_free_text_hint_replaced_by_prefix() -> None:
    text = "x\n{Beschreibung des Problems, z. B.: Leider ...}\ny"
    out = template.render(text, free_text={"Beschreibung des Problems": "Keine Antwort."})
    assert out == "x\nKeine Antwort.\ny\n"


def test_unfilled_hint_is_kept() -> None:
    assert "{Angabe von Kontakt}" in template.render("{Angabe von Kontakt}")


def test_markup_optional_and_blank_lines() -> None:
    text = "eine <italic>Kopie</italic>.  \n\n\n\nmich. [optional: Bitte anonym.]\nEnde"
    assert template.render(text) == "eine Kopie.\n\nmich.\nEnde\n"


def test_flag_text_spans_lines() -> None:
    text = "a[has_fields>\nDaten:\n{id_data}]b"
    out = template.render(text, {"has_fields": True}, {"id_data": "Name: X\n"})
    assert out == "a\nDaten:\nName: X\nb\n"


def test_upstream_templates_render_without_leftovers(snapshot) -> None:  # type: ignore[no-untyped-def]
    for name in ("erasure-default", "objection-default", "access-default"):
        out = template.render(
            snapshot.templates[name],
            {"erase_all": True, "runs": False, "has_fields": True},
            {"id_data": "Name: Max Mustermann\n", "runs_list": ""},
        )
        assert "{" not in out
        assert "[" not in out
        assert "<" not in out
        assert out.startswith("Guten Tag,")
        assert out.rstrip().endswith("Mit freundlichen Grüßen")
