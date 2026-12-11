"""Step P0: cut a parsed document's text into one piece per service visit, without a model.

A whole multi-visit document in one ``visits`` call fails three ways on a small local model: it stops after
the first visit, the text is cut at ``max_input_chars``, or the long answer outlives the per-call limit
(docs/implementation/vehicle-service-history-test-findings.md, problems A1-A4). Here the document's format
is found from its profile's signature labels (``detect_document``), and the profile's ``document`` layout
says where each visit starts (``split_visits``):

- **summary**: the document lists every visit in a summary table (BYD, MG). The values of its key column
  (the RO number) are looked up after the table; each one's first appearance starts that visit. The table's
  rows are also the visits the document is expected to hold (``Split.expected``).
- **patterns**: a line that matches one of the layout's ``visit_start`` expressions starts a visit (TATA
  "SH #" tables, ISUZU rows starting with a date, Mahindra "Repair Order No").
- **repeats**: no profile, or its layout found no start: the line that starts every visit is found in the
  text itself (``_repeat_starts``), so a new format needs no profile. Each line gets a shape (numbers, dates
  and IDs masked: "OEM Visit #12 | Service Order: SO-4412" -> "oem visit #9 | service order: x9"); a shape
  seen at least three times, a few lines apart, with a label word and a part that changes, is a candidate.
  A visit counter (1, 2, 3...) wins; otherwise an ID that differs every time. The page number and the rows of
  one table are not visit starts.
- **windows**: no start found; the text is cut into overlapping windows at line boundaries, so nothing is
  lost and a later merge removes the visits read twice.

``split_sections`` cuts each section ``doc.parse`` found (a run of alike pages: "honda 3 formats.pdf" holds
screenshots, a numbered report and a printed sheet) on its own, with its own format, and joins the pieces.

The text before the first visit is the header piece (vehicle details, summary). A visit that starts inside a
table gets that table's header row repeated, and a piece longer than ``max_chars`` is cut again (``part``).
Docling pads table cells with spaces (Volvo: 595K characters, 128K squeezed), so runs of spaces are squeezed
first (``squeeze``).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import pairwise
from typing import Any, Literal

from agent_hub.workflows.library.vehicle_service_history.columns import normalise_header
from agent_hub.workflows.library.vehicle_service_history.formats import (
    FormatMatch,
    FormatProfile,
    load_profiles,
    same_brand,
)

# TO RECONSIDER after more documents: document text holds far more than a header row, so a profile's
# signature scores lower than on a sheet (8 real PDFs: right profile at 0.45-1.00).
DOC_MATCH_THRESHOLD = 0.4
DOC_HINT_THRESHOLD = 0.25
DOC_MARGIN = 0.05  # the best profile must lead the next brand's by this much, unless the hint chose it
# About 5,000 tokens: with the prompt, schema and answer, one visit call fits a 32K-token context. Was 8,000
# for a 16K-token local model; small pieces cost a call each and a join (accuracy-speed plan R2).
MAX_PIECE_CHARS = 16000
# Table rows per piece. A visit's answer is about 70 tokens a line plus 150 (test findings P1, BYD run 3), and
# gpt-oss on vLLM writes about 20 tokens a second with 8 calls at once: 30 rows answer in about 2,500 tokens,
# about 130 s, inside the visits step's max_tokens (4,000) and the 300 s per-call limit. Was 14 for LM Studio
# at about 5 tokens a second.
MAX_PIECE_ROWS = 30
WINDOW_CHARS = 6000
WINDOW_OVERLAP = 400
MAX_BACKUP_LINES = 8  # label lines a visit's start may take with it from above (BYD "Service Type 9")

PieceKind = Literal["header", "visit", "window"]
Mode = Literal["summary", "patterns", "repeats", "windows"]
# TO RECONSIDER after more formats: what makes a repeated line a visit start (``_repeat_starts``).
REPEAT_MIN = 3  # occurrences
REPEAT_GAP = 4  # median lines between occurrences: less is the rows of one table
REPEAT_HEAD = 0.5  # at most this share of the text before the first visit
SHAPE_CHARS = 40

_SEPARATOR = re.compile(r"^\|[\s:|-]+\|$")
_PAGE = re.compile(r"^--- page (\d+)")
_SPACES = re.compile(r"[ \t]{2,}")
_DASHES = re.compile(r"-{3,}")
_KEY_CHARS = re.compile(r"[^A-Z0-9]")
_ANY_DATE = re.compile(r"\b\d{1,4}[-/.](?:\d{1,2}|[A-Za-z]{3,9})[-/.]\d{2,4}\b")
_TOKEN = re.compile(r"\b(?=[\w/-]*\d)\w+(?:[-/.,]\w+)*\b")  # a token with a digit: a number or an ID
_LABEL_WORD = re.compile(r"[a-z]{3,}")
_PAGE_LABEL = re.compile(r"(?i)^\W*page\s*\d|\bpage\s*\d+\s*(?:of|/)\s*\d")  # page numbering


@dataclass
class Piece:
    kind: PieceKind
    n: int  # 0 for the header; visits and windows count from 1
    text: str
    pages: list[int] = field(default_factory=list)
    key: str | None = None  # the summary key (RO number) that started the visit
    part: int = 1  # > 1: a continuation of an over-long visit
    first_line: int = 0  # 1-based line in the squeezed text, for review notes
    facts: dict[str, str] = field(default_factory=dict)  # step P4: the summary row's values (first part only)


@dataclass
class Split:
    profile: str | None
    mode: Mode
    pieces: list[Piece]
    expected: list[str] = field(default_factory=list)  # summary keys, in the summary's order
    missing: list[str] = field(default_factory=list)  # summary keys never found after the summary
    chars: int = 0  # squeezed length
    # Why it was cut this way (each start found, kept or dropped): returned only on a debug run.
    trace: dict[str, Any] = field(default_factory=dict)
    sections: list[dict[str, Any]] = field(default_factory=list)  # split_sections: how each section was cut

    @property
    def visits(self) -> int:
        return sum(1 for p in self.pieces if p.kind == "visit" and p.part == 1)


def squeeze(text: str) -> str:
    """Docling's Markdown with table padding removed: runs of spaces and of dashes become one or three."""
    out = []
    for line in text.splitlines():
        line = _SPACES.sub(" ", line.rstrip())
        if line.startswith("|"):
            line = _DASHES.sub("---", line)
        out.append(line)
    return "\n".join(out)


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _key(text: str) -> str:
    return _KEY_CHARS.sub("", text.upper())


def _looks_like_key(value: str) -> bool:
    key = _key(value)
    return len(key) >= 5 and any(c.isdigit() for c in key)


# --- format detection --------------------------------------------------------------------------------------


def detect_document(
    text: str, profiles: Sequence[FormatProfile] | None = None, hint: str | None = None
) -> FormatMatch:
    """Score document text against every profile: the share of its signature labels found as whole words.

    The best profile wins at ``DOC_MATCH_THRESHOLD`` when it leads the next brand by ``DOC_MARGIN``; a hinted
    brand's best profile wins from ``DOC_HINT_THRESHOLD``. Otherwise the format is unknown.
    """
    words = f" {normalise_header(text)} "
    hint = (hint or "").strip() or None
    scored: list[tuple[float, bool, FormatProfile]] = []
    for profile in load_profiles() if profiles is None else profiles:
        labels = {normalise_header(s) for s in profile.signature}
        hits = sum(1 for label in labels if f" {label} " in words)
        hinted = hint is not None and same_brand(hint, profile.brand)
        scored.append((round(hits / len(labels), 2), hinted, profile))
    scored.sort(key=lambda s: (-s[0], not s[1], s[2].id))
    view = lambda s: {"profile": s[2].id, "brand": s[2].brand, "score": s[0]}  # noqa: E731
    hinted_best = next((s for s in scored if s[1]), None)
    chosen = None
    if hinted_best is not None and hinted_best[0] >= DOC_HINT_THRESHOLD:
        chosen = hinted_best
    elif scored and scored[0][0] >= DOC_MATCH_THRESHOLD:
        rival = next((s[0] for s in scored[1:] if not same_brand(s[2].brand, scored[0][2].brand)), 0.0)
        if scored[0][0] - rival >= DOC_MARGIN:
            chosen = scored[0]
    candidates = [view(s) for s in scored[:3] if s[0] > 0]
    hinted_view = view(hinted_best) if hinted_best else None
    if chosen is None:
        return FormatMatch(None, None, scored[0][0] if scored else 0.0, candidates, hint, None, hinted_view)
    matched = chosen[1] if hint is not None else None
    return FormatMatch(chosen[2].id, chosen[2].brand, chosen[0], candidates, hint, matched, hinted_view)


# --- splitting ---------------------------------------------------------------------------------------------


@dataclass
class _Block:
    """A run of Markdown table lines: ``start``/``end`` (exclusive) and the header row, if it has one."""

    start: int
    end: int
    header: int | None  # index of the header row (followed by a separator)


def _blocks(lines: Sequence[str]) -> tuple[list[_Block], list[int | None]]:
    blocks: list[_Block] = []
    owner: list[int | None] = [None] * len(lines)
    i = 0
    while i < len(lines):
        if not lines[i].startswith("|"):
            i += 1
            continue
        j = i
        while j < len(lines) and lines[j].startswith("|"):
            owner[j] = len(blocks)
            j += 1
        header = i if j - i >= 2 and _SEPARATOR.match(lines[i + 1]) else None
        blocks.append(_Block(i, j, header))
        i = j
    return blocks, owner


def _pair_label(line: str) -> str | None:
    """The label of a two-cell "label | value" row, else None. A label holds no digit: "| X0000002 | oil |" is
    a data row keyed by its RO."""
    cells = _cells(line)
    if len(cells) != 2 or not all(cells) or _SEPARATOR.match(line) or any(c.isdigit() for c in cells[0]):
        return None
    return cells[0].casefold()


def _blank_row(line: str) -> bool:
    return bool(_SEPARATOR.match(line)) or not any(_cells(line))


def _is_label(cell: str, labels: set[str]) -> bool:
    return any(cell == label or cell.endswith(f" {label}") for label in labels)


_DATE = re.compile(r"^\d{1,2}[-/.](?:\d{1,2}|[A-Za-z]{3})[-/.]\d{2,4}\b|^\d{4}-\d{2}-\d{2}\b")
_KM = re.compile(r"^\d[\d,]*(?:\.\d+)?(?: ?kms?)?$", re.I)


def _fact(name: str, cell: str) -> str | None:
    """Step P4: a summary cell's value for a visit field, or None when it does not have the field's shape
    (Docling sometimes merges two cells, which shifts the columns of a row)."""
    cell = cell.strip()
    if name in ("service_date", "delivery_date"):
        return m.group(0) if (m := _DATE.match(cell)) else None
    if name == "odometer_reading":
        return re.sub(r"[^\d.]", "", cell) if _KM.match(cell) else None
    return cell if re.search(r"[A-Za-z]{2}", cell) and len(cell) <= 100 else None


def _row_facts(
    head: Sequence[str], cells: Sequence[str], columns_of: Mapping[str, set[str]]
) -> dict[str, str]:
    """Step P4: the values of one table row for the visit fields whose column ``head`` (normalised header
    cells) names; none when the row's cell count differs from the header's (merged cells shift columns)."""
    if len(cells) != len(head):
        return {}
    found: dict[str, str] = {}
    for name, named in columns_of.items():
        values = [v for i, h in enumerate(head) if _is_label(h, named) and (v := _fact(name, cells[i]))]
        if values:
            # The workshop's category words join every column named (Citroën: "BP / Insurance Claim").
            found[name] = " / ".join(dict.fromkeys(values)) if name == "workshop_service_type" else values[0]
    return found


def _visit_facts(body: Sequence[str], fields: Mapping[str, Sequence[str]]) -> dict[str, str]:
    """Step P4: ``visit_fields`` from the table a visit starts with (its header, then its first row)."""
    columns_of = {name: {normalise_header(label) for label in named} for name, named in fields.items()}
    rows = [line for line in body[:6] if line.startswith("|")]
    if not columns_of or len(rows) < 3 or not _SEPARATOR.match(rows[1]):
        return {}
    return _row_facts([normalise_header(c) for c in _cells(rows[0])], _cells(rows[2]), columns_of)


def _summary(
    lines: Sequence[str],
    blocks: Sequence[_Block],
    labels: Sequence[str],
    also: Sequence[str],
    fields: Mapping[str, Sequence[str]] | None = None,
) -> tuple[list[str], int, dict[str, dict[str, str]]] | None:
    """The summary's keys, the line after its last table and (step P4) each key's ``fields`` values;
    None without a summary.

    Every table whose header has a ``labels`` column and every ``also`` column belongs to the summary (MG's
    runs on to the next page as a second table).
    """
    wanted = {normalise_header(label) for label in labels}
    others = [{normalise_header(label)} for label in also]
    columns_of = {
        name: {normalise_header(label) for label in named} for name, named in (fields or {}).items()
    }
    keys: list[str] = []
    facts: dict[str, dict[str, str]] = {}
    end = 0
    head: list[str] = []
    column: int | None = None
    for block in blocks:
        if block.header is None:
            continue
        first = _cells(lines[block.header])
        rows = lines[block.header + 2 : block.end]
        if (
            column is not None
            and len(first) == len(head)
            and column < len(first)
            and _looks_like_key(first[column])
        ):
            # The summary runs on to the next page as a table without its header: Docling takes the
            # first row for one (Citroën: 9 of 13 ROs were on page 2).
            rows = [lines[block.header], *rows]
        else:
            head = [normalise_header(c) for c in first]
            column = next((i for i, h in enumerate(head) if _is_label(h, wanted)), None)
            if column is None or not all(any(_is_label(h, o) for h in head) for o in others):
                column = None
                continue
        assert column is not None
        for row in rows:
            cells = _cells(row)
            if column < len(cells) and _looks_like_key(cells[column]):
                keys.append(cells[column])
                found = facts.setdefault(_key(cells[column]), {})
                for name, value in _row_facts(head, cells, columns_of).items():
                    found.setdefault(name, value)
        end = block.end
    keys = list({_key(k): k for k in keys}.values())
    return (keys, end, facts) if len(keys) >= 2 else None


def _summary_starts(
    lines: Sequence[str], keys: Sequence[str], after: int
) -> tuple[list[tuple[int, str]], list[str]]:
    flat = [_key(line) for line in lines]
    starts: list[tuple[int, str]] = []
    missing: list[str] = []
    for key in keys:
        k = _key(key)
        at = next((i for i in range(after, len(lines)) if k in flat[i]), None)
        if at is None:
            missing.append(key)
        else:
            starts.append((at, key))
    starts.sort()
    return starts, missing


def _pattern_starts(lines: Sequence[str], patterns: Sequence[str]) -> list[tuple[int, str | None]]:
    """Lines matching a pattern. A pattern's ``key`` group (the RO number) names the visit: a key seen
    before is the same visit printed again (Volvo repeats the RO row on the next page)."""
    compiled = [re.compile(p, re.IGNORECASE) for p in patterns]
    starts: list[tuple[int, str | None]] = []
    seen: set[str] = set()
    for i, line in enumerate(lines):
        match = next((m for p in compiled if (m := p.search(line))), None)
        if match is None:
            continue
        key = match.groupdict().get("key")
        if key:
            if _key(key) in seen:
                continue
            seen.add(_key(key))
        starts.append((i, key))
    return starts


def _shape(line: str) -> tuple[str, list[str]]:
    """The line with what changes masked (dates "9/9/9", numbers "9", IDs "x9"), cut at ``SHAPE_CHARS``,
    and the numbers and IDs it masked."""
    values: list[str] = []

    def mask(m: re.Match[str]) -> str:
        values.append(m[0])
        return "9" if re.fullmatch(r"[\d,.]+", m[0]) else "x9"

    shape = _TOKEN.sub(mask, _ANY_DATE.sub("9/9/9", line.strip()))
    return _SPACES.sub(" ", shape.lower())[:SHAPE_CHARS], values


def _counter(values: Sequence[Sequence[str]]) -> bool:
    """A value position that counts up by one (Visit 1, 2, 3...). Page numbering lines never get here."""
    for j in range(min(map(len, values))):
        column = [v[j] for v in values]
        if not all(c.isdigit() for c in column):
            continue
        numbers = [int(c) for c in column]
        steps = sum(b == a + 1 for a, b in pairwise(numbers))
        if steps >= 0.8 * (len(numbers) - 1):
            return True
    return False


def _distinct(values: Sequence[Sequence[str]]) -> bool:
    """A value position holding an ID (letters and digits, or five digits or more) that differs every time."""
    for j in range(min(map(len, values))):
        column = [_key(v[j]) for v in values]
        ids = all(_looks_like_key(c) or (c.isdigit() and len(c) >= 5) for c in column)
        if ids and len(set(column)) >= 0.9 * len(column):
            return True
    return False


def _repeat_starts(
    lines: Sequence[str], owner: Sequence[int | None]
) -> tuple[list[tuple[int, str | None]], dict[str, Any]]:
    """Visit starts found from the text alone: the lines of one repeated shape (module docstring), and why."""
    seen: dict[str, list[int]] = {}
    values: dict[int, list[str]] = {}
    for i, line in enumerate(lines):
        if not line.strip() or _SEPARATOR.match(line) or _PAGE.match(line) or _PAGE_LABEL.match(line):
            continue
        shape, found = _shape(line)
        if found and _LABEL_WORD.search(re.sub(r"x9", "", shape)):
            seen.setdefault(shape, []).append(i)
            values[i] = found
    total = sum(len(line) + 1 for line in lines) or 1
    best: tuple[tuple[int, int, int], str, list[int]] | None = None
    candidates = 0
    for shape, at in seen.items():
        if len(at) < REPEAT_MIN:
            continue
        gaps = sorted(b - a for a, b in pairwise(at))
        one_table = owner[at[0]] is not None and all(owner[i] == owner[at[0]] for i in at)
        head = sum(len(line) + 1 for line in lines[: at[0]])
        if gaps[len(gaps) // 2] < REPEAT_GAP or one_table or head > REPEAT_HEAD * total:
            continue
        masked = [values[i] for i in at]
        rank = 2 if _counter(masked) else 1 if _distinct(masked) else 0
        if not rank:
            continue
        candidates += 1
        # A counter first; then the shape seen first (a visit's first line comes before its other labels).
        score = (rank, -at[0], len(at))
        if best is None or score > best[0]:
            best = (score, shape, at)
    if best is None:
        return [], {"candidates": candidates}
    return [(i, None) for i in best[2]], {
        "candidates": candidates,
        "shape": best[1],
        "found": len(best[2]),
        "by": "counter" if best[0][0] == 2 else "distinct id",
    }


def _back_up(
    lines: Sequence[str],
    at: int,
    floor: int,
    blocks: Sequence[_Block],
    owner: Sequence[int | None],
    labels: bool,
) -> int:
    """Move a visit's start up over what belongs to it: its own table's header rows, then label lines.

    A start inside a table whose earlier rows hold data stays where it is (that table's header is repeated
    in the piece instead). With ``labels`` (a summary key found mid-header: BYD prints the date and labels
    above the RO number) also short lines without a comma or a table, at most ``MAX_BACKUP_LINES`` of them,
    so the previous visit's last lines stay with it. A pattern marks a visit's first line, so it takes none.
    """
    block_no = owner[at]
    if block_no is not None:
        block = blocks[block_no]
        # C1 (accuracy-speed plan R3): "label | value" rows above the start in its own table are the visit's
        # too (Kia prints the RO date above the RO number), unless one repeats the start's label (then the
        # table holds the visits before it).
        own = _pair_label(lines[at])
        if not all(
            _blank_row(lines[i]) or i == block.header or (own and _pair_label(lines[i]) not in (None, own))
            for i in range(block.start, at)
        ):
            return at
        at = block.start
    taken = 0
    while labels and at - 1 >= floor and taken < MAX_BACKUP_LINES:
        line = lines[at - 1]
        if line.startswith("|") or "," in line or len(line) > 120:
            break
        at -= 1
        if line.strip():
            taken += 1
    while at < len(lines) and not lines[at].strip():  # no leading blank lines
        at += 1
    return at


def _pages(lines: Sequence[str], start: int, end: int, page_at: Sequence[int]) -> list[int]:
    return sorted({page_at[i] for i in range(start, end) if page_at[i]})


def _short_lines(lines: Sequence[str], limit: int) -> list[str]:
    """Lines of at most ``limit`` characters: a longer one (Docling merges a whole page into one table row)
    is broken at its cell boundaries, and a single over-long cell at ``limit``. Nothing is dropped."""
    out: list[str] = []
    for line in lines:
        if len(line) <= limit:
            out.append(line)
            continue
        current = ""
        for cell in line.split("|"):
            piece = cell if not current else f"{current}|{cell}"
            if len(piece) <= limit:
                current = piece
                continue
            if current:
                out.append(current)
            while len(cell) > limit:
                out.append(cell[:limit])
                cell = cell[limit:]
            current = cell
        if current:
            out.append(current)
    return out


def _row(line: str) -> bool:
    """A table row that is not a separator: roughly one labour or part line of the answer."""
    return line.startswith("|") and not _SEPARATOR.match(line)


def _cut(text: str, max_chars: int, prefix: str, max_rows: int = MAX_PIECE_ROWS) -> list[str]:
    """``text`` in parts of at most ``max_chars`` and ``max_rows`` table rows, at line boundaries; parts
    after the first get ``prefix`` (the table's header rows, not counted)."""
    lines = text.split("\n")
    if len(text) <= max_chars and sum(map(_row, lines)) <= max_rows:
        return [text]
    parts: list[str] = []
    current: list[str] = []
    size = rows = 0
    room = max(max_chars - len(prefix) - 1, max_chars // 2)
    for line in _short_lines(lines, room):
        row = _row(line)
        only_prefix = bool(prefix) and current == [prefix]
        if current and not only_prefix and (size + len(line) + 1 > max_chars or (row and rows >= max_rows)):
            parts.append("\n".join(current))
            current, size = ([prefix] if prefix else []), (len(prefix) + 1 if prefix else 0)
            rows = 0
        current.append(line)
        size += len(line) + 1
        rows += row
    if current:
        parts.append("\n".join(current))
    return parts


def _windows(lines: Sequence[str], page_at: Sequence[int]) -> list[Piece]:
    """Overlapping windows of at most ``WINDOW_CHARS`` at line boundaries (no format or no visit found)."""
    pieces: list[Piece] = []
    i = 0
    while i < len(lines):
        j, size = i, 0
        while j < len(lines) and size + len(lines[j]) + 1 <= WINDOW_CHARS:
            size += len(lines[j]) + 1
            j += 1
        if j == i:  # one line longer than a window: it gets windows of its own
            for chunk in _short_lines([lines[i]], WINDOW_CHARS):
                pieces.append(
                    Piece(
                        "window", len(pieces) + 1, chunk, _pages(lines, i, i + 1, page_at), first_line=i + 1
                    )
                )
            i += 1
            continue
        pieces.append(
            Piece(
                "window",
                len(pieces) + 1,
                "\n".join(lines[i:j]),
                _pages(lines, i, j, page_at),
                first_line=i + 1,
            )
        )
        if j >= len(lines):
            break
        back, size = j, 0  # overlap: the next window repeats the last lines of this one
        while back - 1 > i and size + len(lines[back - 1]) < WINDOW_OVERLAP:
            back -= 1
            size += len(lines[back]) + 1
        i = back
    return pieces


def split_visits(markdown: str, profile: FormatProfile | None, *, max_chars: int = MAX_PIECE_CHARS) -> Split:
    """Cut ``markdown`` (``doc.parse`` output, vision pages already in place) into a header and visits."""
    text = squeeze(markdown)
    lines = text.split("\n")
    page_at: list[int] = []
    page = 0
    for line in lines:
        if m := _PAGE.match(line):
            page = int(m.group(1))
        page_at.append(page)
    blocks, owner = _blocks(lines)
    layout = profile.document if profile is not None else None
    profile_id = profile.id if profile is not None else None

    starts: list[tuple[int, str | None]] = []
    expected: list[str] = []
    missing: list[str] = []
    facts: dict[str, dict[str, str]] = {}
    mode: Mode = "windows"
    trace: dict[str, Any] = {
        "lines": len(lines),
        "layout": {
            "summary_key": list(layout.summary_key) if layout else [],
            "visit_start": list(layout.visit_start) if layout else [],
        },
    }
    if (
        layout is not None
        and layout.summary_key
        and (found := _summary(lines, blocks, layout.summary_key, layout.summary_with, layout.summary_fields))
    ):
        expected, after, facts = found
        keyed, missing = _summary_starts(lines, expected, after)
        starts = [(i, k) for i, k in keyed]
        mode = "summary"
        trace["summary"] = {"expected": len(expected), "found": len(starts), "missing": missing}
    elif layout is not None and layout.summary_key:
        trace["summary"] = "no summary table with those columns"
    if not starts and layout is not None and layout.visit_start:
        starts = _pattern_starts(lines, layout.visit_start)
        mode = "patterns"
        trace["patterns"] = {"matched_lines": len(starts)}
    if not starts:
        starts, trace["repeats"] = _repeat_starts(lines, owner)
        mode = "repeats"
    if not starts:
        windows = _windows(lines, page_at)
        trace["mode"] = "windows"
        trace["why"] = "no repeated visit start" + (
            ", no profile" if layout is None else ", nor one from the profile's layout"
        )
        trace["pieces"] = [_piece_view(w) for w in windows]
        return Split(profile_id, "windows", windows, chars=len(text), trace=trace)

    cuts: list[tuple[int, str | None, int]] = []  # (cut line, key, the line that matched)
    floor = 0
    seen: list[dict[str, Any]] = []
    for at, key in starts:
        cut = max(_back_up(lines, at, floor, blocks, owner, mode == "summary"), floor)
        view = {"line": at + 1, "page": page_at[at], "text": lines[at][:120], "key": key, "cut_at": cut + 1}
        seen.append(view)
        if cuts and cut <= cuts[-1][0]:
            view["dropped"] = "inside the previous visit's lines"
            continue  # two starts in one visit's lines (a pattern matching twice): keep the first
        cuts.append((cut, key, at))
        floor = at + 1
    trace["mode"] = mode
    trace["starts"] = seen

    pieces: list[Piece] = []
    first = cuts[0][0]
    if first > 0:
        head = "\n".join(lines[:first]).strip()
        if head:
            pieces.append(Piece("header", 0, head, _pages(lines, 0, first, page_at), first_line=1))
    for n, (cut, key, _at) in enumerate(cuts, 1):
        end = cuts[n][0] if n < len(cuts) else len(lines)
        body = lines[cut:end]
        block_no = owner[cut]
        header = ""  # the columns of the table the visit starts in: repeated in a mid-table start and parts
        if block_no is not None and (h := blocks[block_no].header) is not None and h <= cut:
            header = f"{lines[h]}\n{lines[h + 1]}"
            if h < cut:
                body = [lines[h], lines[h + 1], *body]
        pages = _pages(lines, cut, end, page_at)
        known = facts.get(_key(key)) if key else None
        if layout is not None and layout.visit_fields:
            known = {**_visit_facts(body, layout.visit_fields), **(known or {})}
        for part, chunk in enumerate(_cut("\n".join(body).strip(), max_chars, header), 1):
            pieces.append(
                Piece("visit", n, chunk, pages, key, part, cut + 1, dict(known or {}) if part == 1 else {})
            )
    trace["pieces"] = [_piece_view(p) for p in pieces]
    return Split(profile_id, mode, pieces, expected, missing, len(text), trace)


def _piece_view(piece: Piece) -> dict[str, Any]:
    return {
        "kind": piece.kind,
        "n": piece.n,
        "part": piece.part,
        "pages": piece.pages,
        "first_line": piece.first_line,
        "chars": len(piece.text),
        "starts_with": piece.text.lstrip().split("\n", 1)[0][:120],
        "facts": sorted(piece.facts),
    }


def split_sections(
    text: str,
    sections: Sequence[Mapping[str, Any]],
    profiles: Sequence[FormatProfile],
    hint: str | None = None,
    *,
    max_chars: int = MAX_PIECE_CHARS,
) -> tuple[Split, FormatMatch]:
    """Cut each of ``doc.parse``'s sections (``first``/``last`` page) with its own format, and join them: one
    header, the main section's (the one with the most visits), visits and windows numbered across the
    document; another section's header goes in as a window, so nothing is lost. The format and mode are the
    main section's. With fewer than two sections (or no page markers), the whole text is cut as one.

    TO RECONSIDER: one upload can hold several vehicles ("honda 3 formats.pdf": a different VIN and
    registration per section); the vehicle step still reads one header."""
    by_id = {p.id: p for p in profiles}
    lines = text.split("\n")
    parts: list[tuple[Mapping[str, Any], FormatMatch, Split, int]] = []
    if len(sections) >= 2 and any(_PAGE.match(line) for line in lines):
        page_at: list[int] = []
        page = 0
        for line in lines:
            if m := _PAGE.match(line):
                page = int(m.group(1))
            page_at.append(page)
        for k, section in enumerate(sections):
            first, last = int(section.get("first") or 0), int(section.get("last") or 0)
            inside = [i for i, p in enumerate(page_at) if first <= p <= last or (k == 0 and p == 0)]
            if not inside or not "\n".join(lines[i] for i in inside).strip():
                continue
            part_text = "\n".join(lines[i] for i in inside)
            match = detect_document(part_text, profiles, hint)
            split = split_visits(part_text, by_id.get(match.profile or ""), max_chars=max_chars)
            parts.append((section, match, split, inside[0]))
    if not parts:
        match = detect_document(text, profiles, hint)
        split = split_visits(text, by_id.get(match.profile or ""), max_chars=max_chars)
        split.sections = [_section_view(s, match, split) for s in sections[:1]]
        return split, match

    pieces: list[Piece] = []
    visits = windows = 0
    main_k = max(range(len(parts)), key=lambda k: parts[k][2].visits)  # max keeps the first of a tie
    for k, (_section, _match, split, offset) in enumerate(parts):
        for piece in split.pieces:
            at = piece.first_line + offset if piece.first_line else 0
            if piece.kind == "visit":
                pieces.append(replace(piece, n=visits + piece.n, first_line=at))
            elif piece.kind == "window" or k != main_k:
                windows += 1
                pieces.append(replace(piece, kind="window", n=windows, first_line=at))
            else:
                pieces.append(replace(piece, first_line=at))
        visits += max((p.n for p in split.pieces if p.kind == "visit"), default=0)
    _section, match, main, _offset = parts[main_k]
    return (
        Split(
            main.profile,
            main.mode,
            pieces,
            [k for _s, _m, s, _o in parts for k in s.expected],
            [k for _s, _m, s, _o in parts for k in s.missing],
            sum(s.chars for _s, _m, s, _o in parts),
            {"sections": [{**_section_view(sec, m, s), **s.trace} for sec, m, s, _o in parts]},
            [_section_view(sec, m, s) for sec, m, s, _o in parts],
        ),
        match,
    )


def _section_view(section: Mapping[str, Any], match: FormatMatch, split: Split) -> dict[str, Any]:
    return {
        "first": section.get("first"),
        "last": section.get("last"),
        "form": section.get("form"),
        "profile": match.profile,
        "score": match.score,
        "mode": split.mode,
        "visits": split.visits,
    }


# --- one vehicle per file -----------------------------------------------------------------------------------

_VIN = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")
_VIN_YEAR = set("ABCDEFGHJKLMNPRSTVWXY123456789")  # the model-year character (10th): never 0, I, O, Q, U, Z
_STATES = frozenset(
    re.findall(r"\w\w", "ANAPARASBRCHCGDDDLDNGAGJHRHPJKJHKAKLLALDMPMHMNMLMZNLODORPYPBRJSKTNTSTRUPUKUAWB")
)
_REGISTRATION = re.compile(
    r"(?i)\b(?:reg(?:istration|n)?|vehicle|veh)\.?\s*(?:no|number|num|#)?\.?\s*[:\-]?\s*"
    r"([A-Z]{2}[ -]?\d{1,2}[ -]?[A-Z]{0,3}[ -]?\d{4})\b"
)


def _near(a: str, b: str, most: int) -> bool:
    return len(a) == len(b) and sum(x != y for x, y in zip(a, b, strict=True)) <= most


def _distinct_ids(found: Sequence[str], most: int) -> list[str]:
    """``found`` without OCR variants of one value (at most ``most`` characters differ), most seen first."""
    out: list[str] = []
    for value, _n in Counter(found).most_common():
        if not any(_near(value, kept, most) for kept in out):
            out.append(value)
    return out


def vehicle_ids(text: str) -> tuple[list[str], list[str]]:
    """The VINs and registration numbers a document prints, one per vehicle.

    A VIN must look like one: two letters in its maker code, a model-year character, a numeric serial (the
    last five), so part numbers of 17 characters are not VINs. A registration counts only after its label
    ("Registration No", "Vehicle No") and with an Indian state code. Values one or two characters apart are
    one value read twice (OCR: "SALVA2AD5..." / "SALVAZAD5...").
    """
    vins = [
        v
        for v in _VIN.findall(text)
        if v[0] != "0" and sum(c.isalpha() for c in v[:3]) >= 2 and v[9] in _VIN_YEAR and v[-5:].isdigit()
    ]
    registrations = [
        r for r in (re.sub(r"[ -]", "", m).upper() for m in _REGISTRATION.findall(text)) if r[:2] in _STATES
    ]
    return _distinct_ids(vins, 2), _distinct_ids(registrations, 1)
