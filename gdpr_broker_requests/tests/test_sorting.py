"""Companies are listed in alphabetical order everywhere.

Case does not matter, umlauts sort like their base letter and ß as ss. Only
invented company names.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from broker_requests import config, directory, ha, web
from broker_requests.directory import PACK_ADDRESS_BROKERS, PACKS, Snapshot, name_key
from broker_requests.web import App
from conftest import CHILD, ME, Clock, Rig, broker, options

# The order the tracker gets them in, and the alphabetical one.
NAMES = ["Zeta Daten GmbH", "Ärzteservice GmbH", "eGENTIC GmbH", "Acxiom GmbH", "Ölmühle Adressen"]
EXPECTED = [
    "Acxiom GmbH",
    "Ärzteservice GmbH",
    "eGENTIC GmbH",
    "Ölmühle Adressen",
    "Zeta Daten GmbH",
]
DOCS = Path(__file__).resolve().parents[1] / "DOCS.md"


def traders() -> list[directory.Broker]:
    return [
        broker(f"co{i}", f"datenschutz@co{i}.example", name=name, packs=(PACK_ADDRESS_BROKERS,))
        for i, name in enumerate(NAMES)
    ]


def sent_rig(snapshot: Snapshot, cfg, clock: Clock) -> Rig:  # type: ignore[no-untyped-def]
    rig = Rig(snapshot, cfg, clock, brokers=traders())
    rig.tracker.send_due()
    return rig


def in_order(text: str, names: list[str]) -> bool:
    positions = [text.find(name) for name in names]
    return -1 not in positions and positions == sorted(positions)


def first_seen(names: list[str]) -> list[str]:
    return list(dict.fromkeys(names))


def test_name_key() -> None:
    names = ["Zeta", "straße", "Strasse B", "Ärzte", "ABIS", "abis", "Acxiom", "Öko", "obi"]
    assert sorted(names, key=name_key) == [
        "ABIS",
        "abis",
        "Acxiom",
        "Ärzte",
        "obi",
        "Öko",
        "straße",  # strasse
        "Strasse B",
        "Zeta",
    ]
    assert sorted(NAMES, key=name_key) == EXPECTED


def test_brokers_are_in_name_order(snapshot: Snapshot) -> None:
    own = [broker("aerzte", name="Ärzte Adressen GmbH"), broker("zz", name="zz Daten")]
    out = [b.name for b in directory.brokers(snapshot, packs=PACKS, custom=own)]
    assert out == sorted(out, key=name_key)
    assert out.index("Ärzte Adressen GmbH") < out.index("zz Daten")


def test_requests_are_in_name_order(snapshot: Snapshot, cfg, clock: Clock) -> None:  # type: ignore[no-untyped-def]
    rig = sent_rig(snapshot, cfg, clock)
    requests = rig.store.all()
    assert first_seen([r.broker_name for r in requests]) == EXPECTED
    acxiom = [r.kind for r in requests if r.broker_name == "Acxiom GmbH"]
    assert acxiom == ["erasure", "objection"]


def test_the_page_lists_companies_in_name_order(snapshot: Snapshot, cfg, clock: Clock) -> None:  # type: ignore[no-untyped-def]
    rig = sent_rig(snapshot, cfg, clock)
    app = App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)
    page = web.render_index(app, "")
    requests = page[page.index("<h2>Requests") : page.index("<h2>Companies")]
    assert in_order(requests, EXPECTED)
    companies = page[page.index("<h2>Companies") :]
    assert in_order(companies, EXPECTED)


def test_due_mails_on_the_page_are_in_name_order(snapshot: Snapshot, cfg, clock: Clock) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(snapshot, cfg, clock, brokers=traders())
    app = App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)
    page = web.render_index(app, "")
    due = page[page.index("<h2>Due") : page.index("<h2>Requests")]
    assert in_order(due, EXPECTED)


def test_due_mails_of_several_persons_by_company_then_person(
    snapshot: Snapshot, clock: Clock
) -> None:
    cfg = config.from_mapping(options(persons=[ME, CHILD]))
    rig = Rig(snapshot, cfg, clock, brokers=traders())
    app = App(tracker=rig.tracker, snapshot=lambda: snapshot, update_directory=list)
    page = web.render_index(app, "")
    due = page[page.index("<h2>Due") : page.index("<h2>Requests")]
    cards = re.findall(r"<div class=card><b>([^<]+)</b> · [^<]*? · ([a-z0-9_]+)<", due)
    assert first_seen([name for name, _ in cards]) == EXPECTED
    persons = [person for name, person in cards if name == "Acxiom GmbH"]
    assert persons == ["kind1", "kind1", "max", "max"]  # by id, like the requests table


def test_counts_and_sensor_attributes_are_in_name_order(
    snapshot: Snapshot,
    cfg,  # type: ignore[no-untyped-def]
    clock: Clock,
) -> None:
    rig = sent_rig(snapshot, cfg, clock)
    summary = rig.tracker.summary()
    sent = summary.by_status["sent"]
    assert first_seen([label.split(" (")[0] for label in sent]) == EXPECTED
    messages = dict(ha._counter_messages("base", summary))
    names = json.loads(messages["base/open/attributes"])["requests"]
    assert first_seen([label.split(" (")[0] for label in names]) == EXPECTED


def _table(section: str) -> list[str]:
    """First cells of the Markdown table under a DOCS heading."""
    text = DOCS.read_text("utf-8")
    start = text.index(f"\n{section}\n")
    end = text.find("\n#", start + 1)
    rows = re.findall(r"^\| ([^|]+?) \|", text[start:end], flags=re.MULTILINE)
    return [row for row in rows if row not in {"Company", "---"}]


def test_docs_tables_list_companies_in_name_order() -> None:
    for section in ("### More credit agencies", "### Marketing traders"):
        names = _table(section)
        assert len(names) >= 4, section
        assert names == sorted(names, key=name_key), section
    text = DOCS.read_text("utf-8")
    for pack in ("address-brokers", "credit-agencies"):
        row = re.search(rf"^\| [^|]+\(`{pack}`\) \| ([^|]+) \|", text, flags=re.MULTILINE)
        assert row is not None, pack
        names = [n.strip() for n in row.group(1).split(",")]
        assert names == sorted(names, key=name_key), pack
