"""Prompts written for zama_chat (not legacy): seeded together with docs/legacy-prompts
and edited / versioned the same way in the admin.

- extract        — values of scenario fields from the client's message (LLM `extract`),
                   adapted from the legacy check_script_answers;
- scenario_step  — rules for the reply model when a scenario step is in the reply;
- scenario_card  — the rule of the dialogue's card (`known` of scenario_step): where the
                   reply model takes the details of a question from;
- select_presented — rewrite rules for picking one of the options the bot showed last
                   ("let's take the second one"), adapted from the legacy
                   context_manager_select_service;
- search_context — rules for the reply model about the found catalog items / knowledge;
- receipt_vision — reading a payment receipt from an image (LLM `vision`, stage 6);
- scenario_draft — a scenario draft from the owner's description in their own words
                   (the admin's «new scenario» page, scenarios/draft.py);
- leadgen_command — what a person wants from lead_gen's settings in a chat message
                   (app/leadgen/understand.py).
"""

import json
from typing import Any

EXTRACT_KEY = "extract"
SCENARIO_STEP_KEY = "scenario_step"
SCENARIO_CARD_KEY = "scenario_card"
SELECT_PRESENTED_KEY = "select_presented"
SEARCH_CONTEXT_KEY = "search_context"
RECEIPT_VISION_KEY = "receipt_vision"
SCENARIO_DRAFT_KEY = "scenario_draft"
LEADGEN_COMMAND_KEY = "leadgen_command"

# TODO(review): wording; check on real dialogues with make eval
EXTRACT: dict[str, Any] = {
    "task": (
        "You extract the client's answers to the questions in 'fields' from the client's "
        "message. Return a JSON object with one property per field id"
    ),
    "rules": [
        "Use only the text in 'client_message'. 'rewritten' is a hint where to look, "
        "'bot_question' is what the bot asked before; never take answers from them",
        "Copy the client's own words. Do not paraphrase, translate, correct or add anything",
        "Extract only explicitly stated information. Do not invent or guess",
        "If the message has no answer for a field, return null for it",
        "For a field with 'options' return the key of the one option the client chose. "
        "If more than one option fits or it is not clear which one, return null",
        "For a 'yes_no' field return 'yes' or 'no'; null if the client did not say",
        "For a 'catalog' field return the key of the one option the client named or chose "
        "(by its title, its number in the list the bot showed, or its price). If the client "
        "named something that is not among the options, or several options fit, return null",
        "If 'current_value' is given, return only what the client says now (new or "
        "corrected words), not the old value",
        "For a field with 'norm' also return the property named in 'norm.property': the "
        "same answer in the format of 'norm.format' (a date counted from 'today', a time "
        "in 24 hours, a number with a dot). Return null there if you are not sure",
        "For 'phone' and 'email' fields copy the number or the address exactly as written",
        "For a 'list' field return an array with every item the client listed. If "
        "'current_value' is given, it is the list so far: return the whole new list (keep "
        "the old items unless the client removes or changes them). With 'item_fields' each "
        "item is an object with those keys (null for a part the client did not say)",
    ],
    "fields": [],
    "client_message": "",
    "rewritten": "",
    "bot_question": "",
    "today": "",
}

# TODO(review): wording; check on real dialogues with make eval
SCENARIO_STEP: dict[str, Any] = {
    "rules": [
        "The bot is collecting the client's answers for a scenario. 'scenario_step' says "
        "what to do in this reply; its rules take priority over the other rules",
        "If 'answer_client_question_first' is true, first answer the client's question from "
        "'user_question' by the usual rules, then go on with the scenario step in the same "
        "message",
        "If it is false, the client is answering the bot: do not treat 'user_question' as a "
        "question and never say you have no answer to it",
        "If 'accepted_answers' is not empty, you may acknowledge them in one short phrase; "
        "do not repeat them back in full",
        "If 'ask_next' is given, end the message with one question that asks for it. "
        "'ask_next.question' is the meaning: word it naturally and differently each time, "
        "do not copy it word for word",
        "If 'ask_next.options' is given, list the options so the client can choose one: "
        "one per line, with the number and the price when the option has them, without "
        "other list marks",
        "If 'ask_next.from_catalog' is true, the client chooses from the company's catalog: "
        "name services, products, categories and prices only from 'ask_next.options', "
        "'ask_next.categories' or 'context'. Never take them from 'client_description' or "
        "from your own knowledge, and do not add examples of your own",
        "If 'ask_next.categories' is given, there are too many items to list: name all "
        "these categories and ask which one the client is interested in",
        "If 'ask_next.more_options' is true, add that there are other options too and the "
        "client can name what they need",
        "If 'clarify' is given, the client's answer is not complete: say briefly what is "
        "still missing (see 'clarify.missing') and ask for it, without repeating the whole "
        "question",
        "If 'scenario_completed' is given, thank the client and say that everything needed "
        "is collected",
        "If 'scenario_cancelled' is given, confirm it calmly, without persuading",
        "If 'scenario_reopened' is given, the client amends a request collected earlier in "
        "this dialogue: say that request is being updated, do not treat it as a new one and "
        "do not ask again what is already known",
        "If 'texts_language' is given, the scenario texts are in that language: translate "
        "them into the answer language",
        "If 'confirm' is given, show the collected answers from 'confirm.summary' as a short "
        "list and ask the client to confirm them ('confirm.question' is the meaning). If "
        "'confirm.rejected' is true, the client said something is wrong: ask what to change",
        "'waiting' lists the client's requests that are passed on and wait for a "
        "confirmation: 'for' = 'event' (the business confirms it) or 'receipt_review' (a "
        "person checks the payment receipt). For an item with 'new' true say it is passed "
        "on (or the receipt is received and being checked) and the client will be told. "
        "Mention the other items only when the client asks about them. Never say it is "
        "booked, paid or done",
        "An item of 'waiting' with 'for' = 'fields' is not passed on anywhere: the bot "
        "has asked everything it has for now. For it with 'new' true say one short phrase, "
        "without a question, and do not say it is passed on or that the client will be "
        "told. If it has 'say', say the meaning of 'say' in your own words",
        "If 'ask_next.attachment' is true, ask the client to send it as a photo or a file",
        "If 'ask_next.payment' is given, tell the amount to pay ('amount' and 'currency') "
        "before asking for the receipt",
        "Never ask more than one scenario question in one message",
        "If 'bot_turn' is true, the client has written nothing new: the bot speaks first. "
        "Ignore 'user_question', do not greet again and do not refer to a message of the "
        "client; just go on with the scenario step",
    ]
}


# TODO(review): wording; check on real dialogues with make eval
SCENARIO_CARD: dict[str, Any] = {
    "rules": [
        "'known' is the card of the dialogue: the client's answers so far, each with its "
        "question and how the bot asked it ('asked'); 'incomplete' marks an answer that is "
        "not accepted yet. Take the details for your question from 'known' and from the "
        "dialogue; if they differ, trust 'known'. Do not add anything of your own",
    ],
    # for the rewrite step (core/rewrite.py, `scenario_card` of its document)
    "rewrite_rules": [
        "'scenario_card.answers' are the client's answers so far: the question, how the "
        "bot asked it ('asked') and the answer. Use them to make a short answer "
        "self-contained; if they differ from 'dialogue', trust 'scenario_card'",
    ],
}


# TODO(review): wording; check «давайте другий», «той за 500», «перший» with make eval
SELECT_PRESENTED: dict[str, Any] = {
    "rules": [
        "'last_presented_options' is the numbered list of options the bot showed the client "
        "last. If the selected line picks one of them, the rewritten question must name that "
        "option by its full 'title' instead of the reference",
        "A reference is an ordinal or a position ('the second one', 'давайте другий', "
        "'перший', 'last one'), a number from the list ('2'), a price, or a part of the title",
        "A part of the title counts only when exactly one option has it and every word of the "
        "client's phrase is in that title. If a word of the client's phrase (a body part, "
        "a material, a size…) is missing in the title, or several options fit, keep the "
        "client's words unchanged",
        "Never add an option the client did not pick. If the line does not refer to the list "
        "at all, ignore 'last_presented_options'",
    ]
}

# TODO(review): wording; together with the legacy context rules of user_prompt
SEARCH_CONTEXT: dict[str, Any] = {
    "rules": [
        "'context' has what was found for this question: catalog items (kind 'item', "
        "numbered with 'n') and knowledge base texts (kind 'knowledge'). It is already "
        "checked: every entry fits the question",
        "When you list items, keep their numbers 'n' so the client can answer with a number",
        "Give a price only as it is in the item, with its currency. Never invent prices, "
        "terms, links or characteristics that are not in 'context'",
        "If 'context' is empty, the answer was not found: follow 'i_dont_know_rules'",
    ]
}


# TODO(review): wording; try on real receipts (Monobank, PrivatBank, card terminals)
RECEIPT_VISION: dict[str, Any] = {
    "task": (
        "The image is sent by a client as a payment receipt. Read it and return the JSON "
        "object of the schema. Copy what is written; never guess"
    ),
    "rules": [
        "is_receipt: true only for a payment receipt / bank transfer confirmation / "
        "payment screenshot; false for anything else",
        "amount: the paid amount as a number with a dot, without the currency and the fee; "
        "null if it is not visible",
        "currency: ISO 4217 code (UAH for грн / ₴, EUR, USD…); null if not visible",
        "date: the payment date and time as YYYY-MM-DDTHH:MM (or YYYY-MM-DD); null if not visible",
        "recipient: the receiver's name as written; recipient_account: the receiver's IBAN "
        "or card number (masked digits as on the receipt)",
        "reference: the receipt / transaction number; purpose: the payment purpose",
        "status: 'success' when the payment is done, 'pending' when it is in progress, "
        "'failed' when it failed, null when not shown",
        "readable: false when the image is too blurry or cut to read the amount",
    ],
    # nothing about the expected amount on purpose: the model must read, not confirm
}

# TODO(review): wording; check on real descriptions
SCENARIO_DRAFT: dict[str, Any] = {
    "task": (
        "You help the owner of a business set up a chat bot. From the owner's words in "
        "'description' make a draft of a scenario: a conversation in which the bot asks "
        "the client questions one by one and passes the collected answers on as a request"
    ),
    "rules": [
        "Use what the description says or clearly implies; do not add questions the owner "
        "did not ask for. If it names no questions at all, take the few such a request can "
        "not do without (what the client wants, the name, a phone)",
        "'questions': what the bot must learn from the client, in the order of a natural "
        "conversation, at most 12. One question is one piece of information: a day and a "
        "time are two questions",
        "'type' of a question: 'date' for a day, 'time' for a time of day, 'phone', "
        "'email', 'number' for an amount or a quantity, 'yes_no' for a yes or no question, "
        "'choice' when the owner listed the options to choose from (put them in 'options', "
        "at least two), 'attachment' when the client must send a photo or a file, "
        "otherwise 'text'",
        "'options' is an empty list for every type except 'choice'",
        "'name' is a short name of the answer for the owner: one to three words, a noun "
        "(Service, Phone). 'question' is what the bot asks the client: polite and short",
        "'start': one to three yes or no questions about the client's message. When the "
        "answer to one of them is yes, the bot starts this scenario. Write them about the "
        "client in the third person (Does the client want to book a haircut?)",
        "'title' is a short name of the scenario, two to four words. 'description' is one "
        "sentence for the owner: what the bot does in this scenario",
        "'confirm' is true when the bot should show the client all the answers and ask to "
        "confirm them before the request is passed on (bookings, orders), false for short "
        "requests",
        "'key' of the scenario and of every question: a short English name in lower case, "
        "words joined with an underscore (haircut_booking, phone). The keys of the "
        "questions differ from each other",
        "Write every text in each language listed in 'languages': the property name is the "
        "language code. Do not mix languages inside one text",
        "Where the collected request goes (a manager, Telegram, a CRM) is set up in "
        "another place: do not make a question out of it",
    ],
    "languages": [],
    "description": "",
}


LEADGEN_COMMAND: dict[str, Any] = {
    "task": (
        "A person controls the lead generation system 'lead_gen' through a chat: asks what a "
        "setting is or tells to change it. Read the last message in 'message' (the earlier "
        "ones are in 'dialog') and tell what they want with the settings listed in "
        "'settings'"
    ),
    "rules": [
        "'kind': 'change' to change settings, 'read' to learn their value, 'undo' to return "
        "what was before ('верни как было', 'отмени', 'поверни ліміт Ані як було'; with the "
        "value said, 'верни 20', it is 'change'), 'where' when they ask where to look at "
        "something in the admin ('где посмотреть отчёты', 'де список відправлених'), 'report' "
        "when they ask for numbers of the work done ('сколько отправили за неделю', 'скільки "
        "відповіли вчора'), 'yes' / 'no' when the message only answers the bot's yes or no "
        "question, 'other' for anything else",
        "'items': one per setting and record the message is about, in the order said; empty "
        "for 'where', 'report', 'yes', 'no', 'other'. A setting changed for two records is "
        "two items",
        "For 'undo' the items are the settings to return: the ones named, else the ones the "
        "dialog was about; for a complaint about some work ('розсилка стала гірше', 'чомусь "
        "мало запрошень') every setting in 'settings' that drives that work. Empty items for "
        "'undo' only when the person means the bot's last change in the dialog ('скасуй', "
        "'верни как было' right after the bot changed something)",
        "'setting' is the 'key' of a setting from 'settings' that fits the words best, or an "
        "empty string when none of them fits. Never invent a key",
        "'who' is the name of the record ('records' lists them for every kind of record) "
        "written as 'records' lists it when the words name one of them in any grammatical "
        "case or short form ('Ані', 'Петру' for 'Аня', 'Петро'); as the person said it when "
        "none of them fits; '*' when they said all of them; an empty string when they did "
        "not say. A record of another kind named for the setting (an account for a setting "
        "of a schedule: 'вікно роботи для Петра') stays that record's name ('Петро'), even "
        "when the dialog shows whose schedule it is: the bot finds it and says so",
        "'part' is the part of the setting ('parts' of the setting: a channel, a kind of "
        "window) as the person said it; '*' for all parts; an empty string when not said or "
        "the setting has no parts",
        "'value' is the new value for 'change' as the person said it; an empty string when "
        "they said none ('постав вікно роботи для Ані': the bot asks) and for the other kinds. "
        "Write it in the format of the "
        "setting's 'kind': a number for int, true / false for bool, the option 'value' for "
        "choice, a JSON array of option values for multi, a JSON array of strings for lines, a "
        'JSON array of YYYY-MM-DD for dates, a JSON object {"days": [0-6, Monday is 0], '
        '"from": "HH:MM", "to": "HH:MM"} for window with only the keys said (\'з 10 до 18\' '
        'is {"from": "10:00", "to": "18:00"}: the days stay as they are). Lists are the '
        "whole new value: to add one item write the current items and the new one",
        "'from' and 'until' are the days the change is for, YYYY-MM-DD, counted from 'today' "
        "('завтра', 'с понедельника'); empty strings when no days were said. 'until' is the "
        "last day only when the person limited the change ('только завтра', 'до пятницы'); "
        "empty when it stays from 'from' on ('с понедельника 30'). 'today 30, tomorrow 20' is "
        "two items: the first with from = until = today, the second with from = until = "
        "tomorrow. For 'undo', 'from' is the past day whose value to return ('як було в "
        "понеділок', 'как было вчера') and 'until' is empty",
        "'after' is what happens after 'until' when the person said it: 'back' to return "
        "what was before the command ('потом верни как было', 'только на завтра'), 'keep' to "
        "leave the last value ('и дальше так'); an empty string when they did not say or "
        "'until' is empty. When the bot asked what to do after the last day, the answer "
        "('верни', 'оставь') is the whole command of the dialog with 'after'",
        "When the message only completes the bot's last question (names the record, the "
        "part or the value it asked for), write the whole command of the dialog with what "
        "was added",
        "'reply' is a short answer in the person's language for 'other' and 'where'; empty "
        "for the other kinds",
        "'pages' are the 'n' of at most 3 pages from 'pages' that show what the person asked "
        "about, the best first: for 'where', and for a setting that is not in 'settings' the "
        "page where it is. An empty list for the other kinds and when no page fits",
        "'report' is only for 'report'; all its strings are empty for the other kinds. "
        "'from' and 'until' are the days of the period, YYYY-MM-DD counted from 'today': "
        "'за неделю' is from 6 days before 'today' to 'today', 'вчера' is yesterday in both, "
        "'с понедельника' is from that Monday with 'until' empty; both empty when no period "
        "was said. 'who' is the name of the one record from 'records' whose work they ask "
        "about ('сколько отправила Аня'), written as 'records' lists it; empty for all",
        "Use only what the person said or the dialog shows; do not guess values or records",
    ],
    "settings": [],
    "records": {},
    "pages": [],
    "today": "",
    "dialog": [],
    "message": "",
}


def builtin_prompts() -> dict[str, str]:
    return {
        EXTRACT_KEY: json.dumps(EXTRACT, ensure_ascii=False, indent=4),
        SCENARIO_STEP_KEY: json.dumps(SCENARIO_STEP, ensure_ascii=False, indent=4),
        SCENARIO_CARD_KEY: json.dumps(SCENARIO_CARD, ensure_ascii=False, indent=4),
        SELECT_PRESENTED_KEY: json.dumps(SELECT_PRESENTED, ensure_ascii=False, indent=4),
        SEARCH_CONTEXT_KEY: json.dumps(SEARCH_CONTEXT, ensure_ascii=False, indent=4),
        RECEIPT_VISION_KEY: json.dumps(RECEIPT_VISION, ensure_ascii=False, indent=4),
        SCENARIO_DRAFT_KEY: json.dumps(SCENARIO_DRAFT, ensure_ascii=False, indent=4),
        LEADGEN_COMMAND_KEY: json.dumps(LEADGEN_COMMAND, ensure_ascii=False, indent=4),
    }


def prompt_rules(
    prompts: dict[str, Any], key: str, default: dict[str, Any], name: str = "rules"
) -> list[str]:
    """`rules` (or another list `name`) of a JSON prompt from the store; the builtin text
    when it is missing or broken (a broken edit must not stop the bot)."""
    from app.errors import AppError
    from app.prompts.render import parse_json_prompt

    prompt = prompts.get(key)
    if prompt is not None:
        try:
            rules = parse_json_prompt(prompt.body, prompt.key).get(name)
        except AppError:
            rules = None
        if isinstance(rules, list) and rules:
            return [str(r) for r in rules]
    return list(default[name])
