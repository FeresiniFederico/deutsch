# deutsch
Learning German — currently working towards A2 level, on the way to fluency.

A Telegram-style bot for practising German, built in Python.

## Structure
- `bot.py` — entry point
- `config.py` / `state.py` — configuration and session state
- `handlers/` — conversation handlers
- `prompts/` — prompts used for practice exercises
- `services/` — supporting services
- `tests/` — tests

## Run locally
```
pip install -r requirements.txt
python bot.py
```

## Storage

All storage goes through an interface, `StorageService`
(`services/storage.py`), which covers the learning context and the
current daily exercise. Callers (bot and handlers) only use that
interface.

The default implementation is Google Sheets
(`services/sheets.py`: `SheetsService`, alias `GoogleSheetsStorage`)
— context in the block from cell A10 downwards, exercise in cell
Z10, streak as JSON in cell E10, and the last daily-exercise run
date in cell F10 — and the behaviour is unchanged. The streak and
last-run date used to live in a local `last_run.json` file; they
are now read and written through the same interface, with the
streak rules kept in `state.py`.

To migrate to a database or another backend:

1. Implement `StorageService` in a new module.
2. Return it from `create_default_storage()` in `services/__init__.py`.

Nothing else needs to change.
