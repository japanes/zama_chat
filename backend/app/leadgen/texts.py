"""The bot's words in the lead_gen chat (Ukrainian, like lead_gen's admin)."""

from datetime import date, datetime
from typing import Any

NAMES_SHOWN = 10
TO_ALL = "всім"  # the answer to «Для кого змінити…»: every record
EVERY_PART = "усі"  # the answer to «Сесія для…»: every part
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "нд")


def _names(names: list[str]) -> str:
    shown = [f"«{n}»" for n in names[:NAMES_SHOWN]]
    more = len(names) - len(shown)
    return ", ".join(shown) + (f" і ще {more}" if more > 0 else "")


def which_setting(labels: list[str]) -> str:
    if len(labels) == 1:
        return f"Ви про «{labels[0]}»? Напишіть точніше, що змінити чи показати."
    return f"Яке саме налаштування: {_names(labels)}?"


def record(kind: str, name: str) -> str:
    """«розклад «Стандартний»»: a record never goes bare, «Стандартний» alone says nothing."""
    return f"{kind} «{name}»" if kind else name


def _records(names: list[str], users: dict[str, list[str]] | None = None) -> str:
    """«Стандартний» (Аня, Петро): who works by each record, when lead_gen tells."""
    users = users or {}
    shown = [
        f"«{n}» ({', '.join(users[n])})" if users.get(n) else f"«{n}»" for n in names[:NAMES_SHOWN]
    ]
    more = len(names) - len(shown)
    return ", ".join(shown) + (f" і ще {more}" if more > 0 else "")


def for_whom(
    label: str, target: str, names: list[str], users: dict[str, list[str]] | None = None
) -> str:
    if not names:
        return f"Для «{label}» потрібен запис «{target}», а їх ще немає."
    listed = _records(names, users)
    return f"Для кого змінити «{label}»? {target.capitalize()}: {listed}. Або «{TO_ALL}»."


def which_record(
    said: str, target: str, label: str, names: list[str], users: dict[str, list[str]] | None = None
) -> str:
    """Like which_part: the kind of record and the setting, never a bare «Стандартний»?"""
    what = target[:1].upper() + target[1:] if target else "Запис"
    missed = f"Не знайшов «{said}». " if said else ""
    if not names:
        return f"{missed}{what} для «{label}» — напишіть, будь ласка."
    return f"{missed}{what} для «{label}»: {_records(names, users)}?"


def no_record(
    target: str, label: str, said: str, names: list[str], users: dict[str, list[str]] | None = None
) -> str:
    what = target[:1].upper() + target[1:] if target else "Запис"
    if not names:
        return f"Не знайшов «{said}». {what} для «{label}» ще немає."
    return f"Не знайшов «{said}». {what} для «{label}»: {_records(names, users)}."


def shared_record(
    label: str, target: str, name: str, user_kind: str, user: str, others: list[str]
) -> str:
    """The account works by a record other accounts share: a change there is for all of them."""
    ours = record(target, name)
    return (
        f"«{label[:1].upper() + label[1:]}» задає {ours}, а не {record(user_kind, user)} окремо. "
        f"{ours[:1].upper() + ours[1:]} — також у: {', '.join(others)}. "
        f"Змінити {ours} для всіх?"
    )


def own_record(user_kind: str, user: str, target: str, name: str) -> str:
    """«Акаунт «Аня»: свій розклад (копія «Стандартний»), в інших без змін.» — a change of a
    record other accounts share, for the account named."""
    who = record(user_kind, user)
    return f"{who[:1].upper() + who[1:]}: свій {target} (копія «{name}»), в інших без змін."


def record_of(user_kind: str, user: str, target: str, name: str) -> str:
    """«Акаунт «Аня» — розклад «Стандартний».» before what was shown or changed."""
    who = record(user_kind, user)
    return f"{who[:1].upper() + who[1:]} — {record(target, name)}."


def which_part(field: dict[str, Any], labels: list[str], said: str = "") -> str:
    """Without «Який»: part_label is of any gender (сесія, канал, день кривої)."""
    what = str(field.get("part_label") or "частина")
    what = what[:1].upper() + what[1:]
    missed = f"Не знайшов «{said}». " if said else ""
    if labels:
        return f"{missed}{what} для «{field['label']}»: {_names(labels)}? Або «{EVERY_PART}»."
    return f"{missed}{what} для «{field['label']}» — напишіть, будь ласка."


def which_value(field: dict[str, Any], where: list[str] | None = None, now: str = "") -> str:
    """`where`: the record with its kind and the part («розклад «Стандартний»», «Збір»);
    `now`: lead_gen's read of the current value, which names them itself."""
    options = [o["label"] for o in field.get("options") or []]
    named = [w for w in where or [] if w]
    what = "" if now else f" для «{field['label']}»" + (f" ({' · '.join(named)})" if named else "")
    head = f"Зараз {now}\n\n" if now else ""
    if options and field.get("kind") in ("choice", "multi"):
        return f"{head}Яке нове значення{what}: {_names(options)}?"
    return f"{head}Яке нове значення{what}?"


def unavailable(words: list[str]) -> str:
    said = ", ".join(f"«{w}»" for w in words if w)
    what = f"Це ({said})" if said else "Це"
    return f"{what} через чат змінити чи показати не можна. Це можна зробити в адмінці."


def head(r: dict[str, Any]) -> str:
    """«label · record · part» of a result, a value, a change."""
    where = [r["label"]]
    if r.get("object"):
        where.append(record(r["object"].get("kind") or "", r["object"]["name"]))
    if r.get("part_label"):
        where.append(r["part_label"])
    return " · ".join(where)


def line(r: dict[str, Any]) -> str:
    """«• label · record · part: old → new» of one result of lead_gen's apply."""
    where = head(r)
    if r.get("changed", True):
        return f"• {where}: {r['shown_old']} → {r['shown_new']}"
    return f"• {where}: вже {r['shown_new']}"


def days(results: list[dict[str, Any]]) -> list[str]:
    """«По днях: сьогодні: 30; вт 08.12: 30; …» — what lead_gen's limits check expects ahead."""
    plans = [r for r in results if r.get("plan_text") and r.get("changed", True)]
    if len(plans) == 1:
        return [f"По днях: {plans[0]['plan_text']}"]
    return [f"По днях · {head(r)}: {r['plan_text']}" for r in plans]


def _after(results: list[dict[str, Any]]) -> str:
    """Warnings of lead_gen's limits check and the days ahead, under the changed lines."""
    warnings = [w for r in results for w in [*(r.get("blocks") or []), *(r.get("warnings") or [])]]
    out = (["Зверніть увагу:"] + [f"• {w}" for w in warnings]) if warnings else []
    out += days(results)
    return "\n" + "\n".join(out) if out else ""


def date_label(day: date, today: date) -> str:
    """«завтра», «ср 09.12», like lead_gen's days."""
    if day == today:
        return "сьогодні"
    if (day - today).days == 1:
        return "завтра"
    return f"{WEEKDAYS[day.weekday()]} {day:%d.%m}"


def scheduled_line(e: dict[str, Any]) -> str:
    """«• завтра: label · record: 30 → 20» of a change lead_gen keeps for its day."""
    where = f"• {e['day_label']}: {head(e)}"
    if "shown_before" not in e:  # a cancelled one, one of the list
        return f"{where}: {e['shown']}"
    back = " (як було до команди)" if e.get("back") else ""
    return f"{where}: {e['shown_before']} → {e['shown']}{back}"


def _scheduled(title: str, entries: list[dict[str, Any]]) -> list[str]:
    return [f"{title}:", *(scheduled_line(e) for e in entries)] if entries else []


def applied(
    results: list[dict[str, Any]],
    scheduled: list[dict[str, Any]] | None = None,
    title: str = "Змінено",
) -> str:
    out = [f"{title}:\n" + "\n".join(line(r) for r in results) + _after(results)] if results else []
    return "\n".join([*out, *_scheduled("Заплановано", scheduled or [])])


def unchanged(results: list[dict[str, Any]]) -> str:
    if not results:
        return "Вже так, нічого не змінено."
    return "Вже так, нічого не змінено:\n" + "\n".join(line(r) for r in results)


def undone(results: list[dict[str, Any]], cancelled: list[dict[str, Any]] | None = None) -> str:
    out = (
        ["Повернуто як було:\n" + "\n".join(line(r) for r in results) + _after(results)]
        if results
        else []
    )
    return "\n".join([*out, *_scheduled("Скасовано заплановане", cancelled or [])])


def confirm(
    texts: list[str],
    results: list[dict[str, Any]] | None = None,
    scheduled: list[dict[str, Any]] | None = None,
) -> str:
    lines = [*texts, *days(results or []), *_scheduled("Заплановано", scheduled or [])]
    return "\n".join(lines) + "\nТак чи ні?"


def after_last(entries: list[tuple[str, str, str]]) -> str:
    """What after the command's last day: entries (setting · record, the day after, the last
    value said)."""
    if len(entries) == 1:
        what, day, value = entries[0]
        return f"А з {day} «{what}»: повернути як було до команди чи залишити {value}?"
    lines = [f"• {what}: з {day}, останнє {value}" for what, day, value in entries]
    return (
        "А після останнього дня: повернути як було до команди чи залишити останнє?\n"
        + "\n".join(lines)
    )


def bad_days(start: str, until: str) -> str:
    said = " – ".join(f"«{d}»" for d in (start, until) if d)
    return f"Не зрозумів дні {said}. Напишіть їх ще раз."


def errors(items: list[dict[str, Any]], title: str = "Не змінено") -> str:
    lines = [f"• {e['text']}" for e in items if e.get("text")]
    return f"{title}:\n" + "\n".join(lines) if lines else f"{title}."


def value_line(v: dict[str, Any], kind: bool = True) -> str:
    """`kind`: the record with its kind; without — the header has it once for all lines."""
    obj = v.get("object")
    where = [record((obj.get("kind") or "") if kind else "", obj["name"])] if obj else []
    if v.get("part_label"):
        where.append(v["part_label"])
    who = " · ".join(where)
    shown = v["shown"]
    if v.get("effective") and v["effective"] != shown:
        shown = f"{shown} ({v['effective']})"  # lead_gen's own words: «зараз діє 5 на день…»
    return f"• {who}: {shown}" if who else f"• {shown}"


def read(data: dict[str, Any]) -> str:
    values = data.get("values") or []
    label = data.get("label") or ""
    if not values:
        return f"«{label}»: немає жодного запису."
    if len(values) == 1 and not values[0].get("object") and not values[0].get("part_label"):
        return f"«{label}»: {value_line(values[0])[2:]}"
    shown = {(v["shown"], v.get("effective")) for v in values}
    if len(values) > 1 and len(shown) == 1:
        names = {
            record(v["object"].get("kind") or "", v["object"]["name"])
            for v in values
            if v.get("object")
        }
        whom = f" · {names.pop()}" if len(names) == 1 else " у всіх"  # one record: its parts
        return f"«{label}»{whom}: {value_line({**values[0], 'object': None, 'part_label': ''})[2:]}"
    names = {
        record(v["object"].get("kind") or "", v["object"]["name"])
        for v in values
        if v.get("object")
    }
    if len(names) == 1 and all(v.get("object") for v in values):  # one record: named once
        whom = names.pop()
        lines = [value_line({**v, "object": None}) for v in values]
        if len(lines) == 1:
            return (
                f"«{label}» · {whom}{' · ' if values[0].get('part_label') else ': '}{lines[0][2:]}"
            )
        return f"«{label}» · {whom}:\n" + "\n".join(lines)
    kinds = {(v.get("object") or {}).get("kind") or "" for v in values}
    if len(kinds) == 1 and (kind := kinds.pop()):  # one kind: said once, «(акаунт)»
        return f"«{label}» ({kind}):\n" + "\n".join(value_line(v, kind=False) for v in values)
    return f"«{label}»:\n" + "\n".join(value_line(v) for v in values)


# --- «верни як було» over lead_gen's journal ---------------------------------------------


def when(ts: datetime, today: date) -> str:
    """«сьогодні 14:05», «вчора 09:10», «пн 30.11 14:05», «30.11 14:05», «30.11.2025»."""
    day, hm = ts.date(), f"{ts:%H:%M}"
    ago = (today - day).days
    if ago == 0:
        return f"сьогодні {hm}"
    if ago == 1:
        return f"вчора {hm}"
    if 1 < ago < 7:
        return f"{WEEKDAYS[day.weekday()]} {day:%d.%m} {hm}"
    if day.year == today.year:
        return f"{day:%d.%m} {hm}"
    return f"{day:%d.%m.%Y}"


def past_day(day: date, today: date) -> str:
    """«вчора», «пн 30.11», «30.11.2025»: a day before today."""
    ago = (today - day).days
    if ago == 0:
        return "сьогодні"
    if ago == 1:
        return "вчора"
    if 1 < ago < 7:
        return f"{WEEKDAYS[day.weekday()]} {day:%d.%m}"
    return f"{day:%d.%m}" if day.year == today.year else f"{day:%d.%m.%Y}"


def option_line(n: int, o: dict[str, Any], today: date) -> str:
    ts = datetime.fromisoformat(o["ts"])
    return f"{n}. {when(ts, today)} · {o['who']}: {head(o)}: {o['shown_old']} → {o['shown_new']}"


def which_change(options: list[dict[str, Any]], today: date, more: int) -> str:
    lines = [option_line(i, o, today) for i, o in enumerate(options, 1)]
    out = ["Яку зміну скасувати? Повернеться значення, що було до неї.", *lines]
    if more:
        out.append(f"Показано останні {len(options)}, є ще {more}: щоб старіші, назвіть день.")
    out.append("Натисніть номер або напишіть його.")
    return "\n".join(out)


def nothing_back(quiet: list[tuple[str, str, str]], today: date) -> str:
    """Nothing to return: (head, why, shown now) per setting; why — none / same / a day."""
    lines = []
    for where, why, shown in quiet[:NAMES_SHOWN]:
        if why == "none":
            lines.append(f"• {where}: не змінювалось, зараз {shown}")
        elif why == "same":
            lines.append(f"• {where}: вже як до змін, зараз {shown}")
        else:
            since = past_day(date.fromisoformat(why), today)
            lines.append(f"• {where}: з {since} не змінювалось, зараз {shown}")
    more = len(quiet) - len(lines)
    if more > 0:
        lines.append(f"• і ще {more}")
    return "\n".join(["Нема що повертати:", *lines]) if lines else "Нема що повертати."


def still_scheduled(entries: list[dict[str, Any]]) -> str:
    return "\n".join(["На це ще заплановано:", *(scheduled_line(e) for e in entries)]) + (
        "\nЗаплановане теж зняти?"
    )


def dropped(entries: list[dict[str, Any]]) -> str:
    if not entries:
        return "Запланованого вже немає."
    return "\n".join(["Знято заплановане:", *(scheduled_line(e) for e in entries)])


def report(data: dict[str, Any]) -> str:
    """lead_gen's /report: the title, a line per number, the note."""
    lines = [str(data.get("title") or "")]
    lines += [f"• {x['label']}: {x['value']}" for x in data.get("lines") or []]
    text = "\n".join(line for line in lines if line)
    note = str(data.get("note") or "")
    return f"{text}\n\n{note}" if note else text


CANCELLED = "Скасовано, нічого не змінено."
NOTHING_TO_CONFIRM = "Немає питання, на яке відповісти «так» чи «ні». Що зробити?"
NOTHING_TO_UNDO = "Немає змін, які можна скасувати в цій розмові."
UNDO_DONE_ALREADY = "Цю зміну вже скасовано."
MODEL_DOWN = "Модель зараз недоступна, спробуйте за хвилину."
LEADGEN_DOWN = "Лідген зараз недоступний, спробуйте за хвилину."
NOT_UNDERSTOOD = "Не зрозумів. Напишіть, яке налаштування показати чи змінити."
AFTER_CHOOSE = "Оберіть: повернути як було до команди чи залишити останнє значення."
WHERE = "Це тут:"
WHERE_NONE = "Окремої сторінки для цього не знайшов — подивіться в меню адмінки."
UNDO_BUTTON = "Скасувати"
BACK_BUTTON = "Повернути як було"
KEEP_BUTTON = "Залишити останнє"
YES = "Так"
NO = "Ні"
OPEN_ADMIN = "Відкрити в адмінці"
REVERTED = "Повернуто"
PICK_NUMBER = "Напишіть номер зміни зі списку або натисніть його."
SCHEDULED_KEPT = "Добре, заплановане залишається."
DROP_BUTTON = "Зняти заплановане"
KEEP_SCHEDULED_BUTTON = "Залишити заплановане"
VOICE = "🎤 Голосове"  # the person's voice message whose words were not got
VOICE_OFF = "Голосові ще не налаштовані. Напишіть, будь ласка, текстом."
VOICE_KEY = "Голосові не працюють: сервіс розпізнавання не прийняв ключ. Напишіть текстом."
VOICE_DOWN = "Не вдалося розпізнати голосове. Спробуйте ще раз або напишіть текстом."
VOICE_EMPTY = "Не розібрав слів у голосовому. Спробуйте ще раз або напишіть текстом."
VOICE_FORMAT = "Такий аудіоформат не розпізнаю. Напишіть, будь ласка, текстом."


def voice_too_long(minutes: int) -> str:
    return f"Голосове задовге: до {minutes} хв. Скажіть коротше або напишіть текстом."


# Telegram
TELEGRAM_ONLY = "Надішліть текст або голосове."
TELEGRAM_FAILED = "Сталася помилка. Перевірте в адмінці, чи змінилось, і спробуйте ще раз."
BUTTON_GONE = "Ця кнопка вже не діє. Напишіть, що зробити."


def telegram_hello(telegram_id: int) -> str:
    return (
        "Пишіть або кажіть голосовим, що показати чи змінити в лідгені: «який ліміт в Ані?», "
        "«постав Ані 30 на сьогодні», «де подивитись відповіді?».\n"
        f"Ваш Telegram ID: {telegram_id}"
    )
