"""The text of course files already read, kept so that search can look inside them.

read_course_file stores the text of every page it extracts; search_course_materials scans it.
There is no full-text index. Only the files read are here, and even 25 million characters
(10,000 pages) take a plain substring scan about 0.2-0.3 s, most of it reading the rows; and
substrings match two-character Chinese words that FTS5's trigram tokenizer misses. An index
would pay off at hundreds of MB, or for bm25 ranking.

By default the text lives in memory and is gone when the server stops. MOODLE_MCP_TEXT_STORE
selects where it goes instead: ``off`` keeps nothing, ``disk`` a SQLite file beside the token
file, and any other value is taken as the path of that file.
"""

from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import threading
import time

from .logger import logger
from .moodle import DEFAULT_TOKEN_FILE, TOKEN_FILE_ENV
from .utils import getenv

TEXT_STORE_ENV = "MOODLE_MCP_TEXT_STORE"
# Characters of original text kept in all (each is kept twice, as read and normalized); the
# files stored longest ago go first. Memory gets less than a file on disk.
MAX_CHARS_MEMORY = 10_000_000
MAX_CHARS_DISK = 30_000_000
# Characters kept of one file, so that one huge text file cannot push every other file out.
MAX_FILE_CHARS = 1_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    owner TEXT NOT NULL, url TEXT NOT NULL, page INTEGER NOT NULL,
    filesize INTEGER NOT NULL, timemodified INTEGER NOT NULL,
    courseid INTEGER NOT NULL, moduleid INTEGER NOT NULL, kind TEXT NOT NULL,
    stored REAL NOT NULL, chars INTEGER NOT NULL, -- before the texts, so sums need not read them
    text TEXT NOT NULL, norm TEXT NOT NULL,
    PRIMARY KEY (owner, url, page)
);
CREATE INDEX IF NOT EXISTS pages_course ON pages (owner, courseid);
"""


@dataclass
class Page:
    url: str
    page: int
    filesize: int
    timemodified: int
    moduleid: int
    kind: str
    norm: str


_lock = threading.Lock()
_db: tuple[str, sqlite3.Connection] | None = None


def _target() -> str | None:
    """Where the text goes: ":memory:", a file path, or None when nothing is kept."""
    raw = (getenv(TEXT_STORE_ENV) or "").strip()
    if raw.lower() in {"", "memory"}:
        return ":memory:"
    if raw.lower() in {"0", "off", "false", "no"}:
        return None
    if raw.lower() in {"1", "on", "true", "yes", "disk"}:
        token_file = Path(getenv(TOKEN_FILE_ENV) or DEFAULT_TOKEN_FILE).expanduser()
        return str(token_file.with_name("texts.sqlite3"))
    return str(Path(raw).expanduser())


def enabled() -> bool:
    return _target() is not None


def persistent() -> bool:
    return _target() not in {None, ":memory:"}


def _connection() -> sqlite3.Connection | None:
    """The open database for the current setting; call with _lock held."""
    global _db
    target = _target()
    if _db and _db[0] == target:
        return _db[1]
    if _db:
        _db[1].close()
        _db = None
    if target is None:
        return None
    if target != ":memory:":
        path = Path(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Course materials are the student's to keep private: only they may read the file.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        os.chmod(path, 0o600)
    connection = sqlite3.connect(target, check_same_thread=False)
    connection.executescript(SCHEMA)
    _db = (target, connection)
    return connection


def remember(owner: str, courseid: int, moduleid: int, url: str, filesize: int, timemodified: int,
             kind: str, pages: dict[int, tuple[str, str]]) -> None:
    """Keep the text of some pages of a file: {page: (text, normalized text)}.

    Pages of an older version of the file (another size or modification time) are dropped.
    """
    pages = {page: texts for page, texts in pages.items() if texts[0].strip()}
    if not pages:
        return
    with _lock:
        db = _connection()
        if db is None:
            return
        now = time.time()
        with db:
            db.execute("DELETE FROM pages WHERE owner = ? AND url = ? AND (filesize != ? OR timemodified != ?)",
                       (owner, url, filesize, timemodified))
            db.executemany(
                "INSERT OR REPLACE INTO pages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(owner, url, page, filesize, timemodified, courseid, moduleid, kind, now, len(text), text, norm)
                 for page, (text, norm) in pages.items()])
            _trim(db)


def _trim(db: sqlite3.Connection) -> None:
    """Drop whole files, the ones stored longest ago first, until the text fits in its budget."""
    budget = MAX_CHARS_DISK if persistent() else MAX_CHARS_MEMORY
    total = db.execute("SELECT COALESCE(SUM(chars), 0) FROM pages").fetchone()[0]
    if total <= budget:
        return
    files = db.execute("SELECT owner, url, SUM(chars) FROM pages GROUP BY owner, url "
                       "ORDER BY MAX(stored)").fetchall()
    for owner, url, size in files[:-1]:  # never the file just stored
        db.execute("DELETE FROM pages WHERE owner = ? AND url = ?", (owner, url))
        total -= size
        if total <= budget:
            break
    logger.info("Trimmed the stored file text to fit its budget")


def courses(owner: str) -> set[int]:
    """The courses some of whose files' text is stored."""
    with _lock:
        db = _connection()
        if db is None:
            return set()
        return {row[0] for row in db.execute("SELECT DISTINCT courseid FROM pages WHERE owner = ?", (owner,))}


def pages(owner: str, courseid: int) -> list[Page]:
    """The stored pages of a course's files, in file and page order, with their normalized text."""
    with _lock:
        db = _connection()
        if db is None:
            return []
        rows = db.execute("SELECT url, page, filesize, timemodified, moduleid, kind, norm FROM pages "
                          "WHERE owner = ? AND courseid = ? ORDER BY url, page", (owner, courseid)).fetchall()
    return [Page(*row) for row in rows]


def text(owner: str, url: str, page: int) -> str:
    """A stored page's text as it was read."""
    with _lock:
        db = _connection()
        row = db.execute("SELECT text FROM pages WHERE owner = ? AND url = ? AND page = ?",
                         (owner, url, page)).fetchone() if db is not None else None
    return row[0] if row else ""


def clear() -> None:
    """Drop every stored text."""
    with _lock:
        db = _connection()
        if db is not None:
            with db:
                db.execute("DELETE FROM pages")
