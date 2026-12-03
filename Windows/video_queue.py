"""The ordered Windows job list and its saved state."""
from dataclasses import asdict, dataclass
import json
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout, QWidget


@dataclass
class VideoOptions:
    language: str
    subtitle_mode: str
    sound_labels: bool
    output_dir: str


@dataclass
class VideoJob:
    source: str
    options: VideoOptions | None = None
    completion: dict | None = None
    error: str = ""

    @property
    def path(self):
        return Path(self.source)

    @property
    def pending(self):
        return self.completion is None and not self.error


class VideoQueue(QWidget):
    changed = Signal()
    add_requested = Signal()

    def __init__(self, prefs):
        super().__init__()
        self.prefs = prefs
        self.jobs = []
        try:
            for record in json.loads(prefs.value("videoQueue", "[]")):
                options = record.pop("options", None)
                self.jobs.append(VideoJob(**record, options=VideoOptions(**options) if options else None))
        except (ValueError, TypeError, AttributeError):
            self.jobs.clear()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        heading = QHBoxLayout()
        title = QLabel("处理队列")
        title.setObjectName("sub")
        heading.addWidget(title)
        heading.addStretch(1)
        self.summary = QLabel()
        self.summary.setObjectName("sub")
        heading.addWidget(self.summary)
        layout.addLayout(heading)

        self.view = QListWidget()
        self.view.setObjectName("videoQueue")
        self.view.setAccessibleName("视频处理顺序")
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.view.setUniformItemSizes(True)
        self.view.currentRowChanged.connect(lambda _: self.changed.emit())
        layout.addWidget(self.view)

        controls = QHBoxLayout()
        self.add_button = QPushButton("添加视频…")
        self.up = QPushButton("上移")
        self.down = QPushButton("下移")
        self.remove = QPushButton("移除")
        self.remove.setToolTip("从队列移除，保留原片、工程和成片。")
        for widget in (self.add_button, self.up, self.down, self.remove):
            controls.addWidget(widget)
        controls.addStretch(1)
        layout.addLayout(controls)
        self.add_button.clicked.connect(lambda: self.add_requested.emit())
        self.up.clicked.connect(lambda: self.move(-1))
        self.down.clicked.connect(lambda: self.move(1))
        self.remove.clicked.connect(self.remove_selected)
        self.redraw(0)

    @property
    def selected(self):
        row = self.view.currentRow()
        return self.jobs[row] if 0 <= row < len(self.jobs) else None

    def redraw(self, row=None, *, active=None):
        if row is None:
            row = self.jobs.index(active) if active else self.view.currentRow()
        with QSignalBlocker(self.view):
            self.view.clear()
            for job in self.jobs:
                state = "处理中" if job is active else ("已完成" if job.completion else ("失败" if job.error else "待处理"))
                item = QListWidgetItem(f"{state}   {job.path.name}")
                item.setToolTip(job.source)
                self.view.addItem(item)
            self.view.setCurrentRow(min(row, len(self.jobs) - 1))
        row_height = self.view.sizeHintForRow(0)
        self.view.setFixedHeight(max(32, (row_height + 1) * min(4, len(self.jobs)) + 4))
        done = sum(job.completion is not None for job in self.jobs)
        failed = sum(bool(job.error) for job in self.jobs)
        self.summary.setText(f"完成 {done}/{len(self.jobs)}" + (f"  ·  失败 {failed}" if failed else ""))
        self.setVisible(bool(self.jobs))

    def set_busy(self, busy):
        row = self.view.currentRow()
        self.view.setEnabled(not busy)
        self.add_button.setEnabled(not busy)
        self.up.setEnabled(not busy and row > 0)
        self.down.setEnabled(not busy and 0 <= row < len(self.jobs) - 1)
        self.remove.setEnabled(not busy and row >= 0)

    def save(self):
        self.prefs.setValue("videoQueue", json.dumps([asdict(job) for job in self.jobs], ensure_ascii=False))
        self.prefs.sync()

    def add(self, paths):
        known = {job.path: row for row, job in enumerate(self.jobs)}
        first = None
        for file in paths:
            try:
                source = file.resolve(strict=True)
                if not source.is_file():
                    continue
            except (OSError, RuntimeError):
                continue
            row = known.get(source)
            if row is None:
                row = known[source] = len(self.jobs)
                self.jobs.append(VideoJob(str(source)))
            if first is None:
                first = row
        if first is None:
            return False
        self.commit(first)
        return True

    def move(self, direction):
        row = self.view.currentRow()
        target = row + direction
        if 0 <= row < len(self.jobs) and 0 <= target < len(self.jobs):
            self.jobs[row], self.jobs[target] = self.jobs[target], self.jobs[row]
            self.commit(target)

    def remove_selected(self):
        row = self.view.currentRow()
        if 0 <= row < len(self.jobs):
            self.jobs.pop(row)
            self.commit(row)

    def commit(self, row=None):
        self.save()
        self.redraw(row)
        self.changed.emit()
