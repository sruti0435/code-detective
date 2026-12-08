# Code Detective

Investigate missing objects by querying fictional SQLite databases. The bundled
game has 90 cases and 270 SQL checkpoints.

| Difficulty | Cases | Checkpoints | SQL practice |
| --- | ---: | ---: | --- |
| Beginner | 30 | 60 | Select columns, filter by room and time, and look up IDs |
| Intermediate | 30 | 90 | Join evidence, compare time windows, and identify a suspect |
| Experienced | 30 | 120 | Group swipes, drill into records, and count contradictions with window functions |

## Play

The app requires Python 3 with Tkinter and a graphical desktop. On Ubuntu or
Debian, install Tkinter if Python reports it missing:

```sh
sudo apt install python3-tk
```

Run `python3 -m tkinter` to verify that a test window opens, then run
`python3 code_detective.py`. The game loads its bundled catalog from
[cases.json](cases.json) next to the Python script.

1. Select a difficulty and open its first case. Each solved case unlocks the next
   one in that difficulty.
2. Read the case file, then follow the SQL checkpoint above the console. Run a
   query with the button or Ctrl+Enter. Return the requested columns in order.
   Rows may appear in any order. Use the IDs and locations from earlier results
   to answer the next question.
3. After completing the checkpoints, enter the suspect name, swipe ID, and
   statement ID. If there are multiple valid evidence pairs, submit any one pair.

The scoreboard tracks points and solved cases across all difficulties in the
current session. Each solved case earns 100 points, reduced by 20 for each hint
revealed in that case. Switching cases preserves completed checkpoints, hints,
and points. Each case awards points once. Closing the app ends the session.

## Case catalog

Each case defines its brief, three hints, incident location and time window, and
rows for the evidence tables. The game builds a separate in-memory SQLite
database per case and validates that exactly one suspect has contradictory
evidence. Bundled cases use a `difficulty` and a one-based `sequence` to define
their place in a track.

To load optional standalone cases, host a JSON file in the same format on an
HTTPS endpoint or use the raw file URL from a public GitHub repository:

```sh
python3 code_detective.py --catalog-url https://example.com/case-catalog.json
```

Imported cases appear under **Online cases**. Bundled titles take precedence
when a title is duplicated, and bundled cases remain available if the online
catalog fails.

## Generate a case with Gemini

This optional authoring command uses the Gemini Developer API. Put your key in
the local `.env` file as `GEMINI_API_KEY=your_key`. The file is git-ignored.
An existing `GEMINI_API_KEY` environment variable takes precedence.

```sh
python3 generate_case.py --difficulty Intermediate --theme "A missing exhibit at a planetarium"
```

The command makes one request to Gemini 3.1 Flash-Lite to draft a case brief,
fictional suspects, evidence, and hints. SQLite checks that the case has a
unique suspect and that every checkpoint has a usable answer. A validated
case is appended to its difficulty track in `cases.json` and unlocks after
the preceding case. Restart the game to load the updated catalog.

Use an eligible free-tier Gemini project if you want to avoid API charges.
Only the authoring command calls Gemini. The game runs locally with no
API key or sign-in.
