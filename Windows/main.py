import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading

from PySide6.QtCore import QLockFile, QProcess, QProcessEnvironment, QSettings, Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont, QFontDatabase, QIcon
from PySide6.QtWidgets import (QApplication, QBoxLayout, QCheckBox, QComboBox, QFileDialog, QFrame,
                               QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox,
                               QProgressBar, QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget)
from monitor import Monitor, WaveMark
from review_pane import ReviewPane
from video_queue import VideoOptions, VideoQueue
import gpu_runtime
import model_store

ROOT = Path(__file__).resolve().parent.parent
APP_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "TingyiStudio"
LANGUAGES = dict(zip("日语 英语 韩语 法语 德语 西班牙语 意大利语 葡萄牙语 俄语".split(),
                     "Japanese English Korean French German Spanish Italian Portuguese Russian".split()))
FILTER = "视频文件 (*.mp4 *.mkv *.mov *.m4v *.avi *.webm *.ts *.mts *.m2ts *.mpg *.mpeg *.wmv *.flv);;所有文件 (*)"


class ModelDownload(QThread):
    changed = Signal(float, str)

    def __init__(self, directory, parent, sound_labels=True, acceleration=False):
        super().__init__(parent)
        self.directory = directory
        self.acceleration = acceleration
        self.files = model_store.required_files(sound_labels)
        self.stop = threading.Event()
        self.outcome = ("error", "下载未完成。")

    def run(self):
        def update(n, total, name):
            self.changed.emit(n / total, f"{name}    {n / 1e9:.2f} / {total / 1e9:.2f} GB")
        try:
            if self.acceleration:
                gpu_runtime.install(gpu_runtime.storage(), self.stop, update)
                self.outcome = ("ready", "NVIDIA 加速组件已就绪。选择「自动」即可使用。")
            else:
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
        self.resize(1080, 635)
        self.setMinimumSize(510, 470)
        self.setAcceptDrops(True)
        self.prefs = QSettings("TingyiStudio", "Desktop")
        self.adapter = gpu_runtime.detect()
        self.gpu_installed = gpu_runtime.installed(gpu_runtime.storage())
        self.models = Path(self.prefs.value("models", str(APP_DATA / "Models")))
        self.output_dir = self.prefs.value("output", "")
        self.active_job = None
        self.preview_for = None
        self.down = None
        self.proc = None
        self.editor_proc = None
        self.editor_url = ""
        self.editor_args = None
        self.editor_busy = False
        self.workdir = None
        self.staged = None
        self.failure = ""
        self.closing = self.cancelling = False
        self.pages = QStackedWidget()
        self.setCentralWidget(self.pages)
        self.review = None
        self.review_close_allowed = False
        body = QWidget()
        body.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.pages.addWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        head = QHBoxLayout()
        head.setContentsMargins(22, 11, 22, 11)
        head.setSpacing(9)
        head.addWidget(WaveMark())
        name = QLabel("听译字幕")
        name.setObjectName("brand")
        head.addWidget(name)
        head.addStretch()
        self.badge = QLabel()
        self.badge.setObjectName("sub")
        head.addWidget(self.badge)
        layout.addLayout(head)
        self.panes = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.panes.setContentsMargins(0, 0, 0, 0)
        self.panes.setSpacing(0)
        layout.addLayout(self.panes, 1)
        self.monitor = Monitor(ROOT, self.pick_video)
        self.drop = self.monitor.screen
        self.panes.addWidget(self.monitor, 8)

        scroll = QScrollArea()
        scroll.setObjectName("inspector")
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(310)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        panel = QWidget()
        panel.setObjectName("panel")
        scroll.setWidget(panel)
        self.panes.addWidget(scroll, 5)
        side = QVBoxLayout(panel)
        side.setContentsMargins(22, 18, 22, 18)
        side.setSpacing(11)
        side.addStretch(1)
        self.heading = QLabel("影片设置")
        self.heading.setObjectName("title")
        side.addWidget(self.heading)
        self.settings = QWidget()
        form = QVBoxLayout(self.settings)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(7)
        self.language, self.mode, self.device = QComboBox(), QComboBox(), QComboBox()
        for label, value in LANGUAGES.items():
            self.language.addItem(label, value)
        self.mode.addItem("保留原画质，可开关字幕", "selectable")
        self.mode.addItem("将字幕写入画面（MP4）", "burned")
        self.device.addItem("自动 · " + (self.adapter.name if self.adapter else "CPU"), "auto")
        self.device.addItem("仅 CPU", "cpu")
        self.device.setToolTip("自动检测支持 CUDA 12 的 NVIDIA 驱动，按可用显存分配翻译模型。")
        for title, combo, key in (("原声语言", self.language, "language"), ("字幕输出", self.mode, "mode"),
                                  ("推理设备", self.device, "device")):
            row = QHBoxLayout()
            row.addWidget(QLabel(title))
            row.addWidget(combo, 1)
            form.addLayout(row)
            combo.setAccessibleName(title)
            ix = combo.findData(self.prefs.value(key))
            if ix >= 0:
                combo.setCurrentIndex(ix)
            combo.currentIndexChanged.connect(lambda _, c=combo, k=key: self.prefs.setValue(k, c.currentData()))
        self.gpu_button = button(f"下载 NVIDIA 加速组件（{gpu_runtime.TOTAL / 1e9:.2f} GB）",
                                 lambda: self.download(acceleration=True))
        form.addWidget(self.gpu_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.sound_labels = QCheckBox("用括号标注无对白时的声音")
        self.sound_labels.setChecked(self.prefs.value("soundLabels", True, type=bool))
        self.sound_labels.toggled.connect(self.sound_setting_changed)
        form.addWidget(self.sound_labels)
        self.storage_button = QPushButton("存储位置…")
        self.storage_button.setCheckable(True)
        self.storage_button.setObjectName("link")
        form.addWidget(self.storage_button, 0, Qt.AlignmentFlag.AlignLeft)
        storage = QWidget()
        folders = QVBoxLayout(storage)
        folders.setContentsMargins(0, 0, 0, 0)
        def folder_row(label, initial, callback):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            box = QLineEdit(initial)
            box.setReadOnly(True)
            box.setMinimumWidth(30)
            box.setAccessibleName(label)
            row.addWidget(box, 1)
            choose = button("更改…", callback)
            choose.setAccessibleName("更改" + label)
            row.addWidget(choose)
            folders.addLayout(row)
            return box, choose
        self.out_path, self.change_output = folder_row("成片目录", self.output_dir or "与源视频相同", self.pick_output)
        self.model_path, self.change_models = folder_row("模型目录", str(self.models), self.pick_models)
        self.storage_button.toggled.connect(storage.setVisible)
        storage.hide()
        form.addWidget(storage)
        self.queue = VideoQueue(self.prefs)
        self.queue.add_requested.connect(self.pick_video)
        side.addWidget(self.queue)
        side.addWidget(self.settings)
        self.model_status = QLabel()
        self.model_status.setObjectName("sub")
        self.model_status.setWordWrap(True)
        side.addWidget(self.model_status)
        self.model_button = button("下载模型", self.download)
        side.addWidget(self.model_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setFormat("%p%")
        self.bar.setValue(0)
        side.addWidget(self.bar)
        self.status = QLabel("请选择原视频。")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        side.addWidget(self.status)
        self.device_status = QLabel()
        self.device_status.setObjectName("sub")
        self.device_status.setWordWrap(True)
        self.device_status.hide()
        side.addWidget(self.device_status)
        self.start = button("生成中文字幕", self.process)
        self.start.setObjectName("primary")
        side.addWidget(self.start)
        self.cancel = button("暂停处理", self.cancel_job)
        side.addWidget(self.cancel)
        self.requeue_button = button("重新排队", self.requeue)
        side.addWidget(self.requeue_button)
        self.edit_button = button("校对字幕…", self.open_editor)
        side.addWidget(self.edit_button)
        self.open_output = button("打开成片目录", self.reveal)
        self.open_output.hide()
        side.addWidget(self.open_output)
        side.addStretch(1)
        self.footer = QLabel()
        self.footer.setObjectName("footer")
        layout.addWidget(self.footer)
        self.language.currentIndexChanged.connect(self.preview_language)
        self.mode.currentIndexChanged.connect(self.update_footer)
        self.device.currentIndexChanged.connect(self.refresh)
        self.queue.changed.connect(self.show_job)
        self.show_job()

    @property
    def selected(self):
        job = self.queue.selected
        return job.path if job else None

    @property
    def completion(self):
        job = self.queue.selected
        return job.completion if job else None

    @property
    def last_output(self):
        result = self.completion
        return Path(result["output"]) if result else None

    def preview_language(self):
        self.update_footer()
        job = self.queue.selected
        path = job.path if job and job.path.is_file() else None
        language = job.options.language if job and job.options else self.language.currentData()
        key = (path, language)
        if key != self.preview_for:
            self.preview_for = key
            if path:
                self.monitor.load(path, language)
            else:
                self.monitor.clear()
            self.drop.setToolTip(str(path) if path else "")

    def update_footer(self):
        mode = "保留原画质" if self.mode.currentData() == "selectable" else "字幕写入画面"
        sound = "  ·  声音用括号标注" if self.sound_labels.isChecked() else ""
        self.footer.setText(f"{self.language.currentText()}  →  简体中文       /       {mode}{sound}")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "panes"):
            narrow = self.width() < 760
            self.panes.setDirection(QBoxLayout.Direction.TopToBottom if narrow else QBoxLayout.Direction.LeftToRight)
            self.panes.setStretch(0, 3 if narrow else 8)
            self.panes.setStretch(1, 5)

    def sound_setting_changed(self, enabled):
        self.prefs.setValue("soundLabels", enabled)
        self.refresh()

    def refresh(self):
        busy = bool(self.active_job or self.down or self.editor_busy)
        files = model_store.required_files(self.sound_labels.isChecked())
        missing = sum(item["size"] for item in files if not model_store.verified(self.models / item["file"], item))
        ready = not missing
        self.update_footer()
        self.badge.setText("●  模型就绪" if ready else ("◌  正在下载模型" if self.down else "○  待下载模型"))
        download_title = "NVIDIA 加速组件" if self.down and self.down.acceleration else "模型下载"
        self.heading.setText("任务进度" if self.active_job else (download_title if self.down else "影片设置"))
        self.bar.setVisible(bool(busy or self.last_output))
        self.settings.setVisible(not busy)
        self.gpu_button.setVisible(bool(self.adapter and not self.gpu_installed and self.device.currentData() == "auto"))
        self.model_button.setVisible(bool(self.down) or (not ready and not self.proc))
        self.model_status.setVisible(bool(self.down) or (not ready and not self.proc))
        waiting = any(job.pending for job in self.queue.jobs)
        multiple = len(self.queue.jobs) > 1
        self.start.setVisible(not busy and (waiting or not multiple))
        job = self.queue.selected
        start_text = "开始处理队列" if multiple else "生成中文字幕"
        if not multiple and job and not job.pending:
            start_text = "重试此影片" if job.error else "重新生成字幕"
        self.start.setText(start_text)
        self.start.setToolTip("按队列从上到下处理，待处理影片共用当前设置。" if multiple else "")
        self.requeue_button.setVisible(not busy and multiple and bool(job and not job.pending))
        if not self.down:
            amount = f"{missing / 1e6:.1f} MB" if missing < 1e9 else f"{missing / 1e9:.2f} GB"
            self.model_status.setText("模型已就绪，可以离线使用。" if ready else
                                      f"待准备的模型约 {amount}，可暂停续传。")
            self.model_button.setText("模型已就绪" if ready else "下载模型")
        self.model_button.setEnabled(bool(self.down) or (not self.proc and not ready))
        self.start.setEnabled(bool((waiting or (job and not multiple)) and ready and not busy))
        for widget in (self.change_models, self.change_output, self.drop, self.mode, self.language, self.device, self.sound_labels):
            widget.setEnabled(not busy)
        self.queue.set_busy(busy)
        self.cancel.setText("暂停队列" if multiple else "暂停处理")
        self.cancel.setVisible(bool(self.proc))
        self.cancel.setEnabled(not self.cancelling)
        can_edit = not busy and bool((self.selected and self.selected.is_file()) or
                                     (not self.selected and self.prefs.value("lastReviewArgs")))
        self.edit_button.setVisible(can_edit)
        self.edit_button.setEnabled(can_edit)
        output = self.last_output
        self.open_output.setVisible(not busy and bool(output and output.is_file()))

    def pick_video(self):
        files, _ = QFileDialog.getOpenFileNames(self, "添加视频", "", FILTER)
        self.add_videos(Path(file) for file in files)

    def select(self, path):
        self.add_videos([path])

    def add_videos(self, files):
        return not (self.active_job or self.down or self.editor_busy) and self.queue.add(files)

    def show_job(self, *, keep_device=False):
        self.preview_language()
        if not keep_device:
            self.device_status.hide()
        job = self.queue.selected
        self.bar.setValue(1000 if self.completion else 0)
        if job is None:
            status = "请选择原视频。"
        elif job.error:
            status = "处理失败。\n" + job.error
        elif job.completion:
            result = job.completion
            sounds = result.get("sounds", 0)
            status = (f'已生成 {result["count"] - sounds} 条对白字幕、{sounds} 条声音标注。' if result["count"]
                      else "未检测到可确认的对白或声音，可直接观看原片。")
            if result.get("reviews"):
                status += f'  有 {result["reviews"]} 条待核对。'
            output = self.last_output
            status += "\n" + (output.name if output.is_file() else "成片文件已移动或删除，可重新生成。")
        else:
            status = "已加入队列。" if job.path.is_file() else "找不到原片。请检查原片位置或连接存储盘。"
        self.status.setText(status)
        self.refresh()

    def requeue(self):
        job = self.queue.selected
        if not job or self.active_job or self.down or self.editor_busy:
            return
        job.error = ""
        job.completion = job.options = None
        self.queue.commit()

    def dragEnterEvent(self, event):
        if not (self.active_job or self.down or self.editor_busy) and event.mimeData().hasUrls():
            if any(x.isLocalFile() and Path(x.toLocalFile()).is_file() for x in event.mimeData().urls()):
                event.acceptProposedAction()

    def dropEvent(self, event):
        files = (Path(x.toLocalFile()) for x in event.mimeData().urls() if x.isLocalFile())
        if self.add_videos(files):
            event.acceptProposedAction()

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

    def download(self, *, acceleration=False):
        if self.active_job or self.editor_busy:
            return
        if self.down:
            self.down.stop.set()
            self.model_button.setEnabled(False)
            self.status.setText("正在安全暂停，已写入的分块会保留。")
            return
        self.device_status.hide()
        self.down = ModelDownload(self.models, self, self.sound_labels.isChecked(), acceleration)
        self.down.changed.connect(self.download_progress)
        self.down.finished.connect(self.download_finished)
        self.bar.setValue(0)
        self.status.setText("正在连接 GitHub 下载加速组件…" if acceleration else "正在连接模型下载源…")
        self.model_button.setText("暂停下载")
        self.refresh()
        self.down.start()

    def download_progress(self, fraction, detail):
        self.bar.setValue(round(1000 * fraction))
        self.model_status.setText(detail)

    def download_finished(self):
        outcome, message = self.down.outcome
        if self.down.acceleration:
            self.gpu_installed = gpu_runtime.installed(gpu_runtime.storage())
        self.down.deleteLater()
        self.down = None
        self.refresh()
        self.status.setText(message)
        if self.closing:
            self.close()

    def process(self):
        if (self.active_job or self.down or self.editor_busy or
                not model_store.ready(self.models, self.sound_labels.isChecked())):
            return
        job = self.next_job()
        if job is None and len(self.queue.jobs) == 1:
            job = self.queue.selected
        if job:
            self.launch_job(job)

    def next_job(self):
        return next((job for job in self.queue.jobs if job.pending), None)

    def launch_job(self, job):
        self.active_job = job
        job.options = self.video_options()
        job.completion = None
        job.error = ""
        self.queue.save()
        self.queue.redraw(active=job)
        self.preview_language()
        self.run_result = self.staged = None
        self.cancelling = False
        self.failure = ""
        self.device_status.hide()
        self.buffer = b""
        self.stderr = b""
        try:
            self.workdir = tempfile.TemporaryDirectory(prefix="tingyi-job-")
        except OSError as error:
            job.error = f"无法创建字幕工作目录。\n{error}"
            self.finish_job(advance=False)
            return
        self.proc = QProcess(self)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("TEMP", self.workdir.name)
        env.insert("TMP", self.workdir.name)
        self.proc.setProcessEnvironment(env)
        self.proc.setProgram(str(ROOT / "runtime" / "python.exe"))
        self.proc.setArguments(self.worker_args(job.path, job.options))
        self.proc.readyReadStandardOutput.connect(self.read_worker)
        self.proc.readyReadStandardError.connect(self.read_errors)
        self.proc.finished.connect(self.finished)
        self.proc.errorOccurred.connect(self.failed_start)
        self.bar.setValue(0)
        self.status.setText("正在启动字幕引擎…")
        self.refresh()
        self.proc.start()

    def video_options(self):
        return VideoOptions(self.language.currentData(), self.mode.currentData(), self.sound_labels.isChecked(),
                            self.output_dir)

    def worker_args(self, source=None, options=None):
        options = options or self.video_options()
        args = ["-B", str(ROOT / "app" / "win_worker.py"), str(source or self.selected), "--models", str(self.models),
                "--language", options.language, "--subtitle-mode", options.subtitle_mode,
                "--device", self.device.currentData()]
        if not options.sound_labels:
            args.append("--no-sound-labels")
        if options.output_dir:
            args.extend(["--output-dir", options.output_dir])
        return args

    def open_editor(self):
        if self.active_job or self.down or self.closing:
            return
        job = self.queue.selected
        if job:
            args = self.worker_args(job.path, job.options)
        else:
            args = json.loads(self.prefs.value("lastReviewArgs"))
            args[1] = str(ROOT / "app" / "win_worker.py")
            if "--device" in args:
                args[args.index("--device") + 1] = self.device.currentData()
            else:
                args.extend(["--device", self.device.currentData()])
        if self.editor_proc and self.editor_args == args:
            if self.editor_url:
                self.show_review(self.editor_url)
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
                    self.refresh()
                if "editor_url" in event:
                    self.editor_url = event["editor_url"]
                    self.show_review(self.editor_url)
                if "error" in event:
                    self.status.setText(event["error"])
        def done(*_):
            read()
            if self.editor_proc is child:
                self.editor_proc, self.editor_url, self.editor_busy = None, "", False
                if self.closing and not self.proc and not self.down:
                    self.close()
                else:
                    self.refresh()
            child.deleteLater()
        child.readyReadStandardOutput.connect(read)
        child.finished.connect(done)
        child.errorOccurred.connect(lambda e: self.status.setText(child.errorString()) if e == QProcess.ProcessError.FailedToStart else None)
        child.start()

    def show_review(self, url):
        address = QUrl(url)
        if address.scheme() != "http" or address.host() != "127.0.0.1":
            self.status.setText("校对页地址无效。请重新打开影片。")
            return
        if self.review is None:
            self.monitor.stop()
            self.review = ReviewPane(address, self.leave_review, self.pages)
            self.review.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
            self.pages.addWidget(self.review)
        self.pages.setCurrentWidget(self.review)

    def leave_review(self):
        self.pages.setCurrentIndex(0)
        self.pages.removeWidget(self.review)
        self.review.deleteLater()
        self.review = None
        self.edit_button.setFocus()

    def read_worker(self):
        self.buffer += bytes(self.proc.readAllStandardOutput())
        while b"\n" in self.buffer:
            data, self.buffer = self.buffer.split(b"\n", 1)
            try:
                item = json.loads(data.decode("utf-8").strip())
            except (ValueError, UnicodeError):
                continue
            if "stage" in item and not self.cancelling:
                self.status.setText(item["stage"] + "   " + item.get("detail", ""))
                self.bar.setValue(round(1000 * item["fraction"]))
            elif "output" in item:
                self.run_result = item
            elif "staging_dir" in item:
                self.staged = Path(item["staging_dir"])
            elif "device_status" in item:
                self.device_status.setText(item["device_status"])
                self.device_status.show()
            elif "error" in item:
                self.failure = item["error"]

    def read_errors(self):
        self.stderr = (self.stderr + bytes(self.proc.readAllStandardError()))[-6000:]

    def failed_start(self, error):
        if self.proc and error == QProcess.ProcessError.FailedToStart:
            self.failure = self.proc.errorString()
            self.finished(-1, startup_failed=True)

    def finished(self, code, *_, startup_failed=False):
        if not self.proc:
            return
        job = self.active_job
        self.read_worker()
        self.read_errors()
        self.proc.blockSignals(True)
        self.proc.deleteLater()
        self.proc = None
        if code == 0 and self.run_result and Path(self.run_result["output"]).is_file():
            job.completion = self.run_result
            self.prefs.setValue("lastReviewArgs", json.dumps(self.worker_args(job.path, job.options), ensure_ascii=False))
        elif not self.cancelling:
            job.error = self.failure or self.stderr.decode("utf-8", "replace")[-500:] or f"字幕引擎退出（{code}）。"
        if self.staged and self.staged.name.startswith(".subtitle-"):
            requested = Path(job.options.output_dir) if job.options.output_dir else job.path.parent
            permitted = {job.path.parent, requested, Path.home() / "Videos" / "听译字幕"}
            if self.staged.parent in permitted:
                shutil.rmtree(self.staged, ignore_errors=True)
        try:
            self.workdir.cleanup()
        except OSError:
            pass
        self.workdir = None
        self.finish_job(advance=not (self.cancelling or startup_failed))

    def finish_job(self, *, advance):
        self.active_job = None
        self.queue.save()
        if self.closing:
            self.close()
            return
        job = self.next_job() if advance else None
        if job:
            self.launch_job(job)
            return
        self.queue.redraw()
        self.show_job(keep_device=True)
        if self.cancelling:
            self.status.setText("已暂停。再次开始会从已保存的进度继续。")

    def cancel_job(self):
        if self.proc:
            self.cancelling = True
            self.cancel.setEnabled(False)
            self.status.setText("正在暂停处理…")
            self.proc.kill()

    def reveal(self):
        if self.last_output:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.last_output.parent)))

    def closeEvent(self, event):
        if self.review and not self.closing and not self.review_close_allowed:
            event.ignore()
            def confirmed():
                self.review_close_allowed = True
                self.close()
                self.review_close_allowed = False
            self.review.confirm_leave(confirmed)
            return
        if self.proc or self.down or self.editor_busy:
            if not self.closing:
                result = QMessageBox.question(self, "退出听译字幕", "要停止当前任务并退出吗？队列顺序和已保存的字幕及下载进度会保留。")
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
        self.monitor.shutdown()
        event.accept()


def application():
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    font = QFontDatabase.addApplicationFont(str(ROOT / "fonts" / "subtitle.otf"))
    families = QFontDatabase.applicationFontFamilies(font)
    app.setFont(QFont(families[0] if families else "Microsoft YaHei UI", 10))
    app.setStyleSheet("""
      QWidget {color:#e5e8e4;background:#263036;}
      QLabel,QCheckBox {background:transparent;}
      QLabel#brand {font-size:17px;font-weight:650;}
      QLabel#title {font-size:23px;font-weight:650;padding-bottom:3px;}
      QLabel#sub,QLabel#footer,QLabel#fileName {color:#bdc8c6;}
      QLabel#footer {border-top:1px solid #505d62;padding:8px 22px;}
      QFrame#monitor {border-top:1px solid #505d62;}
      QScrollArea#inspector {border:0;border-left:1px solid #505d62;border-top:1px solid #505d62;}
      QWidget#panel,QWidget#panel QWidget {background:#303b42;}
      QPushButton,QComboBox,QLineEdit,QWidget#panel QPushButton,QWidget#panel QComboBox,QWidget#panel QLineEdit {
        border:1px solid #58666b;border-radius:6px;padding:6px 10px;background:#363f46;}
      QPushButton:hover,QWidget#panel QPushButton:hover {background:#444f54;border-color:#93a5a7;}
      QPushButton:focus,QComboBox:focus,QLineEdit:focus,QWidget#panel QPushButton:focus,QWidget#panel QComboBox:focus {border:2px solid #c1cfc5;}
      QPushButton#screen {background:#20292e;border:1px dashed #58666b;color:#c1cfc5;font-size:17px;}
      QPushButton#screen:focus {border:2px solid #c1cfc5;}
      QPushButton#play,QWidget#panel QPushButton#primary {background:#c6d3c9;color:#23342c;border:0;font-weight:650;}
      QPushButton#play {border-radius:16px;padding:0;}
      QWidget#panel QPushButton#link {background:transparent;border:0;color:#c6d3c9;padding:3px 0;}
      QPushButton:disabled,QWidget#panel QPushButton:disabled,QWidget#panel QPushButton#primary:disabled {color:#99a4a4;background:#384348;}
      QProgressBar {background:#273136;color:#e5e8e4;border:1px solid #505d62;text-align:center;border-radius:4px;min-height:17px;}
      QProgressBar::chunk {background:#596f67;border-radius:3px;}
      QComboBox QAbstractItemView {color:#e5e8e4;background:#303b42;selection-background-color:#495952;}
      QWidget#panel QListWidget#videoQueue {background:#273136;border:1px solid #505d62;border-radius:5px;}
      QListWidget#videoQueue::item {padding:5px 8px;}
      QListWidget#videoQueue::item:selected {color:#edf0eb;background:#465951;}
      QCheckBox::indicator {width:16px;height:16px;}
    """)
    return app


if __name__ == "__main__":
    app = application()
    try:
        APP_DATA.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        QMessageBox.warning(None, "听译字幕", f"无法访问保存处理队列的目录。\n{error}")
        sys.exit(1)
    lock = QLockFile(str(APP_DATA / "video-queue.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock():
        message = ("请在已打开的听译字幕窗口中使用处理队列。" if lock.error() == QLockFile.LockError.LockFailedError
                   else "无法在本机保存处理队列。请检查当前用户的文件夹权限。")
        QMessageBox.information(None, "听译字幕", message)
        sys.exit(1)
    window = Studio()
    if len(sys.argv) > 1:
        window.add_videos(Path(file) for file in sys.argv[1:])
    window.show()
    code = app.exec()
    lock.unlock()
    sys.exit(code)
