"""Exercise the installed Windows application with its bundled Python and no models."""
import os
from pathlib import Path
import subprocess
import tempfile
import time
from unittest.mock import patch

import main
from media import probe
from project import Project, project_path
from timing import Cue, RATE
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QMessageBox, QPushButton


def main_check():
    app = main.application()

    def wait(check):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            app.processEvents()
            if check():
                return
            time.sleep(.03)
        raise TimeoutError("Window operation did not finish")

    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        os.environ["TINGYI_PROJECTS_DIR"] = str(folder / "projects")
        movie = folder / "窗口尺寸.mp4"
        subprocess.run([main.ROOT / "native" / "ffmpeg.exe", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=teal:s=320x180:d=2", "-f", "lavfi", "-i", "sine=d=2", "-shortest", str(movie)],
                       check=True)
        project_dir = project_path(movie.resolve(), "Japanese", probe(movie, "Japanese").audio)
        project_dir.mkdir(parents=True)
        with Project(project_dir) as project:
            project.init_lines([Cue(.2, 1.1, "こんにちは。")])
            project.pcm.write_bytes(bytes(2 * RATE * 2))
        prefs = QSettings(str(folder / "qa.ini"), QSettings.Format.IniFormat)
        with patch.object(main, "QSettings", return_value=prefs):
            window = main.Studio()
        window.show()
        window.select(movie)
        wait(lambda: window.monitor.child is None)
        handle = window.winId()

        def script(code):
            result = []
            window.review.web.page().runJavaScript(code, result.append)
            wait(lambda: bool(result))
            return result[0]

        for width, height, maximize in ((970, 635, False), (560, 500, False), (0, 0, True)):
            if maximize:
                window.showMaximized()
            else:
                window.resize(width, height)
            wait(lambda: window.isMaximized() == maximize and (maximize or window.width() == width))
            bounds = window.frameGeometry()
            window.storage_button.click()
            app.processEvents()
            assert window.frameGeometry() == bounds
            window.edit_button.click()
            wait(lambda: window.review is not None)
            wait(lambda: script("document.getElementById('source')?.value") == "こんにちは。")
            assert window.frameGeometry() == bounds, (bounds.getRect(), window.frameGeometry().getRect())
            assert window.winId() == handle, (handle, window.winId())
            assert window.isMaximized() == maximize
            if width == 970:
                window.resize(880, 590)
                wait(lambda: window.width() == 880)
                bounds = window.frameGeometry()
            back = window.review.findChild(QPushButton)
            assert back.text() == "← 返回影片"
            script("""{
                const field = document.getElementById('chinese');
                field.value = '测试。';
                field.dispatchEvent(new Event('input'));
            }""")
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as confirm:
                back.click()
                wait(lambda: confirm.called)
            assert window.review is not None and script("document.getElementById('chinese').value") == "测试。"
            script("document.getElementById('save').click()")
            wait(lambda: script("typeof dirty !== 'undefined' && !dirty ? 'saved' : ''") == "saved")
            back.click()
            wait(lambda: window.review is None)
            assert window.frameGeometry() == bounds and window.isMaximized() == maximize
            assert window.winId() == handle
            print("Main → review → main:", bounds.getRect(), "maximized:", maximize, flush=True)
        with Project(project_dir) as project:
            assert project.rows()[0]["chinese"] == "测试。"
        assert window.close()


if __name__ == "__main__":
    main_check()
