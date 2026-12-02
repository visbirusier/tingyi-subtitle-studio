import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading

from PySide6.QtCore import QProcess, QProcessEnvironment, QSettings, Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont, QFontDatabase, QIcon
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog, QFrame, QGridLayout,
                               QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox,
                               QProgressBar, QPushButton, QVBoxLayout, QWidget)
import model_store

ROOT = Path(__file__).resolve().parent.parent
LANGUAGES = dict(zip("日语 英语 韩语 法语 德语 西班牙语 意大利语 葡萄牙语 俄语".split(),
                     "Japanese English Korean French German Spanish Italian Portuguese Russian".split()))
FILTER = "视频文件 (*.mp4 *.mkv *.mov *.m4v *.avi *.webm *.ts *.mts *.m2ts *.mpg *.mpeg *.wmv *.flv);;所有文件 (*)"


class ModelDownload(QThread):
    changed = Signal(float, str)

    def __init__(self, directory, parent, sound_labels=True):
        super().__init__(parent)
        self.directory = directory
        self.files = model_store.required_files(sound_labels)
        self.stop = threading.Event()
        self.outcome = ("error", "下载未完成。")

    def run(self):
        def update(n, total, name):
            self.changed.emit(n / total, f"{name}    {n / 1e9:.2f} / {total / 1e9:.2f} GB")
        try:
            model_store.download(self.directory, self.stop, update, self.files)
            self.outcome = ("ready", "模型已就绪，可离线处理视频。")
        except model_store.Paused:
            self.outcome = ("paused", "下载已暂停。再次点击可续传。")
        except Exception as error:
            self.outcome = ("error", str(error))


def button(label, action):
    result = QPushButton(label)
    result.clicked.connect(action)
    return result


class Studio(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("听译字幕")
        self.setWindowIcon(QIcon(str(ROOT / "app" / "tingyi.ico")))
        self.resize(740, 575)
        self.setMinimumWidth(620)
        self.setAcceptDrops(True)
        self.prefs = QSettings("TingyiStudio", "Desktop")
        local = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "TingyiStudio" / "Models"
        self.models = Path(self.prefs.value("models", str(local)))
        self.selected = None
        self.output_dir = self.prefs.value("output", "")
        self.down = None
        self.proc = None
        self.editor_proc = None
        self.editor_url = ""
        self.editor_args = None
        self.editor_busy = False
        self.last_output = None
        self.workdir = None
        self.staged = None
        self.completion = None
        self.failure = ""
        self.closing = self.cancelling = False
        body = QWidget()
        self.setCentralWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(32, 25, 32, 23)
        layout.setSpacing(11)
        title = QLabel("听译字幕")
        title.setObjectName("title")
        layout.addWidget(title)
        self.drop = button("选择视频，或将文件拖到这里", self.pick_video)
        self.drop.setObjectName("drop")
        self.drop.setMinimumHeight(82)
        layout.addWidget(self.drop)
        form = QGridLayout()
        form.setHorizontalSpacing(12)
        self.language, self.mode = QComboBox(), QComboBox()
        for label, value in LANGUAGES.items():
            self.language.addItem(label, value)
        self.mode.addItem("保留原画质，可开关字幕", "selectable")
        self.mode.addItem("将字幕写入画面（MP4）", "burned")
        for combo, key in ((self.language, "language"), (self.mode, "mode")):
            ix = combo.findData(self.prefs.value(key))
            if ix >= 0:
                combo.setCurrentIndex(ix)
            combo.currentIndexChanged.connect(lambda _, c=combo, k=key: self.prefs.setValue(k, c.currentData()))
        form.addWidget(QLabel("原声语言"), 0, 0)
        form.addWidget(QLabel("字幕输出"), 0, 1)
        form.addWidget(self.language, 1, 0)
        form.addWidget(self.mode, 1, 1)
        form.setColumnStretch(0, 1)
        form.setColumnStretch(1, 2)
        layout.addLayout(form)
        self.sound_labels = QCheckBox("用括号标注无对白时的声音")
        self.sound_labels.setChecked(self.prefs.value("soundLabels", True, type=bool))
        self.sound_labels.toggled.connect(self.sound_setting_changed)
        layout.addWidget(self.sound_labels)
        def folder_row(label, initial, callback):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            box = QLineEdit(initial)
            box.setReadOnly(True)
            row.addWidget(box, 1)
            select = button("更改…", callback)
            row.addWidget(select)
            layout.addLayout(row)
            return box, select
        self.out_path, self.change_output = folder_row("成片目录", self.output_dir or "与源视频相同", self.pick_output)
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(line)
        self.model_path, self.change_models = folder_row("模型目录", str(self.models), self.pick_models)
        model_row = QHBoxLayout()
        self.model_status = QLabel()
        self.model_status.setWordWrap(True)
        self.model_button = button("下载模型", self.download)
        model_row.addWidget(self.model_status, 1)
        model_row.addWidget(self.model_button)
        layout.addLayout(model_row)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setFormat("%p%")
        self.bar.setValue(0)
        layout.addWidget(self.bar)
        self.status = QLabel("请选择原视频。")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        layout.addStretch()
        actions = QHBoxLayout()
        self.open_output = button("打开成片目录", self.reveal)
        self.open_output.hide()
        actions.addWidget(self.open_output)
        self.edit_button = button("校对字幕…", self.open_editor)
        actions.addWidget(self.edit_button)
        actions.addStretch()
        self.cancel = button("取消处理", self.cancel_job)
        self.cancel.hide()
        actions.addWidget(self.cancel)
        self.start = button("生成中文字幕", self.process)
        self.start.setObjectName("primary")
        actions.addWidget(self.start)
        layout.addLayout(actions)
        self.refresh()

    def sound_setting_changed(self, enabled):
        self.prefs.setValue("soundLabels", enabled)
        self.refresh()

    def refresh(self):
        busy = bool(self.proc or self.down)
        files = model_store.required_files(self.sound_labels.isChecked())
        missing = sum(item["size"] for item in files if not model_store.verified(self.models / item["file"], item))
        ready = not missing
        if not self.down:
            amount = f"{missing / 1e6:.1f} MB" if missing < 1e9 else f"{missing / 1e9:.2f} GB"
            self.model_status.setText("模型已就绪，可以离线使用。" if ready else
                                      f"待准备的模型约 {amount}，可暂停续传。")
            self.model_button.setText("模型已就绪" if ready else "下载模型")
        self.model_button.setEnabled(bool(self.down) or (not self.proc and not ready))
        self.start.setEnabled(bool(self.selected and ready and not busy))
        for widget in (self.change_models, self.change_output, self.drop, self.mode, self.language, self.sound_labels):
            widget.setEnabled(not busy)
        self.cancel.setVisible(bool(self.proc))
        self.edit_button.setEnabled(not busy and bool(self.selected or self.prefs.value("lastReviewArgs")))

    def pick_video(self):
        file, _ = QFileDialog.getOpenFileName(self, "选择原视频", "", FILTER)
        if file:
            self.select(Path(file))

    def select(self, path):
        if not path.is_file():
            return
        self.selected = path.resolve()
        self.drop.setText(path.name + "\n点击更换视频")
        self.drop.setToolTip(str(self.selected))
        self.last_output = None
        self.open_output.hide()
        self.bar.setValue(0)
        self.status.setText("已选择原视频。" if model_store.ready(self.models, self.sound_labels.isChecked())
                            else "下载模型后即可生成中文字幕。")
        self.refresh()

    def dragEnterEvent(self, event):
        if not self.proc and not self.down and event.mimeData().hasUrls():
            if any(x.isLocalFile() and Path(x.toLocalFile()).is_file() for x in event.mimeData().urls()):
                event.acceptProposedAction()

    def dropEvent(self, event):
        files = [Path(x.toLocalFile()) for x in event.mimeData().urls() if x.isLocalFile()]
        if not self.proc and not self.down:
            for path in files:
                if path.is_file():
                    self.select(path)
                    event.acceptProposedAction()
                    break

    def pick_output(self):
        path = QFileDialog.getExistingDirectory(self, "选择成片保存目录", self.output_dir or str(Path.home()))
        if path:
            self.output_dir = path
            self.out_path.setText(path)
            self.prefs.setValue("output", path)

    def pick_models(self):
        path = QFileDialog.getExistingDirectory(self, "选择模型保存目录", str(self.models if self.models.is_dir() else Path.home()))
        if path:
            self.models = Path(path)
            self.model_path.setText(str(self.models))
            self.prefs.setValue("models", str(self.models))
            self.bar.setValue(0)
            self.refresh()

    def download(self):
        if self.down:
            self.down.stop.set()
            self.model_button.setEnabled(False)
            self.status.setText("正在安全暂停，已写入的分块会保留。")
            return
        self.down = ModelDownload(self.models, self, self.sound_labels.isChecked())
        self.down.changed.connect(self.download_progress)
        self.down.finished.connect(self.download_finished)
        self.bar.setValue(0)
        self.status.setText("正在连接模型下载源…")
        self.model_button.setText("暂停下载")
        self.refresh()
        self.down.start()

    def download_progress(self, fraction, detail):
        self.bar.setValue(round(1000 * fraction))
        self.model_status.setText(detail)

    def download_finished(self):
        outcome, message = self.down.outcome
        self.down.deleteLater()
        self.down = None
        self.refresh()
        self.status.setText(message)
        if self.closing:
            self.close()

    def process(self):
        if self.proc or self.down or not self.selected or not model_store.ready(self.models, self.sound_labels.isChecked()):
            return
        self.last_output = self.completion = self.staged = None
        self.cancelling = False
        self.failure = ""
        self.buffer = b""
        self.stderr = b""
        self.open_output.hide()
        self.workdir = tempfile.TemporaryDirectory(prefix="tingyi-job-")
        self.proc = QProcess(self)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("TEMP", self.workdir.name)
        env.insert("TMP", self.workdir.name)
        self.proc.setProcessEnvironment(env)
        self.proc.setProgram(str(ROOT / "runtime" / "python.exe"))
        args = self.worker_args()
        self.proc.setArguments(args)
        self.proc.readyReadStandardOutput.connect(self.read_worker)
        self.proc.readyReadStandardError.connect(self.read_errors)
        self.proc.finished.connect(self.finished)
        self.proc.errorOccurred.connect(self.failed_start)
        self.bar.setValue(0)
        self.status.setText("正在启动字幕引擎…")
        self.refresh()
        self.proc.start()

    def worker_args(self):
        args = ["-B", str(ROOT / "app" / "win_worker.py"), str(self.selected), "--models", str(self.models),
                "--language", self.language.currentData(), "--subtitle-mode", self.mode.currentData()]
        if not self.sound_labels.isChecked():
            args.append("--no-sound-labels")
        if self.output_dir:
            args.extend(["--output-dir", self.output_dir])
        return args

    def open_editor(self):
        args = self.worker_args() if self.selected else json.loads(self.prefs.value("lastReviewArgs"))
        if self.editor_proc and self.editor_args == args and self.editor_url:
            QDesktopServices.openUrl(QUrl(self.editor_url))
            return
        if self.editor_proc:
            if self.editor_busy:
                self.status.setText("上一部影片正在校对页导出，完成后可以切换。")
                return
            self.editor_proc.kill()
            self.editor_proc.waitForFinished(3000)
        child = QProcess(self)
        self.editor_proc, self.editor_args, self.editor_url = child, args, ""
        child.setProgram(str(ROOT / "runtime" / "python.exe"))
        child.setArguments(args + ["--editor"])
        def read():
            while child.canReadLine():
                try:
                    event = json.loads(bytes(child.readLine()).decode("utf-8"))
                except (ValueError, UnicodeError):
                    continue
                if "review_busy" in event:
                    self.editor_busy = event["review_busy"]
                if "editor_url" in event:
                    self.editor_url = event["editor_url"]
                    QDesktopServices.openUrl(QUrl(self.editor_url))
                if "error" in event:
                    self.status.setText(event["error"])
        def done(*_):
            read()
            if self.editor_proc is child:
                self.editor_proc, self.editor_url, self.editor_busy = None, "", False
                if self.closing and not self.proc and not self.down:
                    self.close()
            child.deleteLater()
        child.readyReadStandardOutput.connect(read)
        child.finished.connect(done)
        child.errorOccurred.connect(lambda e: self.status.setText(child.errorString()) if e == QProcess.ProcessError.FailedToStart else None)
        child.start()

    def read_worker(self):
        self.buffer += bytes(self.proc.readAllStandardOutput())
        while b"\n" in self.buffer:
            data, self.buffer = self.buffer.split(b"\n", 1)
            try:
                item = json.loads(data.decode("utf-8").strip())
            except (ValueError, UnicodeError):
                continue
            if "stage" in item:
                self.status.setText(item["stage"] + "   " + item.get("detail", ""))
                self.bar.setValue(round(1000 * item["fraction"]))
            elif "output" in item:
                self.completion = item
            elif "staging_dir" in item:
                self.staged = Path(item["staging_dir"])
            elif "error" in item:
                self.failure = item["error"]

    def read_errors(self):
        self.stderr = (self.stderr + bytes(self.proc.readAllStandardError()))[-6000:]

    def failed_start(self, error):
        if self.proc and error == QProcess.ProcessError.FailedToStart:
            self.failure = self.proc.errorString()
            self.finished(-1)

    def finished(self, code, *_):
        if not self.proc:
            return
        self.read_worker()
        self.read_errors()
        self.proc.deleteLater()
        self.proc = None
        if self.cancelling:
            self.status.setText("已停止。再次处理同一原片可从已保存的段落继续。")
        elif code == 0 and self.completion and Path(self.completion["output"]).is_file():
            self.last_output = Path(self.completion["output"])
            self.prefs.setValue("lastReviewArgs", json.dumps(self.worker_args(), ensure_ascii=False))
            self.bar.setValue(1000)
            reviews = self.completion.get("reviews", 0)
            note = f"  有 {reviews} 条待核对，可点「校对字幕」。" if reviews else ""
            sounds = self.completion.get("sounds", 0)
            summary = f'已生成 {self.completion["count"] - sounds} 条对白字幕、{sounds} 条声音标注。{note}'
            if not self.completion["count"]:
                summary = "可直接观看原片。" + (note or "未检测到可确认的对白或声音。")
            self.status.setText(summary + "\n" + self.last_output.name)
            self.open_output.show()
        else:
            self.status.setText(self.failure or self.stderr.decode("utf-8", "replace")[-500:] or f"处理失败（{code}）。")
        if self.staged and self.staged.name.startswith(".subtitle-"):
            permitted = {self.selected.parent, Path(self.output_dir or self.selected.parent), Path.home() / "Videos" / "听译字幕"}
            if self.staged.parent in permitted:
                shutil.rmtree(self.staged, ignore_errors=True)
        try:
            self.workdir.cleanup()
        except OSError:
            pass
        self.workdir = None
        self.refresh()
        if self.closing:
            self.close()

    def cancel_job(self):
        if self.proc:
            self.cancelling = True
            self.proc.kill()

    def reveal(self):
        if self.last_output:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.last_output.parent)))

    def closeEvent(self, event):
        if self.proc or self.down or self.editor_busy:
            if not self.closing:
                result = QMessageBox.question(self, "退出听译字幕", "要停止当前任务并退出吗？已保存的识别、翻译和模型下载进度可以继续。")
                if result == QMessageBox.StandardButton.Yes:
                    self.closing = True
                    if self.down:
                        self.down.stop.set()
                    self.cancel_job()
                    if self.editor_busy and self.editor_proc:
                        self.editor_proc.kill()
            event.ignore()
            return
        if self.editor_proc:
            self.editor_proc.kill()
            self.editor_proc.waitForFinished(3000)
        event.accept()


def application():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    font = QFontDatabase.addApplicationFont(str(ROOT / "fonts" / "subtitle.otf"))
    families = QFontDatabase.applicationFontFamilies(font)
    app.setFont(QFont(families[0] if families else "Microsoft YaHei UI", 10))
    app.setStyleSheet("""
      QWidget {color:#19312e; background:#f4f7f5;}
      QLabel#title {font-size:29px;font-weight:700;}
      QPushButton,QComboBox,QLineEdit {border:1px solid #b8c8c0;border-radius:6px;padding:7px 12px;background:white;}
      QPushButton:hover {background:#e5f2e9;border-color:#618975;}
      QPushButton#drop {border:2px dashed #93b6a3;background:#eaf4ed;font-size:16px;}
      QPushButton#primary {background:#165d49;color:white;border-color:#165d49;padding:10px 24px;}
      QPushButton:disabled,QPushButton#primary:disabled {color:#718077;background:#e4e9e6;border-color:#d5ddd7;}
      QProgressBar {height:15px;background:#e1e9e4;border:0;border-radius:4px;text-align:center;}
      QProgressBar::chunk {background:#8bc6a9;border-radius:4px;}
    """)
    return app


if __name__ == "__main__":
    app = application()
    window = Studio()
    if len(sys.argv) > 1:
        window.select(Path(sys.argv[1]))
    window.show()
    sys.exit(app.exec())
