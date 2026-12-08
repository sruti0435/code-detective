"""Generate and validate a Code Detective case for the bundled catalog."""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from code_detective import (
    CASE_COLUMNS, DIFFICULTIES, LOCAL_CATALOG, MAX_CATALOG_BYTES, ROW_LIMIT,
    DetectiveCase, load_catalog, validate_case,
)

ENV_FILE = Path(__file__).with_name(".env")
MODEL = "gemini-3.1-flash-lite"
ENDPOINT = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
TEXT = {"type": "string"}
INTEGER = {"type": "integer"}
ROW_FIELDS = {
    "suspects": ("id", "name", "role"),
    "access_logs": ("id", "suspect_id", "location", "direction", "time"),
    "statements": ("id", "suspect_id", "claimed_location", "start_time", "end_time", "account"),
}
TEXT_FIELDS = ("title", "brief", "location", "start", "end")


def object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties)}


def response_schema():
    properties = dict.fromkeys(TEXT_FIELDS, TEXT)
    properties["hints"] = {"type": "array", "items": TEXT, "minItems": 3, "maxItems": 3}
    for table, fields in ROW_FIELDS.items():
        row = {field: INTEGER if kind is int else TEXT for field, kind in zip(fields, CASE_COLUMNS[table])}
        properties[table] = {"type": "array", "items": object_schema(row), "minItems": 1, "maxItems": 24}
    return object_schema(properties)


def read_api_key():
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if key:
        return key
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text().splitlines():
            name, _, value = line.partition("=")
            if name.strip() == "GEMINI_API_KEY":
                key = value.strip().strip('\"\'')
                if key:
                    return key
    raise ValueError("Set GEMINI_API_KEY in .env before generating a case.")


def request_case(key, difficulty, theme):
    prompt = f"""Author one original fictional {difficulty} SQL detective mystery.
Theme: {theme}
Write a short storyline with a concrete incident, a motive, and plausible alternate leads.
Use fictional characters only. Include five suspects and 8–16 authenticated badge swipes.
Use one same-day incident location and window in 24-hour HH:MM. The brief must not name
the culprit or reveal the evidence IDs. Use positive integer IDs and reference existing suspects.
Exactly one suspect must have a swipe at the incident location within the incident window
and within one of their statement windows while claiming to be in a different location.
Windows are inclusive. Include both plausible innocent swipes and an unrelated off-window clue.
For Experienced cases, include multiple contradictory swipes for the one culprit so counting
contradictions is meaningful. Hints should build from filtering swipes, to matching statement
windows, to comparing locations without giving the solution. Return only the structured case."""
    request = Request(
        ENDPOINT,
        data=json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": response_schema(),
                "maxOutputTokens": 4096,
                "thinkingConfig": {"thinkingLevel": "MINIMAL"},
            },
        }).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
    )
    try:
        with urlopen(request, timeout=45) as response:
            payload = json.loads(response.read(MAX_CATALOG_BYTES + 1))
    except HTTPError as error:
        if error.code == 429:
            raise ValueError("Gemini quota or rate limit reached. Try again later.") from None
        raise ValueError(f"Gemini rejected the request (HTTP {error.code}). Check your key and model access.") from None
    except (URLError, TimeoutError):
        raise ValueError("Could not reach Gemini. Check your network and try again.") from None

    try:
        candidate = payload["candidates"][0]
        if candidate["finishReason"] != "STOP":
            raise ValueError("Gemini did not finish generating a complete case.")
        parts = candidate["content"]["parts"]
        return json.loads("".join(part.get("text", "") for part in parts if not part.get("thought")))
    except (KeyError, IndexError, TypeError, json.JSONDecodeError):
        raise ValueError("Gemini did not return a usable case.") from None


def prepare_case(draft, difficulty, catalog):
    try:
        case = {field: draft[field] for field in (*TEXT_FIELDS, "hints")}
        for table, fields in ROW_FIELDS.items():
            rows = draft[table]
            if not isinstance(rows, list) or len(rows) > 24:
                raise ValueError(f"Invalid row count in {table}.")
            case[table] = [[row[field] for field in fields] for row in rows]
    except (KeyError, TypeError):
        raise ValueError("Gemini returned incomplete case data.") from None

    validate_case(case)
    title = case["title"].strip()
    if any(existing["title"].strip().casefold() == title.casefold() for existing in catalog):
        raise ValueError("Gemini generated a case title already in the catalog.")
    case["title"] = title
    case["difficulty"] = difficulty
    case["sequence"] = 1 + max(
        (existing["sequence"] for existing in catalog if existing.get("difficulty") == difficulty),
        default=0,
    )
    game = DetectiveCase(case)
    try:
        if any(not rows or len(rows) > ROW_LIMIT for _, rows in game.checkpoints(difficulty)):
            raise ValueError("The case has a checkpoint without a usable answer.")
    finally:
        game.db.close()
    return case


def append_case(case, catalog_path):
    original = catalog_path.read_text(encoding="utf-8").rstrip()
    entry = json.dumps(case, ensure_ascii=False, indent=2)
    entry = "\n".join("  " + line for line in entry.splitlines())
    updated = f"{original[:-1].rstrip()},\n{entry}\n]\n".encode("utf-8")
    if len(updated) > MAX_CATALOG_BYTES:
        raise ValueError("Adding this case would exceed the catalog size limit.")

    with tempfile.NamedTemporaryFile(dir=catalog_path.parent, delete=False) as temporary:
        temp_path = Path(temporary.name)
    try:
        temp_path.write_bytes(updated)
        temp_path.chmod(catalog_path.stat().st_mode & 0o777)
        temp_path.replace(catalog_path)
    finally:
        temp_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--difficulty", choices=DIFFICULTIES, default="Intermediate")
    parser.add_argument("--theme", default="A sealed museum shipment disappears during a restoration handoff")
    args = parser.parse_args()

    try:
        key = read_api_key()
        draft = request_case(key, args.difficulty, args.theme)
        # Acquire the catalog lock after the network request so separate calls can generate in parallel.
        lock = LOCAL_CATALOG.with_suffix(".json.lock")
        with lock.open("x"):
            try:
                case = prepare_case(draft, args.difficulty, load_catalog())
                append_case(case, LOCAL_CATALOG)
            finally:
                lock.unlink()
    except FileExistsError:
        parser.exit(1, "The case catalog is locked by another generator. Try again after it finishes.\n")
    except (OSError, ValueError, sqlite3.Error, RecursionError) as error:
        parser.exit(1, f"Could not generate case: {error}\n")
    print(f'Added {case["title"]} to {args.difficulty} as case {case["sequence"]}.')


if __name__ == "__main__":
    main()
