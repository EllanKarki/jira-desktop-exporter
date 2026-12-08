"""Export users: every user with their groups and project roles, on two sheets."""
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from openpyxl import load_workbook

from jira_exporter.jira_client import CLOUD, Cancelled, Credentials, JiraClient
from jira_exporter.user_export import (
    ROLE_COLUMNS, USER_COLUMNS, collect, write_users_xlsx)


def client(srv, cloud=False):
    return JiraClient(Credentials(f"http://127.0.0.1:{srv.server_address[1]}", "alice",
                                  "secret", deployment=CLOUD if cloud else "datacenter"))


def _sheets(path):
    wb = load_workbook(path)
    return ([[c.value for c in r] for r in wb["Users"].iter_rows()],
            [[c.value for c in r] for r in wb["Project roles"].iter_rows()])


def _export(srv, tmp_path, cloud=False):
    said = []
    report = collect(client(srv, cloud), said.append)
    out = tmp_path / "users.xlsx"
    n = write_users_xlsx(out, report)
    users, roles = _sheets(out)
    return n, users, roles, said, report


def test_data_center_users_groups_and_roles(jira_server, tmp_path):
    n, users, roles, said, report = _export(jira_server, tmp_path)
    assert n == 4 and not report.warnings
    assert users[0] == USER_COLUMNS
    assert users[1:] == [
        ["alice", "Alice A", "alice@example.com", "Active", "jira-admins, jira-devs",
         "ABC: Developers (via group jira-devs), XYZ: Developers"],
        ["bob", "Bob B", "bob@example.com", "Inactive", None, "ABC: Developers"],
        ["carol", "Carol C", None, "Active", None, "ABC: Users"],
        # Not returned by the user search, found as a group member.
        ["dave", "Dave D", "dave@example.com", "Active", "jira-devs",
         "ABC: Developers (via group jira-devs)"],
    ]
    assert roles[0] == ROLE_COLUMNS
    assert roles[1:] == [
        ["alice", "Alice A", "ABC", "Alpha", "Developers", "jira-devs"],
        ["bob", "Bob B", "ABC", "Alpha", "Developers", "Direct"],
        ["dave", "Dave D", "ABC", "Alpha", "Developers", "jira-devs"],
        ["carol", "Carol C", "ABC", "Alpha", "Users", "Direct"],
        ["alice", "Alice A", "XYZ", "Xray", "Developers", "Direct"],
    ]
    # The user search was paged past Jira's cap of 2 per page, with username "."
    searches = [p for p, _ in jira_server.requests if "/user/search" in p]
    assert len(searches) == 3 and all("username=." in p for p in searches)


def test_cloud_uses_account_ids_and_skips_apps(cloud_server, tmp_path):
    n, users, roles, _, report = _export(cloud_server, tmp_path, cloud=True)
    assert n == 4 and not report.warnings
    ids = [r[0] for r in users[1:]]
    assert ids == ["acc-alice", "acc-bob", "acc-carol", "acc-dave"]  # no bot
    assert users[1][4:] == ["jira-admins, jira-devs",
                            "ABC: Developers (via group jira-devs), XYZ: Developers"]
    assert ["acc-bob", "Bob B", "ABC", "Alpha", "Developers", "Direct"] in roles
    assert all("groupId=" in p for p, _ in cloud_server.requests if "group/member" in p)


def test_groups_denied_leaves_groups_blank_but_keeps_roles(jira_server, tmp_path):
    jira_server.groups_status = 403
    n, users, roles, said, report = _export(jira_server, tmp_path)
    assert n == 4
    assert any("Could not read the group list" in w for w in report.warnings)
    assert all(r[4] is None for r in users[1:])
    # Group role actors are still expanded, one group at a time.
    assert ["dave", "Dave D", "ABC", "Alpha", "Developers", "jira-devs"] in roles


def test_roles_denied_in_one_project_warns_and_continues(jira_server, tmp_path):
    jira_server.roles_denied = {"XYZ"}
    _, users, roles, _, report = _export(jira_server, tmp_path)
    assert report.warnings == ["No permission to read project roles in 1 project(s): XYZ"]
    assert not any(r[2] == "XYZ" for r in roles[1:])
    assert users[1][5] == "ABC: Developers (via group jira-devs)"


def test_roles_denied_everywhere_leaves_column_blank(jira_server, tmp_path):
    jira_server.roles_denied = {"ABC", "XYZ"}
    _, users, roles, _, report = _export(jira_server, tmp_path)
    assert not report.roles_ok
    assert all(r[5] is None for r in users[1:]) and roles == [ROLE_COLUMNS]


def test_cancel_stops(jira_server):
    with pytest.raises(Cancelled):
        collect(client(jira_server), lambda s: None, cancelled=lambda: True)


def test_dialog_exports_and_saves_timing_log(jira_server, tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication
    from jira_exporter.users_dialog import UsersDialog
    for fmt in (QSettings.NativeFormat, QSettings.IniFormat):
        QSettings.setPath(fmt, QSettings.UserScope, str(tmp_path))
    qapp = QApplication.instance() or QApplication([])
    dlg = UsersDialog(client(jira_server), QSettings("JiraDesktopExporter", "test"))
    out = tmp_path / "u.xlsx"
    dlg.out_path.setText(str(out))
    dlg.export_btn.click()
    end = time.monotonic() + 10
    while dlg._worker is not None and time.monotonic() < end:
        qapp.processEvents()
        time.sleep(0.02)
    log = dlg.log.toPlainText()
    assert "Done: 4 users and 5 project role entries" in log, log
    assert "[time] Read 3 users" in log and "[time] Summary:" in log
    assert (tmp_path / "u-timing.log").exists()
    assert out.exists() and dlg.export_btn.isEnabled()
    dlg.reject()


def test_menu_opens_export_users(jira_server, tmp_path):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication
    from jira_exporter import app as appmod
    for fmt in (QSettings.NativeFormat, QSettings.IniFormat):
        QSettings.setPath(fmt, QSettings.UserScope, str(tmp_path))
    qapp = QApplication.instance() or QApplication([])
    win = appmod.MainWindow()
    win._update_menus()
    assert not win.users_action.isEnabled()
    win.export.client = client(jira_server)
    win._update_menus()
    assert win.users_action.isEnabled()
    win.users_action.trigger()
    assert win.users_dialog is not None and win.users_dialog.isVisible()
    win._on_logout()
    qapp.processEvents()
    win.close()


def _filtered(srv, tmp_path, projects=None, roles=None):
    said = []
    report = collect(client(srv), said.append, projects_wanted=projects, roles_wanted=roles)
    out = tmp_path / "f.xlsx"
    write_users_xlsx(out, report)
    users, role_rows = _sheets(out)
    return [r[0] for r in users[1:]], role_rows[1:], report, said


def test_project_filter_keeps_only_role_holders(jira_server, tmp_path):
    users, roles, report, said = _filtered(jira_server, tmp_path, projects=["XYZ"])
    assert users == ["alice"]
    assert roles == [["alice", "Alice A", "XYZ", "Xray", "Developers", "Direct"]]
    assert not any("/project/ABC/role" in p for p, _ in jira_server.requests)
    assert any("Kept the 1 users" in s for s in said)


def test_role_filter_across_projects(jira_server, tmp_path):
    users, roles, _, _ = _filtered(jira_server, tmp_path, roles=["users"])  # any case
    assert users == ["carol"] and [r[4] for r in roles] == ["Users"]


def test_project_and_role_filters_together(jira_server, tmp_path):
    users, roles, _, _ = _filtered(jira_server, tmp_path, projects=["ABC"],
                                   roles=["Developers"])
    assert users == ["alice", "bob", "dave"]
    assert {r[2] for r in roles} == {"ABC"} and {r[4] for r in roles} == {"Developers"}
    # The Users role in ABC was never read.
    assert not any(p.endswith("/project/ABC/role/10002") for p, _ in jira_server.requests)


def test_unknown_project_is_reported(jira_server, tmp_path):
    users, _, report, _ = _filtered(jira_server, tmp_path, projects=["XYZ", "NOPE"])
    assert users == ["alice"]
    assert any("NOPE" in w and "not found" in w for w in report.warnings)


def test_dialog_pickers_filter_the_export(jira_server, tmp_path):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication
    from jira_exporter.users_dialog import UsersDialog
    for fmt in (QSettings.NativeFormat, QSettings.IniFormat):
        QSettings.setPath(fmt, QSettings.UserScope, str(tmp_path))
    qapp = QApplication.instance() or QApplication([])
    settings = QSettings("JiraDesktopExporter", "test-pickers")
    dlg = UsersDialog(client(jira_server), settings)

    def wait(cond):
        end = time.monotonic() + 10
        while not cond() and time.monotonic() < end:
            qapp.processEvents()
            time.sleep(0.02)
        assert cond()

    wait(lambda: dlg.projects.isEnabled())
    assert dlg.projects.summary() == "All projects" and dlg.roles.summary() == "All roles"
    assert dlg.projects.count() == 3 and dlg.roles.count() == 4  # + the "All" row
    dlg.projects.set_checked(["ABC"])
    dlg.roles.set_checked(["Developers", "Users"])
    assert dlg.projects.summary() == "ABC - Alpha"
    assert dlg.roles.summary() == "Developers, Users"
    # Clicking "All roles" clears the ticks.
    dlg.roles._pressed(dlg.roles.model().index(0, 0))
    assert dlg.roles.checked() == [] and dlg.roles.summary() == "All roles"
    dlg.roles.set_checked(["Developers"])
    out = tmp_path / "picked.xlsx"
    dlg.out_path.setText(str(out))
    dlg.export_btn.click()
    wait(lambda: dlg._worker is None)
    assert "Done: 3 users" in dlg.log.toPlainText(), dlg.log.toPlainText()
    assert [r[0] for r in _sheets(out)[0][1:]] == ["alice", "bob", "dave"]
    dlg.reject()
    # The choice is remembered for next time.
    again = UsersDialog(client(jira_server), settings)
    wait(lambda: again.projects.isEnabled())
    assert again.projects.checked() == ["ABC"] and again.roles.checked() == ["Developers"]
    again.reject()
