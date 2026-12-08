"""A small SQL mystery game. Run with Python 3 and Tkinter."""

import argparse
from collections import Counter
from dataclasses import dataclass
import json
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen


SCHEMA_GUIDE = """Database schema
suspects(id, name, role)
access_logs(id, suspect_id, location, direction, time)
statements(id, suspect_id, claimed_location, start_time, end_time, account)

All times use 24-hour HH:MM format. Time windows include both endpoints."""

CASE_COLUMNS = {
    "suspects": (int, str, str),
    "access_logs": (int, int, str, str, str),
    "statements": (int, int, str, str, str, str),
}
CLOCK_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
MAX_CATALOG_BYTES = 1_000_000
LOCAL_CATALOG = Path(__file__).with_name("cases.json")
DIFFICULTIES = ("Beginner", "Intermediate", "Experienced")
BONUS_TRACK = "Online cases"
POINTS_PER_CASE = 100
HINT_COST = 20


def load_catalog(source=None):
    if source is None:
        data = LOCAL_CATALOG.read_bytes()
    else:
        url = urlsplit(source)
        if url.scheme != "https" or not url.hostname:
            raise ValueError("Use an HTTPS catalog URL.")
        with urlopen(source, timeout=5) as response:
            if urlsplit(response.url).scheme != "https":
                raise ValueError("The catalog redirected to a non-HTTPS URL.")
            data = response.read(MAX_CATALOG_BYTES + 1)
    if len(data) > MAX_CATALOG_BYTES:
        raise ValueError("The catalog exceeds 1 MB.")
    cases = json.loads(data)
    if not isinstance(cases, list) or not cases:
        raise ValueError("The case catalog must contain a list of cases.")
    titles = set()
    for case in cases:
        validate_case(case)
        if case["title"] in titles:
            raise ValueError("Case titles must be unique.")
        titles.add(case["title"])
    return cases


def validate_case(case):
    if not isinstance(case, dict):
        raise ValueError("Each case must be a JSON object.")
    for field in ("title", "brief", "location", "start", "end"):
        if not isinstance(case.get(field), str) or not case[field].strip():
            raise ValueError(f"Missing or invalid case field: {field}")
    valid_window = all(CLOCK_TIME.fullmatch(case[field]) for field in ("start", "end"))
    if not valid_window or case["start"] > case["end"]:
        raise ValueError("Use an ordered, same-day case window in HH:MM format.")
    hints = case.get("hints")
    if not isinstance(hints, list) or len(hints) != 3 or not all(
        isinstance(hint, str) and hint.strip() for hint in hints
    ):
        raise ValueError("Each case needs three hints.")
    for table, types in CASE_COLUMNS.items():
        rows = case.get(table)
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"Missing evidence rows for {table}.")
        for row in rows:
            if not isinstance(row, list) or len(row) != len(types) or any(
                type(value) is not kind for value, kind in zip(row, types)
            ):
                raise ValueError(f"Invalid evidence row in {table}.")
            if any(type(value) is int and not 0 < value < 10**18 for value in row):
                raise ValueError(f"Invalid ID in {table}.")
    if any(not CLOCK_TIME.fullmatch(row[4]) for row in case["access_logs"]):
        raise ValueError("Swipe times must be in HH:MM format.")
    for statement in case["statements"]:
        start, end = statement[3:5]
        if not (CLOCK_TIME.fullmatch(start) and CLOCK_TIME.fullmatch(end) and start <= end):
            raise ValueError("Statement times must form an ordered, same-day window.")
    investigation = DetectiveCase(case)
    investigation.db.close()


STARTER_QUERY = "SELECT id, name, role FROM suspects;"
ROW_LIMIT = 200


CONTRADICTIONS = """
    FROM suspects AS s
    JOIN access_logs AS a ON a.suspect_id = s.id
    JOIN statements AS t ON t.suspect_id = s.id
    WHERE a.location = ?
      AND a.time BETWEEN ? AND ?
      AND a.time BETWEEN t.start_time AND t.end_time
      AND a.location <> t.claimed_location
"""


class DetectiveCase:
    def __init__(self, definition):
        self.definition = definition
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE suspects (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL
            );
            CREATE TABLE access_logs (
                id INTEGER PRIMARY KEY, suspect_id INTEGER REFERENCES suspects(id),
                location TEXT NOT NULL, direction TEXT NOT NULL, time TEXT NOT NULL
            );
            CREATE TABLE statements (
                id INTEGER PRIMARY KEY, suspect_id INTEGER REFERENCES suspects(id),
                claimed_location TEXT NOT NULL, start_time TEXT NOT NULL,
                end_time TEXT NOT NULL, account TEXT NOT NULL
            );

        """)
        try:
            with self.db:
                for table, types in CASE_COLUMNS.items():
                    placeholders = ", ".join("?" for _ in types)
                    self.db.executemany(
                        f"INSERT INTO {table} VALUES ({placeholders})", definition[table]
                    )
                suspects = self.db.execute(
                    f"SELECT DISTINCT s.id {CONTRADICTIONS}",
                    self.window,
                ).fetchall()
                if len(suspects) != 1:
                    raise ValueError(f'{definition["title"]} must have exactly one suspect with contradictory evidence.')
            self.db.execute("PRAGMA query_only = ON")
        except (sqlite3.Error, ValueError):
            self.db.close()
            raise
        self.db.set_authorizer(self.authorize)

    @property
    def window(self):
        return tuple(self.definition[key] for key in ("location", "start", "end"))

    @staticmethod
    def authorize(action, name, detail, database, source):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and name in (
            "suspects", "access_logs", "statements"
        ):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and detail.lower() != "load_extension":
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    def query(self, sql):
        deadline = time.monotonic() + 0.5
        self.db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        try:
            cursor = self.db.execute(sql)
            if cursor.description is None:
                raise ValueError("Enter a SELECT query.")
            columns = [column[0] for column in cursor.description]
            rows = cursor.fetchmany(ROW_LIMIT + 1)
            return columns, rows[:ROW_LIMIT], len(rows) > ROW_LIMIT
        except sqlite3.Warning as error:
            raise ValueError(str(error)) from error
        finally:
            self.db.set_progress_handler(None, 0)

    def check_accusation(self, suspect, swipe_id, statement_id):
        evidence = self.db.execute(
            f"SELECT s.name {CONTRADICTIONS} AND a.id = ? AND t.id = ?",
            (*self.window, swipe_id, statement_id),
        ).fetchone()
        return evidence is not None and evidence[0].casefold() == suspect.strip().casefold()

    def checkpoints(self, difficulty):
        if difficulty == BONUS_TRACK:
            return []
        location, start, end = self.window
        steps = []
        if difficulty == "Experienced":
            steps.append((
                "Group swipes in the incident window by location. Return location, swipe_count. "
                "Find the incident room in your result before drilling into its records.",
                self.db.execute(
                    "SELECT location, COUNT(*) FROM access_logs WHERE time BETWEEN ? AND ? "
                    "GROUP BY location", (start, end)
                ).fetchall(),
            ))
        room = (
            "the incident room from your location counts"
            if steps else "the incident room in the case file"
        )
        swipes = self.db.execute(
            "SELECT id, suspect_id, time FROM access_logs WHERE location = ? AND time BETWEEN ? AND ?",
            (location, start, end),
        ).fetchall()
        steps.append((
            f"Find swipes for {room} during the incident window. Return id, suspect_id, time.",
            swipes,
        ))
        if difficulty == "Beginner":
            ids = sorted({row[1] for row in swipes})
            placeholders = ", ".join("?" for _ in ids)
            steps.append((
                "Use the suspect IDs from your swipe results to find their statements. Return id, "
                "suspect_id, claimed_location, start_time, end_time. Compare the two results.",
                self.db.execute(
                    "SELECT id, suspect_id, claimed_location, start_time, end_time "
                    f"FROM statements WHERE suspect_id IN ({placeholders})",
                    ids,
                ).fetchall(),
            ))
            return steps

        evidence_columns = "a.id, t.id, s.id"
        prompt = (
            "Use the swipe IDs from your previous result. Join swipes to statements by suspect_id "
            "and keep contradictions where the swipe occurred during the statement window. "
            "Return swipe_id, statement_id, suspect_id."
        )
        if difficulty == "Experienced":
            evidence_columns += ", COUNT(*) OVER (PARTITION BY s.id)"
            prompt += (
                " Add a fourth column counting contradictory swipe/statement pairs per suspect. "
                "A window function can keep each evidence pair visible."
            )
        conflicts = self.db.execute(
            f"SELECT {evidence_columns} {CONTRADICTIONS}", self.window
        ).fetchall()
        steps.append((prompt, conflicts))
        steps.append((
            "Use the suspect ID from the contradiction results to identify who to accuse. Return id, name.",
            self.db.execute(
                "SELECT id, name FROM suspects WHERE id = ?", (conflicts[0][2],)
            ).fetchall(),
        ))
        return steps


@dataclass
class CaseProgress:
    checkpoint: int = 0
    hints_used: int = 0
    points: int = 0
    last_query: str = STARTER_QUERY


class DetectiveSession:
    def __init__(self, cases):
        self.tracks = {
            level: sorted(
                (case for case in cases if case.get("difficulty") == level),
                key=lambda case: case["sequence"],
            )
            for level in DIFFICULTIES
        }
        bonus = [case for case in cases if case.get("difficulty") not in DIFFICULTIES]
        if bonus:
            self.tracks[BONUS_TRACK] = bonus
        self.tracks = {level: track for level, track in self.tracks.items() if track}
        self.progress = {case["title"]: CaseProgress() for case in cases}

    @property
    def score(self):
        return sum(progress.points for progress in self.progress.values())

    @property
    def solved(self):
        return sum(progress.points > 0 for progress in self.progress.values())

    def available(self, difficulty):
        track = self.tracks[difficulty]
        if difficulty == BONUS_TRACK:
            return track
        for index, case in enumerate(track):
            if not self.progress[case["title"]].points:
                return track[:index + 1]
        return track

    def solve(self, case, difficulty, suspect, swipe_id, statement_id):
        progress = self.progress[case.definition["title"]]
        if progress.points or progress.checkpoint != len(case.checkpoints(difficulty)):
            return 0
        if not case.check_accusation(suspect, swipe_id, statement_id):
            return 0
        progress.points = POINTS_PER_CASE - HINT_COST * progress.hints_used
        return progress.points


class DetectiveApp:
    def __init__(self, root, cases, catalog_error=""):
        import tkinter as tk
        from tkinter import ttk

        self.root = root
        self.session = DetectiveSession(cases)
        self.case = None
        self.steps = []
        root.title("Code Detective")
        root.geometry("1160x760")
        root.minsize(800, 560)
        root.configure(background="#111827")

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure(".", background="#111827", foreground="#e2e8f0")
        style.configure("TLabel", foreground="#e2e8f0")
        style.configure("Title.TLabel", foreground="#5eead4", font=("TkDefaultFont", 18, "bold"))
        style.configure("Score.TLabel", foreground="#fbbf24", font=("TkDefaultFont", 11, "bold"))
        style.configure("Clue.TLabel", foreground="#c4b5fd")
        style.configure("Success.TLabel", foreground="#5eead4")
        style.configure("Error.TLabel", foreground="#fda4af")
        style.configure("TButton", background="#273449", padding=(9, 5))
        style.configure("Accent.TButton", background="#5eead4", foreground="#102724")
        style.map("TButton", background=[("active", "#3b4c66")], foreground=[("disabled", "#a0aec0")])
        style.map("Accent.TButton", background=[("disabled", "#273449"), ("active", "#99f6e4")])
        style.configure("TEntry", fieldbackground="#202d43", insertcolor="#e2e8f0")
        style.configure("TCombobox", selectbackground="#273449", selectforeground="#e2e8f0")
        style.map("TCombobox", fieldbackground=[("readonly", "#273449")])
        style.configure("Treeview", background="#182236", fieldbackground="#182236", rowheight=24)
        style.configure("Treeview.Heading", background="#273449", foreground="#5eead4")
        style.map("Treeview", background=[("selected", "#345175")])
        root.option_add("*TCombobox*Listbox.background", "#273449")
        root.option_add("*TCombobox*Listbox.foreground", "#e2e8f0")

        header = ttk.Frame(root, padding=(12, 12, 12, 2))
        header.pack(fill="x")
        ttk.Label(header, text="Code Detective", style="Title.TLabel").pack(side="left")
        self.score_label = ttk.Label(header, style="Score.TLabel")
        self.score_label.pack(side="right")

        toolbar = ttk.Frame(root, padding=(12, 10, 12, 0))
        toolbar.pack(fill="x")
        ttk.Label(toolbar, text="Difficulty").pack(side="left", padx=(0, 8))
        self.difficulty = ttk.Combobox(
            toolbar, state="readonly", width=15, values=list(self.session.tracks),
        )
        self.difficulty.current(0)
        self.difficulty.pack(side="left", padx=(0, 16))
        self.difficulty.bind("<<ComboboxSelected>>", self.change_difficulty)
        ttk.Label(toolbar, text="Case files").pack(side="left", padx=(0, 8))
        self.selector = ttk.Combobox(toolbar, state="readonly", width=38)
        self.selector.pack(side="left")
        self.selector.bind("<<ComboboxSelected>>", self.switch_case)
        self.next_button = ttk.Button(toolbar, text="Next case", command=self.next_case)
        self.next_button.pack(side="left", padx=8)
        self.track_status = ttk.Label(toolbar)
        self.track_status.pack(side="right")
        if catalog_error:
            ttk.Label(root, text="Online catalog unavailable. Showing bundled cases.").pack(anchor="w", padx=12)

        panes = ttk.Panedwindow(root, orient="horizontal")
        panes.pack(fill="both", expand=True, padx=12, pady=12)
        case_file = ttk.Frame(panes, width=340)
        frame = ttk.Frame(panes, padding=(10, 0, 0, 0))
        panes.add(case_file, weight=0)
        panes.add(frame, weight=1)

        text_colors = {
            "background": "#182236", "foreground": "#e2e8f0",
            "insertbackground": "#5eead4", "selectbackground": "#345175",
            "relief": "flat", "highlightthickness": 0,
        }
        brief = tk.Text(case_file, width=35, height=1, wrap="word", padx=14, pady=14, **text_colors)
        self.brief = brief
        scrollbar = ttk.Scrollbar(case_file, orient="vertical", command=brief.yview)
        scrollbar.pack(side="right", fill="y")
        brief.pack(side="left", fill="both", expand=True)
        brief.configure(yscrollcommand=scrollbar.set)
        brief.tag_configure("title", font=("TkDefaultFont", 14, "bold"), foreground="#5eead4")
        self.checkpoint_label = ttk.Label(frame, justify="left", style="Clue.TLabel")
        self.checkpoint_label.pack(anchor="w", pady=(0, 8))
        ttk.Label(frame, text="SQL console").pack(anchor="w")
        self.editor = tk.Text(
            frame, height=5, wrap="word", undo=True, font="TkFixedFont", padx=10, pady=8,
            **text_colors,
        )
        self.editor.pack(fill="x")
        self.editor.bind("<Control-Return>", self.run_query)

        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=6)
        ttk.Button(
            actions, text="Run query (Ctrl+Enter)", command=self.run_query, style="Accent.TButton",
        ).pack(side="left")
        self.hint_button = ttk.Button(actions, text="Reveal hint (0/3)", command=self.reveal_hint)
        self.hint_button.pack(side="right")

        self.query_status = ttk.Label(frame, text="")
        self.query_status.pack(anchor="w")
        results = ttk.Frame(frame)
        results.pack(fill="both", expand=True)
        results.columnconfigure(0, weight=1)
        results.rowconfigure(0, weight=1)
        self.table = ttk.Treeview(results, show="headings", height=5)
        self.table.tag_configure("alternate", background="#202d43")
        self.table.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(results, orient="vertical", command=self.table.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(results, orient="horizontal", command=self.table.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)

        self.hint_label = ttk.Label(frame, justify="left", style="Clue.TLabel")
        self.hint_label.pack(anchor="w", pady=6)

        accusation = ttk.LabelFrame(frame, text="Submit your accusation", padding=8)
        accusation.pack(fill="x")
        self.entries = []
        for column, label in enumerate(("Suspect name", "Swipe ID", "Statement ID")):
            ttk.Label(accusation, text=label).grid(row=0, column=column, sticky="w", padx=4)
            entry = ttk.Entry(accusation, width=15 if column == 0 else 10)
            entry.grid(row=1, column=column, sticky="ew", padx=4)
            entry.bind("<Return>", self.submit)
            self.entries.append(entry)
        self.submit_button = ttk.Button(accusation, text="Accuse", command=self.submit)
        self.submit_button.grid(row=1, column=3, padx=4)
        self.verdict = ttk.Label(accusation)
        self.verdict.grid(row=2, column=0, columnspan=4, sticky="w", padx=4, pady=(5, 0))
        frame.bind("<Configure>", self.resize_messages)
        self.change_difficulty()
        root.protocol("WM_DELETE_WINDOW", self.close)

    def change_difficulty(self, event=None):
        self.refresh_cases()
        self.selector.current(len(self.available_cases) - 1)
        self.switch_case()

    def refresh_cases(self):
        difficulty = self.difficulty.get()
        self.available_cases = self.session.available(difficulty)
        self.selector["values"] = [case["title"] for case in self.available_cases]
        total = len(self.session.tracks[difficulty])
        self.track_status.configure(text=f"{len(self.available_cases)}/{total} available")
        self.score_label.configure(text=f"Session score  {self.session.score}   •   Solved  {self.session.solved}")

    def next_case(self):
        self.selector.current(self.selector.current() + 1)
        self.switch_case()

    def switch_case(self, event=None):
        definition = self.available_cases[self.selector.current()]
        if self.case is not None:
            if self.case.definition is definition:
                return
            self.case.db.close()
        self.case = DetectiveCase(definition)
        self.steps = self.case.checkpoints(self.difficulty.get())
        self.progress = self.session.progress[definition["title"]]
        self.hint_label.configure(
            text=definition["hints"][self.progress.hints_used - 1] if self.progress.hints_used else ""
        )
        self.hint_button.configure(text=f"Reveal hint ({self.progress.hints_used}/3)")
        self.hint_button.state(
            ["disabled" if self.progress.points or self.progress.hints_used == 3 else "!disabled"]
        )
        for entry in self.entries:
            entry.delete(0, "end")
        self.brief.configure(state="normal")
        self.brief.delete("1.0", "end")
        self.brief.insert("end", definition["title"] + "\n\n", "title")
        self.brief.insert(
            "end",
            f'{definition["brief"]}\n\nIncident room   {definition["location"]}\n'
            f'Incident window   {definition["start"]}–{definition["end"]}\n\n{SCHEMA_GUIDE}',
        )
        self.brief.configure(state="disabled")
        self.brief.yview_moveto(0)
        self.editor.delete("1.0", "end")
        self.editor.insert("1.0", self.progress.last_query)
        self.editor.edit_reset()
        self.run_query(check_checkpoint=False)
        self.refresh_progress()

    def refresh_progress(self):
        index = self.progress.checkpoint
        if self.progress.points:
            prompt = "Case closed."
            rank = ("Master Detective", "Senior Detective", "Detective", "Rookie")[self.progress.hints_used]
            verdict = f"{rank} · +{self.progress.points} points"
        elif index == len(self.steps):
            prompt = (
                "All SQL checkpoints complete. Submit your accusation using the evidence you found."
                if self.steps else "Investigate the evidence, then submit your accusation."
            )
            verdict = ""
        else:
            prompt = f"SQL checkpoint {index + 1}/{len(self.steps)}\n{self.steps[index][0]}"
            verdict = "Complete the SQL checkpoints to unlock the accusation."
        self.checkpoint_label.configure(text=prompt)
        self.verdict.configure(text=verdict, style="Success.TLabel" if self.progress.points else "TLabel")
        ready = index == len(self.steps) and not self.progress.points
        self.submit_button.state(["!disabled" if ready else "disabled"])
        has_next = self.selector.current() + 1 < len(self.available_cases)
        self.next_button.state(["!disabled" if has_next else "disabled"])

    def resize_messages(self, event):
        self.checkpoint_label.configure(wraplength=max(1, event.width - 16))
        self.hint_label.configure(wraplength=max(1, event.width - 16))
        self.verdict.configure(wraplength=max(1, event.width - 38))

    def run_query(self, event=None, *, check_checkpoint=True):
        self.table.delete(*self.table.get_children())
        self.table["columns"] = ()
        try:
            sql = self.editor.get("1.0", "end-1c").strip()
            columns, rows, truncated = self.case.query(sql)
        except (sqlite3.Error, ValueError) as error:
            message = str(error)
            if message == "interrupted":
                message = "Query took too long. Try narrowing your search."
            self.query_status.configure(text=message, style="Error.TLabel")
            return "break"

        self.table["columns"] = tuple(range(len(columns)))
        for index, name in enumerate(columns):
            self.table.heading(index, text=name)
            width = 550 if name == "account" else 135
            self.table.column(index, width=width, stretch=False)
        for index, row in enumerate(rows):
            self.table.insert(
                "", "end", tags=("alternate",) if index % 2 else (),
                values=tuple("NULL" if value is None else str(value) for value in row),
            )
        status = f"Showing the first {ROW_LIMIT} rows." if truncated else f"Rows returned · {len(rows)}"
        style = "TLabel"
        if check_checkpoint and self.progress.checkpoint < len(self.steps):
            _, expected = self.steps[self.progress.checkpoint]
            if not truncated and Counter(rows) == Counter(expected):
                self.progress.checkpoint += 1
                self.progress.last_query = sql
                self.refresh_progress()
                status += "   •   Checkpoint complete"
                style = "Success.TLabel"
            else:
                status += "   •   Check the requested columns, column order, and filters."
        self.query_status.configure(text=status, style=style)
        return "break"

    def reveal_hint(self):
        hints = self.case.definition["hints"]
        self.hint_label.configure(text=hints[self.progress.hints_used])
        self.progress.hints_used += 1
        self.hint_button.configure(text=f"Reveal hint ({self.progress.hints_used}/{len(hints)})")
        if self.progress.hints_used == len(hints):
            self.hint_button.state(["disabled"])

    def submit(self, event=None):
        if self.submit_button.instate(["disabled"]):
            return "break"
        suspect, swipe, statement = (entry.get().strip() for entry in self.entries)
        if not suspect or not all(value.isascii() and value.isdecimal() and len(value) <= 18
                                  for value in (swipe, statement)):
            self.verdict.configure(text="Enter a suspect name and two numeric evidence IDs.")
        elif self.session.solve(self.case, self.difficulty.get(), suspect, int(swipe), int(statement)):
            title = self.case.definition["title"]
            self.refresh_cases()
            self.selector.set(title)
            self.refresh_progress()
            self.hint_button.state(["disabled"])
        else:
            self.verdict.configure(text="That evidence does not establish a contradiction for this suspect.")
        return "break"

    def close(self):
        self.case.db.close()
        self.root.destroy()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Investigate fictional cases with SQL.")
    parser.add_argument("--catalog-url", help="HTTPS URL of a JSON case catalog")
    args = parser.parse_args()
    try:
        import tkinter as tk
    except ModuleNotFoundError:
        raise SystemExit("Tkinter is required. See README.md for setup instructions.") from None

    cases = load_catalog()
    catalog_error = ""
    if args.catalog_url:
        try:
            remote = load_catalog(args.catalog_url)
            titles = {case["title"] for case in cases}
            cases.extend(
                dict(case, difficulty=BONUS_TRACK) for case in remote if case["title"] not in titles
            )
        except (OSError, ValueError, sqlite3.Error) as error:
            catalog_error = str(error)
            print(f"Could not load online case catalog: {catalog_error}")

    window = tk.Tk()
    DetectiveApp(window, cases, catalog_error)
    window.mainloop()
