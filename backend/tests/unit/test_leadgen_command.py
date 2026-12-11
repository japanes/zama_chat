"""The LLM's answer → Command (app/leadgen/understand.py): pages and the report period."""

from app.db.models import DecisionProvider, DecisionType
from app.decisions.engine import Answer, DecisionSet
from app.leadgen.flow import _changes_of, _chosen_answer, _head
from app.leadgen.understand import (
    ALL,
    SCHEMA,
    Catalog,
    Command,
    Item,
    Plan,
    Report,
    _account_said,
    _fitting,
    _part_said,
    _record_question,
    _resolve_record,
    answer,
    names_other,
)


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


def test_an_empty_window_is_no_value():
    """«постав вікно роботи для Ані»: the LLM writes {} — nothing said, the bot asks."""
    assert Item.of({"setting": "schedule.window", "value": "{ }"}).value == ""
    assert Item.of({"setting": "schedule.window", "value": {}}).value == ""
    assert Item.of({"value": '{"from": "10:00"}'}).value == '{"from": "10:00"}'
    assert Item.of({"value": "[]"}).value == "[]"  # an empty list clears it


# --- an account named for a setting of its schedule -------------------------------------

SCHEDULES = Catalog(
    {
        "fields": [
            {
                "key": "schedule.window",
                "label": "вікно роботи",
                "kind": "window",
                "target": "schedule",
            }
        ],
        "targets": [
            {
                "code": "schedule",
                "label": "розклад",
                "used_by_label": "акаунт",
                "objects": [
                    {
                        "id": 1,
                        "name": "Стандартний",
                        "kind": "розклад",
                        "used_by": ["Аня", "Петро"],
                    },
                    {"id": 2, "name": "Нічний", "kind": "розклад", "used_by": ["Олег"]},
                ],
                "default": 1,
            }
        ],
    }
)


def _record(who: str, kind: str = "change", decided: DecisionSet | None = None):
    p = Plan(SCHEDULES.fields["schedule.window"], [], None, None)
    ask = _resolve_record(0, Item(who=who), p, SCHEDULES, kind, decided or DecisionSet())
    return p, ask


def test_shared_schedule_of_the_account_is_changed_for_it_alone():
    """«14.12 вихідний для Ані»: no «for all of them?» — lead_gen gives Аня her own copy."""
    p, ask = _record("Аня")
    assert ask is None and p.objects == [1] and p.own == "Аня"
    assert p.note == "Акаунт «Аня»: свій розклад (копія «Стандартний»), в інших без змін."


def test_default_schedule_is_copied_even_when_one_account_has_it():
    data = {
        **SCHEDULES.targets["schedule"],
        "objects": [{"id": 1, "name": "Стандартний", "kind": "розклад", "used_by": ["Аня"]}],
    }
    catalog = Catalog({"fields": [SCHEDULES.fields["schedule.window"]], "targets": [data]})
    p = Plan(catalog.fields["schedule.window"], [], None, None)
    assert _resolve_record(0, Item(who="Аня"), p, catalog, "change", DecisionSet()) is None
    assert p.own == "Аня" and p.note.startswith("Акаунт «Аня»: свій розклад")


def test_own_schedule_of_the_account_is_changed_and_named():
    p, ask = _record("олег")
    assert ask is None and p.objects == [2] and p.own == "Олег"
    assert p.note == "Акаунт «Олег» — розклад «Нічний»."


def test_shared_schedule_is_returned_for_all_only_when_said():
    _, ask = _record("Аня", kind="undo")
    assert ask is not None and ask.text.endswith("Змінити розклад «Стандартний» для всіх?")


def test_record_named_is_changed_for_everyone_on_it():
    p, ask = _record("розклад «Стандартний»")
    assert ask is None and p.objects == [1] and p.own == ""


async def test_change_for_the_account_goes_to_its_own_record():
    p, _ = _record("Аня")
    p.value = '{"from": "10:00"}'
    [change] = await _changes_of(None, p)  # one record, one part: no read
    assert change["object"] == {"own": "Аня"}
    assert _head(SCHEDULES, p, change) == "вікно роботи · акаунт «Аня»"


def test_shared_schedule_is_shown_without_asking():
    p, ask = _record("Петро", kind="read")
    assert ask is None and p.objects == [1] and p.own == ""
    assert p.note == "Акаунт «Петро» — розклад «Стандартний»."


def test_button_with_the_kind_names_the_record():
    p, ask = _record("розклад «Стандартний»")
    assert ask is None and p.objects == [1] and p.note == ""


def test_russian_spelling_names_the_record_and_the_account():
    """«Сделать выходными 14 и 15 декабря»: the LLM writes «Стандартный» for «Стандартний»."""
    p, ask = _record("Стандартный")
    assert ask is None and p.objects == [1]
    p, ask = _record("розклад «Стандартный»")  # the button's form
    assert ask is None and p.objects == [1]
    p, ask = _record("Олєг")
    assert ask is None and p.objects == [2] and p.note == "Акаунт «Олег» — розклад «Нічний»."
    assert _said("Стандартный", "14.12 выходной у стандартного") == "Стандартный"
    assert _said("Стандартний", "окно работы для Олега") == "Олег"


def test_account_in_another_case_comes_from_the_decision():
    item = Item(who="Ані")
    plan_ = Plan(SCHEDULES.fields["schedule.window"], [], None, None)
    [question] = _record_question(0, item, plan_, SCHEDULES)
    assert question.criteria["1"] == "Стандартний (акаунт: Аня, Петро)"
    assert question.criteria["1@0"] == "акаунт Аня"
    answer = Answer("leadgen:object:0", DecisionType.CHOICE, "1@0", 0.9, DecisionProvider.FAKE, "")
    p, ask = _record("Ані", decided=DecisionSet({"leadgen:object:0": answer}))
    assert ask is None and p.own == "Аня"


def test_unsure_record_is_asked_with_its_kind_and_setting():
    answer = Answer(
        "leadgen:object:0", DecisionType.CHOICE, "1", 0.4, DecisionProvider.FAKE, "", unsure=True
    )
    answer.probabilities = {"1": 0.4, "2": 0.0, "none": 0.6}
    _, ask = _record("стандарт", decided=DecisionSet({"leadgen:object:0": answer}))
    assert ask is not None
    assert ask.text == (
        "Не знайшов «стандарт». Розклад для «вікно роботи»: «Стандартний» (Аня, Петро)?"
    )
    assert ask.choices == ["розклад «Стандартний»"]


def _said(who: str, text: str) -> str:
    item = Item(who=who)
    _account_said(item, Plan(SCHEDULES.fields["schedule.window"], [], None, None), SCHEDULES, text)
    return item.who


def test_account_in_the_message_beats_the_record_taken_from_the_dialog():
    text = "я хочу щоб на вихідних збір для Ані теж працював як у будні"
    assert _said("Стандартний", text) == "Аня"
    assert _said("Стандартний", "покажи вікно роботи для Петра") == "Петро"


def test_record_named_or_no_account_in_the_message_stays():
    assert _said("Стандартний", "розклад «Стандартний»") == "Стандартний"
    assert _said("Нічний", "вікно роботи нічного розкладу") == "Нічний"
    assert _said("Нічний", "окно работы ночного расписания") == "Нічний"
    assert _said("Стандартний", "для Ані і Петра") == "Стандартний"  # two: the dialog's stays
    assert _said("Аня", "для Петра") == "Аня"  # not a record: the record question handles it


def test_record_from_the_dialog_gives_way_to_the_default():
    """«Сделать выходными днями 14 и 15 декабря»: no schedule, no account in the message —
    the default schedule, whatever the dialog had; no question."""
    text = "Сделать выходными днями 14 и 15 декабря 2026 года."
    assert _said("Стандартный", text) == ""
    assert _said("Нічний", text) == ""
    assert _said("Олег", "Відправка") == ""
    p, ask = _record("")
    assert ask is None and p.objects == [1]
    p, ask = _record("", kind="read")  # «покажи»: every schedule
    assert ask is None and p.objects == []


def test_without_a_default_the_record_from_the_dialog_stays():
    data = {**SCHEDULES.targets["schedule"], "default": None}
    catalog = Catalog({"fields": [SCHEDULES.fields["schedule.window"]], "targets": [data]})
    item = Item(who="Нічний")
    _account_said(item, Plan(catalog.fields["schedule.window"], [], None, None), catalog, "і 14.12")
    assert item.who == "Нічний"


# --- the answer to the bot's question goes into the command it asked about -----------------


def _change(**item: str) -> Command:
    return Command.of({"kind": "change", "items": [{"setting": "вікно", **item}]})


def test_answer_puts_the_button_into_the_slot_asked_about():
    asked = _change(who="Аня", value="10-18")
    command, keys = answer(SCHEDULES, asked, ["schedule.window"], 0, "who", "розклад «Стандартний»")
    assert command.items[0].who == "розклад «Стандартний»"
    assert command.items[0].value == "10-18" and keys == ["schedule.window"]
    assert asked.items[0].who == "Аня"  # the kept command stays as it was
    command, _ = answer(SCHEDULES, asked, ["schedule.window"], 0, "who", "всім")
    assert command.items[0].who == ALL
    command, _ = answer(SCHEDULES, asked, ["schedule.window"], 0, "part", "усі")
    assert command.items[0].part == ALL
    command, _ = answer(SCHEDULES, asked, ["schedule.window"], 0, "value", "з 10 до 18")
    assert command.items[0].value == "з 10 до 18" and command.items[0].who == "Аня"


def test_answer_with_a_settings_name_picks_it():
    command, keys = answer(SCHEDULES, _change(who="Аня"), [""], 0, "setting", "вікно роботи")
    assert keys == ["schedule.window"] and command.items[0].setting == "schedule.window"
    _, keys = answer(SCHEDULES, _change(who="Аня"), [""], 0, "setting", "щось інше")
    assert keys is None  # not a setting's name: picked again


def test_yes_is_the_only_option_and_no_answer_to_several():
    one = {"choices": ["розклад «Стандартний»"]}
    assert _chosen_answer(one, "так") == "розклад «Стандартний»"
    assert _chosen_answer(one, "розклад «стандартний»") == "розклад «Стандартний»"
    assert _chosen_answer({"choices": ["Аня", "Боря"]}, "так") is None
    assert _chosen_answer({"choices": ["Аня", "Боря"]}, "боря") == "Боря"
    assert _chosen_answer({"choices": []}, "30") is None


# --- a part the message does not say: the LLM's guess from the dialog ----------------------

WINDOW = {
    "key": "schedule.window",
    "label": "вікно роботи",
    "parts": [{"code": "send", "label": "Відправка"}, {"code": "collect", "label": "Збір"}],
}


def _part(part: str, text: str) -> bool:
    return _part_said(Item(part=part), Plan(WINDOW, [], None, None), text)


def test_part_from_the_dialog_is_not_said():
    assert not _part("Збір", "постав вікно роботи для Ані з 10 до 18")
    assert not _part("collect", "постав вікно роботи для Ані з 10 до 18")


def test_part_said_in_any_case_or_not_a_part_stays():
    assert _part("Збір", "зміни збір Ані")
    assert _part("collect", "для збору постав з 10")
    assert _part("Відправка", "відправку Ані з 10 до 18")
    assert _part("розсилка", "розсилку з 10")  # not a part: the decision reads it
    assert _part("*", "усі сесії з 10")
    assert _part("", "з 10 до 18")


def test_another_part_or_record_in_the_message_is_a_new_command():
    asked = Item(who="Аня", part="Відправка")
    assert names_other(WINDOW, asked, Item(who="Аня", part="Збір"), "збір для Аня як у будні")
    assert names_other(WINDOW, asked, Item(who="Боря", part="send"), "Борі з 10 до 18")
    assert names_other(WINDOW, Item(who="Аня", part="*"), Item(part="collect"), "збору з 10")


def test_the_asked_part_and_record_or_none_is_the_answer():
    asked = Item(who="Аня", part="Відправка")
    assert not names_other(WINDOW, asked, Item(who="Аня", part="send"), "відправку з 10 до 18")
    assert not names_other(WINDOW, asked, Item(who="Боря", part="Збір"), "з 10 до 18")  # dialog's
    assert not names_other(WINDOW, asked, Item(who="Ані", part=""), "Ані з 10 до 18")
    stored = Item(who="розклад «Стандартний»", part="send")  # the record's button
    assert not names_other(WINDOW, stored, Item(who="Стандартний"), "стандартний з 10")


# --- an unsure setting: the value's form rules some out ------------------------------

KINDS = Catalog(
    {
        "fields": [
            {"key": "window", "label": "вікно роботи", "kind": "window"},
            {"key": "schedule", "label": "розклад акаунта", "kind": "choice"},
            {"key": "enabled", "label": "канал увімкнено", "kind": "bool"},
            {"key": "days", "label": "вихідні дні", "kind": "dates"},
        ]
    }
)
LIKELY = ["schedule", "window", "enabled", "days"]


def test_a_window_value_fits_only_the_window():
    assert _fitting(KINDS, LIKELY, '{"days": [0, 1, 2, 3, 4, 5, 6]}') == ["window"]


def test_a_list_value_fits_only_the_lists():
    assert _fitting(KINDS, LIKELY, '["2026-12-31"]') == ["days"]


def test_a_plain_value_or_none_rules_nothing_out():
    assert _fitting(KINDS, LIKELY, "так") == LIKELY
    assert _fitting(KINDS, LIKELY, "") == LIKELY
    assert _fitting(KINDS, LIKELY, "{не json") == LIKELY
