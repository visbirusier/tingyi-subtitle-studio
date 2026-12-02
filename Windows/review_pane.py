from PySide6.QtCore import Qt
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget


class ReviewPane(QWidget):
    def __init__(self, address, go_back, parent):
        super().__init__(parent)
        # Give the web renderer its own native surface inside the existing desktop window.
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors)
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        self.checking = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        bar = QHBoxLayout()
        bar.setContentsMargins(12, 5, 12, 5)
        back = QPushButton("← 返回影片")
        back.clicked.connect(lambda: self.confirm_leave(go_back))
        bar.addWidget(back)
        bar.addStretch()
        self.error = QLabel("校对页暂时无法载入。请返回影片后重试。")
        self.error.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.error.hide()
        layout.addLayout(bar)
        layout.addWidget(self.error)
        self.web = QWebEngineView(self)
        layout.addWidget(self.web, 1)
        self.web.loadFinished.connect(lambda ok: self.error.setVisible(not ok))

        self.web.setUrl(address)

    def confirm_leave(self, proceed):
        if self.checking:
            return
        self.checking = True

        def checked(state):
            self.checking = False
            if state == "dirty" and QMessageBox.question(
                self, "离开对白校对", "这句有尚未保存的修改。要放弃修改并离开吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
            proceed()

        self.web.page().runJavaScript("typeof dirty !== 'undefined' && dirty ? 'dirty' : 'clean'", checked)
