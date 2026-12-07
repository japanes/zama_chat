"""The chat that controls lead_gen (lead_gen's CHAT-CONTROL.md).

A person writes («поставь лимит инвайтов 30 Ивану»), the LLM tells what they want, the
decisions pick the setting, the record and its part from lead_gen's catalog, and lead_gen's
control API (/api/control) reads or changes it. What may be changed, the checks and the
journal are lead_gen's; here only the dialog.

- client.py   — lead_gen's control API and its catalog;
- understand.py — the message → what to do (LLM `extract` + decisions);
- flow.py     — the dialog: answers, «Точно…?», «Скасувати»;
- texts.py    — the bot's words.
"""
