"""Durable, local checkpoints for a single source, audio track and language."""
from contextlib import contextmanager, closing
from hashlib import sha256
import json
import os
import re
from pathlib import Path
import sqlite3

from timing import Cue


def project_path(source, language, track):
    stat = source.stat()
    digest = sha256()
    # Bound fingerprint I/O even for multi-gigabyte movies.
    digest.update(json.dumps([os.path.normcase(str(source)), stat.st_size, stat.st_mtime_ns,
                              language, track, "1.3-pipeline-1"]).encode())
    with source.open("rb") as handle:
        for offset in sorted({0, max(0, (stat.st_size - 65536) // 2), max(0, stat.st_size - 65536)}):
            handle.seek(offset)
            digest.update(handle.read(65536))
    default = (Path(os.environ.get("LOCALAPPDATA", Path.home())) / "TingyiStudio" if os.name == "nt"
               else Path.home() / "Library/Application Support/听译字幕")
    return Path(os.environ.get("TINGYI_PROJECTS_DIR", default / "Projects")) / digest.hexdigest()


class Busy(ValueError):
    pass


@contextmanager
def exclusive(folder):
    folder.mkdir(parents=True, exist_ok=True)
    # A separate SQLite write lock survives thread races and releases on process death.
    with closing(sqlite3.connect(folder / "busy.sqlite3", timeout=0)) as guard:
        try:
            guard.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise Busy("这部影片正在处理，请稍后再保存或导出。") from exc
        yield


class Project:
    def __init__(self, folder):
        self.folder = folder
        self.pcm = folder / "speech.pcm"
        self.db = sqlite3.connect(folder / "project.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chunks (idx INTEGER PRIMARY KEY, result TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS lines (
                id INTEGER PRIMARY KEY, start REAL, end REAL, source TEXT, chinese TEXT,
                acoustic TEXT DEFAULT '', alternative TEXT DEFAULT '', risk TEXT DEFAULT '',
                align_pending INTEGER DEFAULT 0, confirmed INTEGER DEFAULT 0, manual INTEGER DEFAULT 0,
                revision INTEGER DEFAULT 0);
        """)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return default if row is None else json.loads(row[0])

    def put(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))

    def save(self, key, value):
        with self.db:
            self.put(key, value)

    def chunk(self, idx):
        row = self.db.execute("SELECT result FROM chunks WHERE idx=?", (idx,)).fetchone()
        return None if row is None else json.loads(row[0])

    def checkpoint(self, idx, entries):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO chunks VALUES (?,?)",
                            (idx, json.dumps(entries, ensure_ascii=False)))

    def init_lines(self, cues):
        with self.db:
            self.db.executemany("INSERT INTO lines(start,end,source,chinese,acoustic,alternative) "
                                "VALUES (?,?,?,?,?,?)",
                                ((c.start, c.end, c.source, "", c.acoustic, c.alternative) for c in cues))
            self.put("lines_ready", True)

    def rows(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM lines ORDER BY start,id")]

    def cues(self):
        return [Cue(**{k: row[k] for k in Cue.__dataclass_fields__}) for row in self.rows()]

    def translated(self, cue):
        with self.db:
            self.db.execute("UPDATE lines SET chinese=?, risk=?, revision=revision+1 WHERE id=?",
                            (cue.chinese, cue.risk, cue.id))

    def aligned(self, cue, start, end, ok):
        note = cue.acoustic if ok else "修改后的原文未能可靠对齐，请听原声核对时间"
        with self.db:
            self.db.execute("UPDATE lines SET start=?,end=?,align_pending=0,acoustic=?,"
                            "confirmed=CASE WHEN ? THEN confirmed ELSE 0 END,revision=revision+1 WHERE id=?",
                            (start, end, note, ok, cue.id))
            if (cue.start, cue.end) != (start, end):
                self.dirty_sound(cue.id)

    def edit(self, row_id, revision, source, chinese, confirmed):
        if not all(isinstance(s, str) and len(s) <= 2000 and "\x00" not in s for s in (source, chinese)):
            raise ValueError("每栏最多可输入 2000 个字符。")
        source, chinese = source.strip(), chinese.strip()
        if (source or chinese) and not source:
            raise ValueError("有对白的字幕需要填写原文。")
        old = self.db.execute("SELECT * FROM lines WHERE id=?", (row_id,)).fetchone()
        if not old or old["revision"] != revision:
            raise Busy("这句字幕已更新，请刷新后再编辑。")
        changed = old["source"] != source
        # Leaving the displayed translation untouched after an original-text edit requests a new translation.
        manual = bool(chinese) and (chinese != old["chinese"] or old["manual"])
        if changed and old["chinese"] == chinese:
            chinese = ""
        if not source:
            chinese = ""
        with self.db:
            self.db.execute("UPDATE lines SET source=?,chinese=?,risk=?,acoustic=?,alternative=?,align_pending=?,"
                            "manual=?,confirmed=?,revision=revision+1 WHERE id=?",
                            (source, chinese, "" if changed or chinese != old["chinese"] else old["risk"],
                             "" if changed else old["acoustic"], "" if changed else old["alternative"],
                             bool(source) and (changed or old["align_pending"]),
                             bool(chinese) and manual, confirmed and (bool(chinese) or not source), row_id))
            if changed:
                self.dirty_sound(row_id)

    def dirty_sound(self, row_id):
        if self.meta("sounds") is not None:
            self.put("sound_edits", sorted(set(self.meta("sound_edits", [])) | {row_id}))

    def glossary(self):
        return self.meta("glossary", {})

    def set_term(self, source, target):
        if not isinstance(source, str) or not isinstance(target, str):
            raise ValueError("请填写原文和中文译名。")
        source, target = source.strip(), target.strip()
        if not 0 < len(source) <= 60 or len(target) > 60:
            raise ValueError("每个名称最多 60 字。")
        terms = self.glossary()
        if terms.get(source, "") == target:
            return
        if target:
            terms[source] = target
        else:
            terms.pop(source, None)
        rows = self.rows()
        affected = set()
        for i, row in enumerate(rows):
            if source not in row["source"]:
                continue
            affected.add(row["id"])
            # A reply can mention a recipient only by reference to the preceding line.
            if i + 1 < len(rows):
                reply = rows[i + 1]
                if (reply["start"] - row["end"] <= 8 and
                        re.search(r"渡し|くれ|その人|彼[女はがに]|\\b(?:he|she|they|them)\\b", reply["source"], re.I)):
                    affected.add(reply["id"])
        with self.db:
            self.put("glossary", terms)
            self.db.executemany("UPDATE lines SET chinese='',risk='',revision=revision+1 "
                                "WHERE confirmed=0 AND manual=0 AND id=?", ((idx,) for idx in affected))
