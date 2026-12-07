"""The LLM's answer → Command (app/leadgen/understand.py): pages and the report period."""

from app.leadgen.understand import SCHEMA, Catalog, Command, Report


def test_pages_keep_only_numbers():
    command = Command.of({"kind": "where", "pages": [2, "3", True, None, 1.5, 4]})
    assert command.pages == [2, 4]


def test_report_is_read_and_missing_parts_are_empty():
    command = Command.of({"kind": "report", "report": {"from": " 2026-12-01 ", "who": 5}})
    assert command.report == Report("2026-12-01", "", "")
    assert Command.of({"kind": "report"}).report == Report()


def test_schema_asks_for_pages_and_report():
    assert {"pages", "report"} <= set(SCHEMA["required"])
    assert SCHEMA["properties"]["report"]["required"] == ["from", "until", "who"]


def test_catalog_pages_without_url_are_dropped():
    catalog = Catalog(
        {"pages": [{"section": "А", "title": "Б", "url": ""}, {"title": "В", "url": "https://x/"}]}
    )
    assert catalog.pages_view() == [{"n": 1, "section": "", "title": "В"}]
    assert catalog.page_links([1, 2]) == [{"label": "В", "url": "https://x/"}]
