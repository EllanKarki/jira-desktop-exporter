"""'Export users' dialog: every Jira user with their groups and project roles."""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from jira_exporter.jira_client import Cancelled, JiraClient, JiraError
from jira_exporter.timing import ExportTimer
from jira_exporter.user_export import collect, write_users_xlsx


class MultiPicker(QPushButton):
    """A drop-down list with a tick box per item and a search box on top.

    Typing in the search box shows only the items whose text contains what was typed.
    The first item, "All ...", is ticked when nothing else is; clicking it unticks
    everything. The list stays open while you tick; the button shows what is ticked."""

    def __init__(self, all_label: str, noun: str, parent=None):
        super().__init__(parent)
        self.all_label, self.noun = all_label, noun
        self.setStyleSheet("text-align: left; padding: 3px 8px;")
        self.popup = QFrame(self, Qt.Popup)
        self.popup.setFrameShape(QFrame.StyledPanel)
        self.search = QLineEdit(self.popup)
        self.search.setPlaceholderText(f"Type to search {noun}...")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        self.search.returnPressed.connect(self._toggle_first_match)
        self.list = QListWidget(self.popup)
        self.list.itemClicked.connect(self._pressed)
        self.list.itemActivated.connect(self._pressed)
        box = QVBoxLayout(self.popup)
        box.setContentsMargins(4, 4, 4, 4)
        box.addWidget(self.search)
        box.addWidget(self.list)
        self.clicked.connect(self.show_popup)
        self.set_items([])

    def set_items(self, items: list[tuple[str, str]], checked: list[str] | None = None):
        """`items` = (value, label) pairs; `checked` = the values to tick."""
        self.list.clear()
        wanted = set(checked or [])
        for value, label in [("", self.all_label)] + list(items):
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, value)
            # Not user-checkable: a click anywhere on the row toggles it, once.
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            item.setCheckState(Qt.Checked if value and value in wanted else Qt.Unchecked)
            self.list.addItem(item)
        self._filter(self.search.text())
        self._fix_all()

    def count(self) -> int:
        """Rows in the list, the "All" row included."""
        return self.list.count()

    def _rows(self) -> list[QListWidgetItem]:
        return [self.list.item(r) for r in range(1, self.list.count())]

    def set_checked(self, values: list[str]):
        wanted = set(values)
        for item in self._rows():
            item.setCheckState(Qt.Checked if item.data(Qt.UserRole) in wanted else Qt.Unchecked)
        self._fix_all()

    def checked(self) -> list[str]:
        """The ticked values; empty means all."""
        return [i.data(Qt.UserRole) for i in self._rows() if i.checkState() == Qt.Checked]

    def visible_labels(self) -> list[str]:
        """The item labels the search leaves showing (not the "All" row)."""
        return [i.text() for i in self._rows() if not i.isHidden()]

    def _filter(self, text: str):
        needle = text.strip().lower()
        for item in self._rows():
            item.setHidden(bool(needle) and needle not in item.text().lower())

    def _toggle_first_match(self):
        """Enter in the search box ticks or unticks the first item showing."""
        shown = [i for i in self._rows() if not i.isHidden()]
        if self.search.text().strip() and shown:
            self._pressed(shown[0])

    def _pressed(self, item: QListWidgetItem):
        if self.list.row(item) == 0:
            for i in self._rows():
                i.setCheckState(Qt.Unchecked)
        else:
            item.setCheckState(Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked)
        self._fix_all()

    def _fix_all(self):
        if self.list.count():
            self.list.item(0).setCheckState(Qt.Unchecked if self.checked() else Qt.Checked)
        text = self.summary()
        self.setText(text + "  \u25be")
        self.setToolTip(text)

    def summary(self) -> str:
        labels = [i.text() for i in self._rows() if i.checkState() == Qt.Checked]
        if not labels:
            return self.all_label
        if len(labels) <= 3:
            return ", ".join(labels)
        return f"{len(labels)} {self.noun} selected"

    def show_popup(self):
        self.search.clear()
        width = max(self.width(), 320)
        rows = min(max(self.list.count(), 4), 14)
        self.popup.resize(width, self.search.sizeHint().height()
                          + rows * max(self.list.sizeHintForRow(0), 18) + 20)
        self.popup.move(self.mapToGlobal(self.rect().bottomLeft()))
        self.popup.show()
        self.search.setFocus()


class ChoicesLoader(QObject):
    """Reads the project and role lists for the pickers, off the GUI thread."""

    loaded = Signal(object, object, str)  # projects, roles, problem

    def __init__(self, client: JiraClient):
        super().__init__()
        self.client = client

    def run(self):
        projects, roles, problems = [], [], []
        try:
            projects = self.client.all_projects()
        except Exception as exc:  # JiraError, or anything unexpected: keep the dialog
            problems.append(f"Could not list projects: {exc}")
        try:
            roles = self.client.all_roles()
        except Exception as exc:
            problems.append(f"Could not list project roles: {exc}")
        self.loaded.emit(projects, roles, "\n".join(problems))


class UsersWorker(QObject):
    """Reads users, groups and roles, then writes the file.

    Runs on a daemon Python thread, like the report workers, so a slow Jira
    request can't hold up the app when it quits."""

    log = Signal(str)
    progress = Signal(str, int, int)  # what, done, total (0 = unknown)
    finished = Signal(int, int, str)  # users, role rows, path
    failed = Signal(str)

    def __init__(self, client: JiraClient, out_path: Path,
                 projects: list[str] | None = None, roles: list[str] | None = None,
                 include_groups: bool = True, include_roles: bool = True):
        super().__init__()
        self.client, self.out_path = client, out_path
        self.include_groups, self.include_roles = include_groups, include_roles
        # The project and role filters only make sense when roles are read.
        self.projects = (projects or []) if include_roles else []
        self.roles = (roles or []) if include_roles else []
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
            if self.projects or self.roles:
                self._say("Projects: " + (", ".join(self.projects) or "all")
                          + "; roles: " + (", ".join(self.roles) or "all"))
            report = collect(self.client, self._say, self.progress.emit,
                             lambda: self.cancelled, timer.step,
                             self.projects, self.roles,
                             self.include_groups, self.include_roles)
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
        self._loader: ChoicesLoader | None = None

        stamp = datetime.now().strftime("%Y%m%d")
        folder = Path(settings.value("users_dir", str(Path.home())))
        self.out_path = QLineEdit(str(folder / f"jira_users_{stamp}.xlsx"))
        self.browse = QPushButton("Browse...")
        self.browse.clicked.connect(self._pick_output)
        out_row = QHBoxLayout()
        out_row.addWidget(self.out_path, 1)
        out_row.addWidget(self.browse)
        self.projects = MultiPicker("All projects", "projects")
        self.roles = MultiPicker("All roles", "roles")
        for picker in (self.projects, self.roles):
            picker.setEnabled(False)
            picker.setMinimumWidth(320)
        self.include_groups = QCheckBox("Groups")
        self.include_roles = QCheckBox("Project roles")
        self.include_groups.setChecked(_flag(settings.value("users_include_groups")))
        self.include_roles.setChecked(_flag(settings.value("users_include_roles")))
        self.include_roles.toggled.connect(lambda _: self._enable_pickers())
        include_row = QHBoxLayout()
        include_row.addWidget(self.include_groups)
        include_row.addWidget(self.include_roles)
        include_row.addStretch(1)
        form = QFormLayout()
        form.addRow("Include", include_row)
        form.addRow("Projects", self.projects)
        form.addRow("Project roles", self.roles)
        form.addRow("Save to", out_row)

        note = QLabel("Exports every user (active and inactive), with their groups and "
                      "project roles when those are ticked. Untick one to leave it out "
                      "and skip reading it from Jira. Pick projects or roles to list "
                      "only the users who hold those roles in those projects. This makes "
                      "one request per group and per project role, so on a large Jira "
                      "it can take a while. Jira admin rights are needed to see all "
                      "users, groups and roles.")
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
        self._load_choices()

    def _load_choices(self):
        self.progress_label.setText("Loading projects and roles...")
        loader = ChoicesLoader(self.client)
        loader.loaded.connect(self._on_choices)
        thread = threading.Thread(target=loader.run, daemon=True, name="users-choices")
        _WORKERS.add((thread, loader))
        self._loader = loader
        thread.start()

    def _on_choices(self, projects: list, roles: list, problem: str):
        if self.sender() is not self._loader:
            return
        self._loader = None
        saved_p = _list(self.settings.value("users_projects"))
        saved_r = _list(self.settings.value("users_roles"))
        items = sorted(((p.get("key", ""), f"{p.get('key', '')} - {p.get('name', '')}")
                        for p in projects if p.get("key")), key=lambda kv: kv[0])
        self.projects.set_items(items, saved_p)
        names = sorted({r.get("name", "") for r in roles if r.get("name")}, key=str.lower)
        self.roles.set_items([(n, n) for n in names], saved_r)
        self._enable_pickers()
        self.progress_label.setText("")
        if problem:
            self.log.appendPlainText(f"Warning: {problem}")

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
        projects, roles = self.projects.checked(), self.roles.checked()
        groups_on, roles_on = self.include_groups.isChecked(), self.include_roles.isChecked()
        self.settings.setValue("users_include_groups", groups_on)
        self.settings.setValue("users_include_roles", roles_on)
        if self._loader is None:  # don't forget a saved choice the lists never showed
            self.settings.setValue("users_projects", projects)
            self.settings.setValue("users_roles", roles)
        _prune()
        worker = UsersWorker(self.client, out, projects, roles, groups_on, roles_on)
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
        for w in (self.out_path, self.browse, self.export_btn,
                  self.include_groups, self.include_roles):
            w.setEnabled(not busy)
        self._enable_pickers(busy)
        self.cancel_btn.setEnabled(busy)

    def _enable_pickers(self, busy: bool | None = None):
        """The pickers work once their lists are loaded, while no export runs, and
        only when Project roles is ticked (they filter by role)."""
        if busy is None:
            busy = self._worker is not None
        on = not busy and self._loader is None and self.include_roles.isChecked()
        for picker in (self.projects, self.roles):
            picker.setEnabled(on)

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


_WORKERS: set[tuple[threading.Thread, QObject]] = set()


def _list(value) -> list[str]:
    """A list saved in QSettings: may come back as a list, one string, or None."""
    if not value:
        return []
    return [value] if isinstance(value, str) else [str(v) for v in value]


def _flag(value, default: bool = True) -> bool:
    """A tick saved in QSettings: may come back as a bool, "true"/"false", or None."""
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def _prune():
    for entry in [e for e in _WORKERS if not e[0].is_alive()]:
        _WORKERS.discard(entry)
