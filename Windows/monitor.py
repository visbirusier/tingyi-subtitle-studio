import base64
import json
from pathlib import Path
import tempfile
import time
import winsound

from PySide6.QtCore import QProcess, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

INVITATION = "拖入一个或多个视频\n或点击选择"


def timestamp(seconds):
    seconds = max(0, int(seconds))
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


class WaveMark(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(26, 26)
        self.setAccessibleName("听译字幕")

    def paintEvent(self, _):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#c6d3c9"))
        painter.drawRoundedRect(QRectF(0, 0, 26, 26), 7, 7)
        painter.setBrush(QColor("#23342c"))
        for i, height in enumerate((7, 12, 17, 10, 6)):
            painter.drawRoundedRect(QRectF(4 + 4 * i, (26 - height) / 2, 2, height), 1, 1)


class Screen(QPushButton):
    def __init__(self, pick):
        super().__init__(INVITATION)
        self.image = QPixmap()
        self.setObjectName("screen")
        self.setAccessibleName("添加原视频")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.setMinimumHeight(115)
        self.clicked.connect(pick)

    def sizeHint(self):
        return QSize(480, 270)

    def paintEvent(self, event):
        if self.image.isNull():
            return super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        area = self.rect().adjusted(1, 1, -1, -1)
        painter.setBrush(QColor("#192125"))
        painter.setPen(QPen(QColor("#c1cfc5" if self.hasFocus() else "#39464b")))
        painter.drawRoundedRect(QRectF(area), 5, 5)
        area.adjust(2, 2, -2, -2)
        size = self.image.size().scaled(area.size(), Qt.AspectRatioMode.KeepAspectRatio)
        target = QRectF(0, 0, size.width(), size.height())
        target.moveCenter(QRectF(area).center())
        painter.drawPixmap(target, self.image, QRectF(self.image.rect()))


class Wave(QWidget):
    def __init__(self):
        super().__init__()
        self.peaks = []
        self.position = 0
        self.setFixedHeight(36)
        self.setAccessibleName("片头原声波形")

    def paintEvent(self, _):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        center = self.height() / 2
        if not self.peaks:
            painter.setPen(QColor("#505d62"))
            painter.drawLine(0, int(center), self.width(), int(center))
            return
        step = self.width() / len(self.peaks)
        maximum = max(.09, max(self.peaks))
        for i, peak in enumerate(self.peaks):
            color = "#c6d3c9" if (i + .5) / len(self.peaks) <= self.position else "#93a5a7"
            pen = QPen(QColor(color), max(1, min(4, step * .46)))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            x = int((i + .5) * step)
            half = max(.5, (center - 3) * peak / maximum)
            painter.drawLine(x, int(center - half), x, int(center + half))


class Monitor(QFrame):
    def __init__(self, root, pick):
        super().__init__()
        self.root, self.child = root, None
        self.storage = tempfile.TemporaryDirectory(prefix="tingyi-preview-")
        self.wav = Path(self.storage.name) / "intro.wav"
        self.playing = False
        self.length = 0
        self.setObjectName("monitor")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(10)
        self.name = QLabel("原片预览")
        self.name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.name.setTextFormat(Qt.TextFormat.PlainText)
        self.name.setObjectName("fileName")
        layout.addWidget(self.name)
        self.screen = Screen(pick)
        layout.addWidget(self.screen, 1)
        controls = QHBoxLayout()
        self.play = QPushButton("▶")
        self.play.setObjectName("play")
        self.play.setAccessibleName("试听片头原声")
        self.play.setToolTip("试听片头原声")
        self.play.setFixedSize(32, 32)
        self.play.setEnabled(False)
        self.play.clicked.connect(self.toggle)
        controls.addWidget(self.play)
        self.wave = Wave()
        controls.addWidget(self.wave, 1)
        layout.addLayout(controls)
        self.legend = QLabel("片头原声")
        self.legend.setObjectName("sub")
        layout.addWidget(self.legend)
        self.timer = QTimer(self)
        self.timer.setInterval(80)
        self.timer.timeout.connect(self.tick)

    def clear(self):
        self.stop()
        if self.child:
            child, self.child = self.child, None
            child.kill()
        self.play.setEnabled(False)
        self.length, self.wave.peaks = 0, []
        self.wave.update()
        self.name.setText("原片预览")
        self.name.setToolTip("")
        self.legend.setText("片头原声")
        self.screen.image = QPixmap()
        self.screen.setText(INVITATION)

    def load(self, path, language):
        self.clear()
        self.name.setText(path.name)
        self.name.setToolTip(str(path))
        self.legend.setText("正在读取片头原声…")
        self.screen.setText("正在读取原片画面…")
        child = QProcess(self)
        self.child = child
        child.setProgram(str(self.root / "runtime" / "python.exe"))
        child.setArguments(["-B", str(self.root / "app" / "preview.py"), str(path), language,
                            str(self.root / "native" / "ffmpeg.exe")])
        def done(*_):
            if child is self.child:
                self.child = None
                try:
                    data = json.loads(bytes(child.readAllStandardOutput()))
                except (ValueError, UnicodeError):
                    data = {}
                self.show_data(data)
            child.deleteLater()
        child.finished.connect(done)
        child.errorOccurred.connect(lambda err: done() if err == QProcess.ProcessError.FailedToStart else None)
        child.start()

    def show_data(self, data):
        self.screen.image.loadFromData(base64.b64decode(data.get("image", "")), "JPEG")
        self.screen.setText("原片画面暂时无法预览" if self.screen.image.isNull() else "")
        self.screen.update()
        self.wave.peaks = data.get("peaks", [])
        self.wave.update()
        duration = data.get("duration", 0)
        self.length = data.get("excerpt", 0)
        if self.length:
            try:
                self.wav.write_bytes(base64.b64decode(data["wav"]))
            except OSError:
                self.length = 0
        self.play.setEnabled(self.length > 0)
        clip = f"片头原声  {timestamp(0)} – {timestamp(self.length)}" if self.length else "片头原声暂时无法试听"
        self.legend.setText(clip + ("     /     全片 " + timestamp(duration) if duration else ""))

    def toggle(self):
        if self.playing:
            self.stop()
            return
        try:
            winsound.PlaySound(str(self.wav), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        except (OSError, RuntimeError):
            self.legend.setText("原声播放失败，请检查音频输出设备。")
            return
        self.playing = True
        self.started = time.monotonic()
        self.play.setText("■")
        self.play.setAccessibleName("停止试听")
        self.timer.start()

    def tick(self):
        self.wave.position = min(1, (time.monotonic() - self.started) / self.length)
        if self.wave.position >= 1:
            self.stop()
        else:
            self.wave.update()

    def stop(self):
        if self.playing:
            winsound.PlaySound(None, 0)
        self.timer.stop()
        self.playing = False
        self.play.setText("▶")
        self.play.setAccessibleName("试听片头原声")
        self.wave.position = 0
        self.wave.update()

    def shutdown(self):
        self.stop()
        self.child = None
        for process in self.findChildren(QProcess):
            # Switching files can leave canceled reads awaiting their exit signal.
            process.blockSignals(True)
            if process.state() != QProcess.ProcessState.NotRunning:
                process.kill()
                process.waitForFinished(2000)
            process.deleteLater()
        self.storage.cleanup()
