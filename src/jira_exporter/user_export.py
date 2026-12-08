"""Every Jira user with their groups and project roles, written to Excel."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from jira_exporter.jira_client import Cancelled, JiraClient, JiraError, user_id

USER_COLUMNS = ["Username", "Full name", "Email address", "Status", "Groups", "Project roles"]
ROLE_COLUMNS = ["Username", "Full name", "Project key", "Project name", "Role", "Via"]
DIRECT = "Direct"


@dataclass
class RoleRow:
    user: str
    project_key: str
    project_name: str
    role: str
    via: str  # DIRECT or the group's name


@dataclass
class UserReport:
    users: dict[str, dict] = field(default_factory=dict)  # id -> Jira user
    groups: dict[str, set[str]] = field(default_factory=dict)  # id -> group names
    roles: list[RoleRow] = field(default_factory=list)
    groups_ok: bool = True  # False when the group list couldn't be read
    roles_ok: bool = True
    include_groups: bool = True  # False: the Groups column is left out
    include_roles: bool = True  # False: the Project roles column and sheet are left out
    warnings: list[str] = field(default_factory=list)


def collect(client: JiraClient, say: Callable[[str], None],
            progress: Callable[[str, int, int], None] | None = None,
            cancelled: Callable[[], bool] | None = None,
            step: Callable[[str], None] | None = None,
            projects_wanted: list[str] | None = None,
            roles_wanted: list[str] | None = None,
            include_groups: bool = True, include_roles: bool = True) -> UserReport:
    """Read users, then group memberships, then every project's role members.

    `projects_wanted` (project keys) and `roles_wanted` (role names) limit the roles
    read to those; when either is given, only users holding one of those roles are
    kept. None or empty means all.
    `include_groups` False skips the group scan; `include_roles` False skips the
    projects and their roles (and with them the project and role filters).
    A permission error on groups or roles is a warning: that column is left blank.
    Raises Cancelled if `cancelled()` turns true."""
    progress = progress or (lambda *a: None)
    step = step or (lambda label: None)
    stop = cancelled or (lambda: False)
    report = UserReport(include_groups=include_groups, include_roles=include_roles)

    def check():
        if stop():
            raise Cancelled("Cancelled.")

    def warn(text: str):
        report.warnings.append(text)
        say(f"Warning: {text}")

    say("Reading users...")
    users = client.all_users(stop, lambda n: progress("Reading users", n, 0))
    check()
    for u in users:
        if client.is_cloud and u.get("accountType", "atlassian") != "atlassian":
            continue  # apps and bots
        report.users[user_id(u)] = u
    step(f"Read {len(report.users)} users")
    if not report.users:
        warn("Jira's user search returned no users. Users who are in a group or project "
             "role are still listed; check that your account is a Jira administrator.")

    members: dict[str, list[str]] = {}  # group name -> member ids

    def remember(group_name: str, people: list[dict]):
        ids = []
        for m in people:
            uid = user_id(m)
            if not uid or (client.is_cloud and m.get("accountType", "atlassian") != "atlassian"):
                continue
            report.users.setdefault(uid, m)  # e.g. beyond what the user search returned
            ids.append(uid)
        members[group_name] = ids

    groups = []
    if include_groups:
        say("Reading groups...")
        try:
            groups = client.all_groups(stop)
        except Cancelled:
            raise
        except JiraError as exc:
            report.groups_ok = False
            warn(f"Could not read the group list, so Groups is left blank: {exc}")
    else:
        say("Groups not ticked, so group memberships are not read.")
    for i, g in enumerate(groups, 1):
        check()
        progress("Reading group members", i, len(groups))
        try:
            remember(g["name"], client.group_members(g, stop))
        except Cancelled:
            raise
        except JiraError as exc:
            warn(f"Could not read the members of group '{g['name']}': {exc}")
    for name, ids in members.items():
        for uid in ids:
            report.groups.setdefault(uid, set()).add(name)
    if groups:
        step(f"Read the members of {len(groups)} groups")

    if not include_roles:
        say("Project roles not ticked, so projects and roles are not read.")
        return report
    say("Reading projects...")
    try:
        projects = client.all_projects(stop)
    except Cancelled:
        raise
    except JiraError as exc:
        report.roles_ok = False
        warn(f"Could not read the project list, so Project roles is left blank: {exc}")
        return report
    if projects_wanted:
        wanted = set(projects_wanted)
        missing = wanted - {p.get("key") for p in projects}
        if missing:
            warn("These projects were not found, or you can't see them: "
                 + ", ".join(sorted(missing)))
        projects = [p for p in projects if p.get("key") in wanted]
    step(f"Read {len(projects)} projects")
    role_filter = {r.lower() for r in roles_wanted or []}
    denied = []
    seen = set()
    for i, p in enumerate(projects, 1):
        check()
        key, name = p.get("key", ""), p.get("name", "")
        progress(f"Reading roles in {key}", i, len(projects))
        try:
            roles = client.project_roles(key, stop)
            for role_name, role_id in roles.items():
                if role_filter and role_name.lower() not in role_filter:
                    continue
                check()
                role = client.project_role(key, role_id, stop)
                for actor in role.get("actors") or []:
                    for uid, via in _actor_users(client, actor, members, remember, warn, stop):
                        row = (uid, key, role.get("name") or role_name, via)
                        if row not in seen:
                            seen.add(row)
                            report.roles.append(RoleRow(uid, key, name, row[2], via))
        except Cancelled:
            raise
        except JiraError as exc:
            if exc.status in (401, 403):
                denied.append(key)
            else:
                warn(f"Could not read the roles of project {key}: {exc}")
    if denied:
        warn(f"No permission to read project roles in {len(denied)} project(s): "
             + ", ".join(denied[:20]) + (" ..." if len(denied) > 20 else ""))
        if len(denied) == len(projects):
            report.roles_ok = False
    step(f"Read the roles of {len(projects)} projects")
    if projects_wanted or role_filter:
        holders = {r.user for r in report.roles}
        report.users = {uid: u for uid, u in report.users.items() if uid in holders}
        say(f"Kept the {len(report.users)} users who hold the selected roles in the "
            "selected projects.")
    return report


def _actor_users(client, actor: dict, members: dict[str, list[str]], remember, warn, stop):
    """(user id, via) pairs for one role actor: a user, or each member of a group."""
    kind = actor.get("type", "")
    if "user" in kind:
        uid = (actor.get("actorUser") or {}).get("accountId") or actor.get("name")
        if uid:
            yield str(uid), DIRECT
        return
    if "group" in kind:
        group = actor.get("actorGroup") or {}
        name = group.get("name") or actor.get("name") or actor.get("displayName")
        if not name:
            return
        if name not in members:  # not in the group list (e.g. it couldn't be read)
            try:
                people = client.group_members({"name": name, "groupId": group.get("groupId")},
                                              stop)
            except Cancelled:
                raise
            except JiraError as exc:
                warn(f"Could not read the members of group '{name}': {exc}")
                people = []
            remember(name, people)
        for uid in members[name]:
            yield uid, name


def role_label(row: RoleRow) -> str:
    text = f"{row.project_key}: {row.role}"
    return text if row.via == DIRECT else f"{text} (via group {row.via})"


def user_columns(report: UserReport) -> list[str]:
    """USER_COLUMNS without the columns that weren't ticked."""
    skip = set()
    if not report.include_groups:
        skip.add("Groups")
    if not report.include_roles:
        skip.add("Project roles")
    return [c for c in USER_COLUMNS if c not in skip]


def user_rows(report: UserReport) -> list[list]:
    by_user: dict[str, list[str]] = {}
    for r in report.roles:
        by_user.setdefault(r.user, []).append(role_label(r))
    rows = []
    for uid, u in sorted(report.users.items(),
                         key=lambda kv: (str(kv[1].get("displayName") or kv[0]).lower(), kv[0])):
        row = [
            uid,
            u.get("displayName", ""),
            u.get("emailAddress", ""),
            "Active" if u.get("active", True) else "Inactive",
        ]
        if report.include_groups:
            row.append(", ".join(sorted(report.groups.get(uid, ()), key=str.lower))
                       if report.groups_ok else "")
        if report.include_roles:
            row.append(", ".join(by_user.get(uid, [])) if report.roles_ok else "")
        rows.append(row)
    return rows


def role_rows(report: UserReport) -> list[list]:
    names = {uid: u.get("displayName", "") for uid, u in report.users.items()}
    rows = [[r.user, names.get(r.user, ""), r.project_key, r.project_name, r.role, r.via]
            for r in report.roles]
    return sorted(rows, key=lambda r: (r[2], r[4], str(r[1]).lower(), r[0]))


def write_users_xlsx(path: Path, report: UserReport) -> int:
    """Write the Users sheet, and the Project roles sheet when roles were included.
    Returns the number of users."""
    wb = Workbook()
    users = user_rows(report)
    _sheet(wb.active, "Users", user_columns(report), users)
    if report.include_roles:
        _sheet(wb.create_sheet(), "Project roles", ROLE_COLUMNS, role_rows(report))
    wb.save(path)
    return len(users)


def _sheet(ws, title: str, headers: list[str], rows: list[list]):
    ws.title = title
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
    ws.freeze_panes = "A2"
    widths = [len(h) for h in headers]
    for row in rows:
        ws.append(row)
        for i, v in enumerate(row):
            widths[i] = max(widths[i], min(len(str(v)), 60))
    for i, w in enumerate(widths):
        ws.column_dimensions[get_column_letter(i + 1)].width = w + 2
    if rows:
        ws.auto_filter.ref = ws.dimensions
