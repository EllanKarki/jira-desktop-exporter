"""'Export users' dialog: every Jira user with their groups and project roles."""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from jira_exporter.jira_client import Cancelled, JiraClient, JiraError
from jira_exporter.timing import ExportTimer
from jira_exporter.user_export import collect, write_users_xlsx


class UsersWorker(QObject):
    """Reads users, groups and roles, then writes the file.

    Runs on a daemon Python thread, like the report workers, so a slow Jira
    request can't hold up the app when it quits."""

    log = Signal(str)
    progress = Signal(str, int, int)  # what, done, total (0 = unknown)
    finished = Signal(int, int, str)  # users, role rows, path
    failed = Signal(str)

    def __init__(self, client: JiraClient, out_path: Path):
        super().__init__()
        self.client, self.out_path = client, out_path
        self.cancelled = False
        self._lines: list[str] = []

    def _say(self, text: str):
        self._lines.append(f"{datetime.now():%H:%M:%S}  {text}")
        self.log.emit(text)

    def run(self):
        timer = ExportTimer(self._say)
        self.client.track_time(timer)
        self.client.notify_waits(lambda s: self._say(
            f"Jira asked the app to slow down; waiting {s:.0f} s before trying again..."),
            self._say)
        error, result = None, None
        try:
            report = collect(self.client, self._say, self.progress.emit,
                             lambda: self.cancelled, timer.step)
            count = write_users_xlsx(self.out_path, report)
            timer.step(f"Saved {self.out_path.name}")
            result = (count, len(report.roles))
        except Cancelled:
            error = "Cancelled; no file was written."
        except JiraError as exc:
            error = str(exc)
        except PermissionError:
            error = f"Cannot write {self.out_path}. Is it open in Excel?"
        except Exception as exc:  # keep the dialog alive on anything unexpected
            error = f"Unexpected error: {exc}"
        finally:
            self.client.track_time(None)
            self.client.notify_waits(None)
            if error:
                self._lines.append(f"{datetime.now():%H:%M:%S}  Error: {error}")
            timer.summary()
            self._write_timing_log()
        if error:
            self.failed.emit(error)
        else:
            self.finished.emit(*result, str(self.out_path))

    def _write_timing_log(self):
        path = self.out_path.with_name(self.out_path.stem + "-timing.log")
        head = [f"Jira user export timing log, {datetime.now():%Y-%m-%d %H:%M}",
                f"Jira: {self.client.base_url} ({self.client.deployment})", ""]
        try:
            path.write_text("\n".join(head + self._lines) + "\n", encoding="utf-8")
        except OSError as exc:
            self.log.emit(f"Could not save the timing log to {path}: {exc}")
        else:
            self.log.emit(f"Timing log saved to {path}")


class UsersDialog(QDialog):
    def __init__(self, client: JiraClient, settings: QSettings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Export Users")
        self.resize(720, 480)
        self.client, self.settings = client, settings
        self._worker: UsersWorker | None = None

        stamp = datetime.now().strftime("%Y%m%d")
        folder = Path(settings.value("users_dir", str(Path.home())))
        self.out_path = QLineEdit(str(folder / f"jira_users_{stamp}.xlsx"))
        self.browse = QPushButton("Browse...")
        self.browse.clicked.connect(self._pick_output)
        out_row = QHBoxLayout()
        out_row.addWidget(self.out_path, 1)
        out_row.addWidget(self.browse)
        form = QFormLayout()
        form.addRow("Save to", out_row)

        note = QLabel("Exports every user (active and inactive) with their groups and "
                      "project roles. This makes one request per group and per project "
                      "role, so on a large Jira it can take a while. Jira admin rights "
                      "are needed to see all users, groups and roles.")
        note.setWordWrap(True)

        self.export_btn = QPushButton("Export to Excel")
        self.export_btn.clicked.connect(self.start)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel)
        btns = QHBoxLayout()
        btns.addWidget(self.export_btn)
        btns.addWidget(self.cancel_btn)
        btns.addStretch(1)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress_label = QLabel()
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)

        box = QVBoxLayout(self)
        box.addWidget(note)
        box.addLayout(form)
        box.addLayout(btns)
        box.addWidget(self.progress)
        box.addWidget(self.progress_label)
        box.addWidget(self.log, 1)

    def _pick_output(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save users to", self.out_path.text(),
                                              "Excel (*.xlsx)")
        if path:
            if not path.lower().endswith(".xlsx"):
                path += ".xlsx"
            self.out_path.setText(path)

    def start(self):
        if self._worker is not None:
            return
        out = Path(self.out_path.text()).expanduser()
        if out.suffix.lower() != ".xlsx":
            out = out.with_name(out.name + ".xlsx")
        if not out.parent.is_dir():
            QMessageBox.critical(self, "Folder missing", f"Folder does not exist: {out.parent}")
            return
        self.settings.setValue("users_dir", str(out.parent))
        _prune()
        worker = UsersWorker(self.client, out)
        worker.log.connect(self._on_log)
        worker.progress.connect(self._on_progress)
        worker.finished.connect(self._on_finished)
        worker.failed.connect(self._on_failed)
        thread = threading.Thread(target=worker.run, daemon=True, name="export-users")
        _WORKERS.add((thread, worker))
        self._worker = worker
        self.log.clear()
        self.progress.setRange(0, 0)
        self.progress_label.setText("Starting...")
        self._busy(True)
        thread.start()

    def _busy(self, busy: bool):
        for w in (self.out_path, self.browse, self.export_btn):
            w.setEnabled(not busy)
        self.cancel_btn.setEnabled(busy)

    def _cancel(self):
        if self._worker is not None:
            self._worker.cancelled = True
            self.cancel_btn.setEnabled(False)
            self.progress_label.setText("Cancelling after the request in flight...")

    def _on_log(self, text: str):
        if self.sender() is self._worker:
            self.log.appendPlainText(text)

    def _on_progress(self, what: str, done: int, total: int):
        if self.sender() is not self._worker:
            return
        if total > 0:
            self.progress.setRange(0, total)
            self.progress.setValue(done)
            self.progress_label.setText(f"{what}: {done} of {total}")
        else:
            self.progress.setRange(0, 0)
            self.progress_label.setText(f"{what}: {done}")

    def _done(self):
        self._worker = None
        self._busy(False)
        self.progress.setRange(0, 1)

    def _on_finished(self, users: int, roles: int, path: str):
        if self.sender() is not self._worker:
            return
        self._done()
        self.progress.setValue(1)
        text = f"Done: {users} users and {roles} project role entries saved to {path}"
        self.progress_label.setText(f"Done: {users} users")
        self.log.appendPlainText(text)

    def _on_failed(self, msg: str):
        if self.sender() is not self._worker:
            return
        self._done()
        self.progress.setValue(0)
        self.progress_label.setText("Export stopped")
        self.log.appendPlainText(f"Error: {msg}")

    def reject(self):
        if self._worker is not None:
            self._worker.cancelled = True  # stops after the request in flight
        self._worker = None
        super().reject()


_WORKERS: set[tuple[threading.Thread, UsersWorker]] = set()


def _prune():
    for entry in [e for e in _WORKERS if not e[0].is_alive()]:
        _WORKERS.discard(entry)
