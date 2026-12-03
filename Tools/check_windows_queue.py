"""Exercise queue ordering, process exit, pause and reopen in the installed Windows UI."""
from pathlib import Path
import tempfile
import textwrap
import time
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import QMimeData, QProcess, QSettings, QUrl

import main


WORKER = textwrap.dedent('''\
    import json
    from pathlib import Path
    import sys
    import time

    source = Path(sys.argv[1])
    checkpoint = source.with_suffix('.checkpoint')
    with source.with_name('trace.txt').open('a', encoding='utf-8') as log:
        log.write(f"start {source.stem}\\n")
    if source.stem == 'first' and not checkpoint.exists():
        checkpoint.touch()
        time.sleep(120)
    if source.stem == 'broken' and not checkpoint.exists():
        print(json.dumps({'error': 'sample could not be opened'}), flush=True)
        sys.exit(1)
    output = source.with_suffix('.result.mp4')
    output.write_text(source.stem)
    with source.with_name('trace.txt').open('a', encoding='utf-8') as log:
        log.write(f"end {source.stem}\\n")
    print(json.dumps({'output': str(output), 'count': 1, 'sounds': 0, 'reviews': 0}), flush=True)
''')


def check():
    app = main.application()

    def wait(done, window):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            app.processEvents()
            if done():
                return
            time.sleep(.03)
        raise AssertionError(window.status.text())

    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        worker = folder / 'worker.py'
        worker.write_text(WORKER, encoding='utf-8')
        first, broken, last, removed = [folder / f'{stem}.mp4' for stem in ('first', 'broken', 'last', 'removed')]
        for file in (first, broken, last, removed):
            file.touch()
        trace = folder / 'trace.txt'
        prefs_file = str(folder / 'queue.ini')

        class CheckStudio(main.Studio):
            def worker_args(self, source=None, options=None):
                result = super().worker_args(source, options)
                result[1] = str(worker)
                return result

        def read_trace():
            return trace.read_text(encoding='utf-8').splitlines() if trace.is_file() else []

        def studio():
            prefs = QSettings(prefs_file, QSettings.Format.IniFormat)
            with patch.object(main, 'QSettings', return_value=prefs):
                return CheckStudio()

        with patch.object(main.model_store, 'required_files', return_value=[]):
            window = studio()
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(p)) for p in (last, broken, first, last)])
            accepted = []
            drop = SimpleNamespace(mimeData=lambda: mime, acceptProposedAction=lambda: accepted.append(True))
            window.dropEvent(drop)
            assert accepted and len(window.queue.jobs) == 3
            window.select(removed)
            window.queue.remove.click()
            assert removed.is_file() and len(window.queue.jobs) == 3
            window.queue.view.setCurrentRow(2)
            window.queue.up.click()
            window.queue.up.click()
            window.queue.down.click()
            window.queue.up.click()
            window.queue.view.setCurrentRow(2)
            window.queue.up.click()
            assert [job.path for job in window.queue.jobs] == [first, broken, last]

            window.queue.view.setCurrentRow(2)
            window.start.click()
            wait(lambda: first.with_suffix('.checkpoint').exists(), window)
            assert window.active_job.path == first and window.proc is not None
            assert not window.queue.up.isEnabled() and not window.queue.add_button.isEnabled()
            window.cancel.click()
            wait(lambda: window.proc is None, window)
            assert read_trace() == ['start first'] and all(job.pending for job in window.queue.jobs)
            assert window.close()

            window = studio()
            assert [job.path for job in window.queue.jobs] == [first, broken, last]
            assert window.proc is None
            window.start.click()
            wait(lambda: window.proc is None, window)
            assert read_trace() == ['start first', 'start first', 'end first', 'start broken', 'start last', 'end last']
            initial, failed, final = window.queue.jobs
            assert initial.completion and failed.error == 'sample could not be opened' and final.completion
            assert window.last_output == last.with_suffix('.result.mp4')
            window.queue.view.setCurrentRow(0)
            assert window.last_output == first.with_suffix('.result.mp4')

            window.queue.view.setCurrentRow(1)
            broken.with_suffix('.checkpoint').touch()
            window.requeue_button.click()
            window.start.click()
            wait(lambda: window.proc is None, window)
            assert all(job.completion for job in window.queue.jobs)
            assert read_trace()[-2:] == ['start broken', 'end broken']
            assert read_trace().count('start last') == 1
            for row in (0, 1, 2):
                window.queue.view.setCurrentRow(row)
            assert window.close()
            assert all(process.state() == QProcess.ProcessState.NotRunning
                       for process in window.monitor.findChildren(QProcess))
    print('Verified multi-file import, reordering, sequential subprocesses, pause/reopen and retry.')


if __name__ == '__main__':
    check()
