"""Minimal Jira REST client for Data Center (API v2) and Cloud (API v3)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Iterator
from urllib.parse import quote, urlparse

import requests

from jira_exporter import timing

DATA_CENTER = "datacenter"
CLOUD = "cloud"


class JiraError(Exception):
    """Raised when Jira returns an error or cannot be reached."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status  # HTTP status, when Jira answered


class JiraTimeout(JiraError):
    """Jira didn't answer in time (it may still be working on the request)."""


class Cancelled(JiraError):
    """The caller cancelled while the client was waiting to retry."""


def guess_deployment(url: str) -> str:
    """Atlassian-hosted sites live on *.atlassian.net; anything else is assumed self-hosted."""
    try:
        host = urlparse(url if "://" in url else "https://" + url).hostname or ""
    except ValueError:  # e.g. a stray "]" makes urlparse reject the host
        return DATA_CENTER
    return CLOUD if host.endswith(".atlassian.net") else DATA_CENTER


@dataclass
class Credentials:
    base_url: str
    # Data Center: username. Cloud: the account's email address.
    username: str
    # Data Center: password, or a Personal Access Token when use_token is set.
    # Cloud: an API token (Cloud does not accept account passwords for the API).
    secret: str
    # Data Center only: send `secret` as a Bearer Personal Access Token (DC 8.14+).
    use_token: bool = False
    verify_ssl: bool = True
    deployment: str = DATA_CENTER


class JiraClient:
    # When Jira says "too many requests" (429), wait as long as it asks (Retry-After),
    # or back off 2, 4, 8... seconds, and keep trying until MAX_TOTAL_WAIT is used up.
    MAX_WAIT = 60.0  # seconds, for any single wait
    MAX_TOTAL_WAIT = 300.0  # seconds, for one request
    MAX_ATTEMPTS = 30  # in case Jira keeps asking for very short waits
    # After a 429, space later requests at least this far apart (or by the refill time
    # Jira's X-RateLimit headers give), so a scan doesn't empty the allowance again.
    MIN_GAP_AFTER_LIMIT = 1.0
    # A request Jira takes too long to answer is retried after these waits (reads only);
    # a search page that times out is retried with half as many issues, down to this.
    TIMEOUT_RETRY_WAITS = (5.0, 15.0)
    MIN_PAGE_SIZE = 10

    def __init__(self, creds: Credentials, timeout: float = 120.0):
        self.base_url = creds.base_url.strip().rstrip("/")
        if not self.base_url.startswith(("http://", "https://")):
            self.base_url = "https://" + self.base_url
        self.timeout = timeout  # seconds to wait for an answer (connecting: at most 15)
        self.deployment = creds.deployment
        self.api = "/rest/api/3" if self.is_cloud else "/rest/api/2"
        self._local = threading.local()  # per-thread wait notices
        self._pace_lock = threading.Lock()
        self._gap = 0.0  # seconds between requests, once Jira has limited us
        self._next_at = 0.0  # monotonic time the next request may go out
        self.session = requests.Session()
        self.session.verify = creds.verify_ssl
        self.session.headers.update({"Accept": "application/json"})
        if creds.use_token and not self.is_cloud:
            self.session.headers["Authorization"] = f"Bearer {creds.secret}"
        else:
            self.session.auth = (creds.username, creds.secret)

    def _request(self, method: str, path: str,
                 cancelled: Callable[[], bool] | None = None,
                 retry_timeouts: bool | None = None, **kwargs) -> dict | list:
        """`retry_timeouts`: retry when Jira doesn't answer in time. Default: only for GET,
        since a POST that timed out may still have been carried out."""
        url = f"{self.base_url}{path}"
        if retry_timeouts is None:
            retry_timeouts = method == "GET"
        waited, attempt, timeouts = 0.0, 0, 0
        while True:
            if not self._pace(cancelled):
                raise Cancelled("Cancelled while waiting for Jira's rate limit.", 429)
            timer = getattr(self._local, "timer", None)
            sent = time.perf_counter()
            try:
                resp = self.session.request(method, url, timeout=(min(15.0, self.timeout),
                                                                  self.timeout), **kwargs)
            except requests.exceptions.Timeout as exc:
                if timer:
                    timer.add(timing.JIRA, time.perf_counter() - sent)
                    timer.timeouts += 1
                if retry_timeouts and timeouts < len(self.TIMEOUT_RETRY_WAITS):
                    pause = self.TIMEOUT_RETRY_WAITS[timeouts]
                    timeouts += 1
                    self._note(f"Jira didn't answer within {self.timeout:.0f} s; trying "
                               f"again in {pause:.0f} s (attempt {timeouts + 1})...")
                    if not self._wait(pause, cancelled, pacing=True):
                        raise Cancelled("Cancelled while waiting to retry.") from exc
                    continue
                raise JiraTimeout(
                    f"Jira at {self.base_url} didn't answer within {self.timeout:.0f} s"
                    + (f" (tried {timeouts + 1} times)" if timeouts else "") + ". It may be "
                    "busy; try again later, or ask for less at once (fewer fields, or a "
                    "smaller max_results_per_page in fields.json).\n"
                    f"(Request: {method} {path})") from exc
            except requests.exceptions.SSLError as exc:
                raise JiraError(
                    "SSL certificate check failed. If your company uses an internal "
                    "certificate, untick 'Verify SSL certificate' and try again."
                ) from exc
            except requests.exceptions.RequestException as exc:
                raise JiraError(f"Could not reach Jira at {self.base_url}: {exc}") from exc
            if timer:
                timer.add(timing.JIRA, time.perf_counter() - sent)
                timer.add_bytes(len(resp.content))
            self._learn_pace(resp)
            if resp.status_code != 429:
                break
            wait = max(_retry_after(resp, attempt, self.MAX_WAIT), _refill_time(resp) or 0.0)
            wait = min(wait, self.MAX_WAIT)
            if _blocked(resp) or waited + wait > self.MAX_TOTAL_WAIT or \
                    attempt + 1 >= self.MAX_ATTEMPTS:
                break
            if timer:
                timer.limit_waits += 1
            if not self._wait(wait, cancelled):
                raise Cancelled("Cancelled while waiting for Jira's rate limit.", 429)
            waited += wait
            attempt += 1

        if resp.status_code == 429:
            raise JiraError(self._limit_error(resp, method, path, attempt, waited), 429)

        if resp.status_code in (401, 403):
            raise JiraError(self._auth_error(resp, method, path), resp.status_code)
        if not resp.ok:
            raise JiraError(f"Jira returned {resp.status_code}: {_error_text(resp)}",
                            resp.status_code)
        try:
            if timer:
                with timer.timed(timing.JSON):
                    return resp.json()
            return resp.json()
        except ValueError as exc:
            raise JiraError(
                "Jira returned a non-JSON response. Check the URL points to your Jira "
                "base address (for example https://jira.company.com)."
            ) from exc

    def _pace(self, cancelled: Callable[[], bool] | None) -> bool:
        """Once Jira has rate-limited this client, keep requests _gap seconds apart."""
        with self._pace_lock:
            if self._gap <= 0:
                return True
            now = time.monotonic()
            start = max(now, self._next_at)
            self._next_at = start + self._gap
        return self._wait(start - now, cancelled, pacing=True)

    def _learn_pace(self, resp: requests.Response):
        refill = _refill_time(resp)
        limited = resp.status_code == 429
        remaining = _header_number(resp, "X-RateLimit-Remaining")
        if limited or (remaining is not None and remaining < 2 and refill):
            gap = min(max(refill or 0.0, self.MIN_GAP_AFTER_LIMIT), self.MAX_WAIT)
            with self._pace_lock:
                self._gap = max(self._gap, gap)

    def _limit_error(self, resp, method, path, attempts, waited) -> str:
        lines = ["Jira is limiting how many requests your account can make (429)."]
        detail = _error_text(resp)
        if detail:
            lines.append(f"Jira says: {detail}")
        if _blocked(resp):
            lines.append("Jira's rate limit for your account allows no requests at all, so "
                         "waiting won't help. Ask your Jira admin to check the rate limiting "
                         "settings for your account in Jira administration.")
        else:
            lines.append(f"The app waited {waited:.0f} s in total and tried {attempts + 1} "
                         "times. Wait a few minutes and try again; if it keeps happening, "
                         "ask your Jira admin to raise the rate limit for your account.")
        limit_headers = [f"{k}: {v}" for k, v in resp.headers.items()
                         if k.lower() == "retry-after" or k.lower().startswith("x-ratelimit")]
        if limit_headers:
            lines.append("Limit details from Jira: " + "; ".join(limit_headers))
        lines.append(f"(Request: {method} {path})")
        return "\n".join(lines)

    def notify_waits(self, callback: Callable[[float], None] | None,
                     notes: Callable[[str], None] | None = None):
        """Call `callback(seconds)` whenever a request on the calling thread has to wait
        for Jira's rate limit, and `notes(text)` for other slow-downs (timeouts, smaller
        pages), e.g. to tell the user why nothing is happening."""
        self._local.on_wait = callback
        self._local.on_note = notes

    def track_time(self, timer: timing.ExportTimer | None):
        """Add the time requests on the calling thread take (and pause) to `timer`."""
        self._local.timer = timer

    def _note(self, text: str):
        notes = getattr(self._local, "on_note", None)
        if notes:
            notes(text)

    def _shrink(self, page_size: int, exc: JiraTimeout) -> int:
        """Half the page after a timed-out search page, or give up at MIN_PAGE_SIZE."""
        if page_size <= self.MIN_PAGE_SIZE:
            raise exc
        smaller = max(self.MIN_PAGE_SIZE, page_size // 2)
        timer = getattr(self._local, "timer", None)
        if timer:
            timer.shrinks += 1
        self._note(f"Jira took too long to return {page_size} issues at once; asking for "
                   f"{smaller} at a time instead...")
        return smaller

    def _wait(self, seconds: float, cancelled: Callable[[], bool] | None,
              pacing: bool = False) -> bool:
        """Sleep in short steps so a cancel isn't held up. False if cancelled.
        Retry waits of 1 s or more are announced; pacing waits only when long."""
        notice = getattr(self._local, "on_wait", None)
        if notice and seconds >= (5 if pacing else 1):
            notice(seconds)
        timer = getattr(self._local, "timer", None)
        if timer:
            with timer.timed(timing.WAITS):
                return self._sleep(seconds, cancelled)
        return self._sleep(seconds, cancelled)

    @staticmethod
    def _sleep(seconds: float, cancelled: Callable[[], bool] | None) -> bool:
        end = time.monotonic() + seconds
        while True:
            if cancelled and cancelled():
                return False
            left = end - time.monotonic()
            if left <= 0:
                return True
            time.sleep(min(0.25, left))

    def _auth_error(self, resp: requests.Response, method: str, path: str) -> str:
        """Explain a 401/403, including Jira's own reason so the user can act on it."""
        if resp.status_code == 401:
            head = ("Login failed: check your email and API token." if self.is_cloud
                    else "Login failed: check your username and password/token.")
        else:
            head = "Access denied by Jira (403)."
        lines = [head]
        detail = _error_text(resp)
        if detail:
            lines.append(f"Jira says: {detail}")
        if resp.headers.get("X-Authentication-Denied-Reason") or \
                "CAPTCHA" in resp.headers.get("X-Seraph-LoginReason", "").upper():
            lines.append("Jira wants a CAPTCHA after failed logins: log out and back in "
                         "once in your browser, then try again.")
        lines.append(f"(Request: {method} {path})")
        return "\n".join(lines)

    @property
    def is_cloud(self) -> bool:
        return self.deployment == CLOUD

    def myself(self) -> dict:
        """Return the logged-in user; used to test the connection."""
        return self._request("GET", f"{self.api}/myself")

    def fields(self) -> list[dict]:
        """Return all fields (system and custom) visible to the user."""
        return self._request("GET", f"{self.api}/field")

    def issue(self, key: str, expand: str = "names,schema") -> dict:
        """One issue with every field it has; `names` maps field ids to their names."""
        try:
            return self._request("GET", f"{self.api}/issue/{quote(key, safe='')}",
                                 params={"expand": expand})
        except JiraError as exc:
            if exc.status == 404:
                raise JiraError(f"Issue '{key}' was not found, or you don't have "
                                "permission to see it.", 404) from exc
            raise

    def project(self, key: str) -> dict:
        """Return a project by key or id; a clear error if it doesn't exist or isn't visible."""
        try:
            return self._request("GET", f"{self.api}/project/{quote(key, safe='')}")
        except JiraError as exc:
            if exc.status == 404:
                raise JiraError(f"Project '{key}' was not found, or you don't have "
                                "permission to see it.", 404) from exc
            raise

    def _paged_values(self, path: str, keys: tuple[str, ...],
                      cancelled: Callable[[], bool] | None = None,
                      params: dict | None = None) -> list[dict]:
        """Collect every page of a startAt/maxResults list endpoint."""
        out, start = [], 0
        while True:
            if cancelled and cancelled():
                return out
            try:
                data = self._request("GET", path, params={**(params or {}), "startAt": start,
                                                          "maxResults": 50},
                                     cancelled=cancelled)
            except Cancelled:
                return out
            items = next((data[k] for k in keys if isinstance(data.get(k), list)), [])
            out.extend(items)
            start += len(items)
            total = data.get("total")
            if not items or data.get("isLast") is True or (total is not None and start >= total):
                return out
            if data.get("isLast") is None and total is None and len(items) < 50:
                return out

    # -------------------------------------------------- users, groups and roles ---
    # Data Center identifies users by username ("name"), Cloud by "accountId".
    USER_PAGE = 1000

    def all_users(self, cancelled: Callable[[], bool] | None = None,
                  progress: Callable[[int], None] | None = None) -> list[dict]:
        """Every user, active and inactive. Data Center: /user/search with username "."
        (which Jira matches against every user); Cloud: /users/search. Pages until Jira
        sends an empty page or nothing new, since some versions cap a page below
        USER_PAGE."""
        if self.is_cloud:
            path, params = f"{self.api}/users/search", {}
        else:
            path = f"{self.api}/user/search"
            params = {"username": ".", "includeActive": "true", "includeInactive": "true"}
        seen: dict[str, dict] = {}
        start = 0
        while not (cancelled and cancelled()):
            page = self._request("GET", path, cancelled=cancelled,
                                 params={**params, "startAt": start,
                                         "maxResults": self.USER_PAGE})
            if not isinstance(page, list):
                page = page.get("values", []) if isinstance(page, dict) else []
            new = [u for u in page if user_id(u) and user_id(u) not in seen]
            for u in new:
                seen[user_id(u)] = u
            if progress:
                progress(len(seen))
            if not new:
                break
            start += len(page)
        return list(seen.values())

    def all_groups(self, cancelled: Callable[[], bool] | None = None) -> list[dict]:
        """Every group ({"name", and on Cloud "groupId"}). Data Center has no paged
        group list, so this asks the group picker for up to 10,000 at once."""
        if self.is_cloud:
            return self._paged_values(f"{self.api}/group/bulk", ("values",), cancelled)
        data = self._request("GET", f"{self.api}/groups/picker", cancelled=cancelled,
                             params={"query": "", "maxResults": 10000})
        groups = list(data.get("groups") or [])
        total = data.get("total")
        if isinstance(total, int) and total > len(groups):
            self._note(f"Jira listed only {len(groups)} of {total} groups; members of the "
                       "others are missing from the Groups column.")
        return groups

    def group_members(self, group: dict,
                      cancelled: Callable[[], bool] | None = None) -> list[dict]:
        """Members of a group, inactive users included."""
        params = {"includeInactiveUsers": "true"}
        if self.is_cloud and group.get("groupId"):
            params["groupId"] = group["groupId"]
        else:
            params["groupname"] = group["name"]
        return self._paged_values(f"{self.api}/group/member", ("values",), cancelled, params)

    def all_projects(self, cancelled: Callable[[], bool] | None = None) -> list[dict]:
        if self.is_cloud:
            return self._paged_values(f"{self.api}/project/search", ("values",), cancelled)
        return self._request("GET", f"{self.api}/project", cancelled=cancelled)

    def all_roles(self, cancelled: Callable[[], bool] | None = None) -> list[dict]:
        """Every project role defined in Jira ({"name", "id", ...})."""
        return self._request("GET", f"{self.api}/role", cancelled=cancelled)

    def project_roles(self, project_key: str,
                      cancelled: Callable[[], bool] | None = None) -> dict[str, str]:
        """Role name -> role id for a project."""
        data = self._request("GET", f"{self.api}/project/{quote(project_key, safe='')}/role",
                             cancelled=cancelled)
        return {name: str(url).rstrip("/").rsplit("/", 1)[-1] for name, url in data.items()}

    def project_role(self, project_key: str, role_id: str,
                     cancelled: Callable[[], bool] | None = None) -> dict:
        """One role in a project, with its "actors" (users and groups)."""
        return self._request(
            "GET", f"{self.api}/project/{quote(project_key, safe='')}/role/"
                   f"{quote(str(role_id), safe='')}", cancelled=cancelled)

    # Jira Software (agile) API: the same /rest/agile/1.0 paths on Cloud and Data Center.
    AGILE = "/rest/agile/1.0"

    def board(self, board_id: int) -> dict:
        """Return a board; a clear error if it doesn't exist or isn't visible."""
        try:
            return self._request("GET", f"{self.AGILE}/board/{int(board_id)}")
        except JiraError as exc:
            if exc.status == 404:
                raise JiraError(f"Board {board_id} was not found, or you don't have "
                                "permission to see it.", 404) from exc
            raise

    def board_sprints(self, board_id: int) -> list[dict]:
        """All sprints on a board (future, active and closed)."""
        return self._paged_values(f"{self.AGILE}/board/{int(board_id)}/sprint", ("values",))

    def sprint_report(self, board_id: int, sprint_id: int) -> dict:
        """The data behind Jira's own Sprint Report: issues completed, not completed and
        removed, which were added after the start, and their estimates then and now.

        This is the endpoint Jira's board UI uses (/rest/greenhopper/1.0). Atlassian
        doesn't document it as a public API, but Cloud and Data Center both serve it."""
        try:
            return self._request("GET", "/rest/greenhopper/1.0/rapid/charts/sprintreport",
                                 params={"rapidViewId": int(board_id),
                                         "sprintId": int(sprint_id)})
        except JiraError as exc:
            if exc.status == 404:
                raise JiraError(f"Jira has no sprint report for sprint {sprint_id} on board "
                                f"{board_id}, or this Jira doesn't offer sprint reports.",
                                404) from exc
            raise

    def scope_change_burndown(self, board_id: int, sprint_id: int) -> dict:
        """The data behind Jira's own Burndown Chart: every change to the sprint's issues
        (added or removed, re-estimated, done or reopened) with its time, and the sprint's
        start, end and completion times. Same undocumented /rest/greenhopper/1.0 family
        as sprint_report."""
        try:
            return self._request(
                "GET", "/rest/greenhopper/1.0/rapid/charts/scopechangeburndownchart",
                params={"rapidViewId": int(board_id), "sprintId": int(sprint_id)})
        except JiraError as exc:
            if exc.status == 404:
                raise JiraError(f"Jira has no burndown data for sprint {sprint_id} on board "
                                f"{board_id}, or this Jira doesn't offer burndown charts.",
                                404) from exc
            raise

    def create_sprint(self, name: str, board_id: int, start: str | None = None,
                      end: str | None = None, goal: str | None = None) -> dict:
        """Create a future sprint on a board. Dates are ISO 8601 strings with an offset."""
        body: dict = {"name": name, "originBoardId": int(board_id)}
        if start:
            body["startDate"] = start
        if end:
            body["endDate"] = end
        if goal:
            body["goal"] = goal
        return self._request("POST", f"{self.AGILE}/sprint", json=body)

    def create_issue_types(self, project_key: str,
                           cancelled: Callable[[], bool] | None = None) -> list[dict]:
        """Issue types a user can create in the project (each has 'id' and 'name')."""
        return self._paged_values(
            f"{self.api}/issue/createmeta/{quote(project_key, safe='')}/issuetypes",
            ("issueTypes", "values"), cancelled)

    def create_fields(self, project_key: str, issue_type_id: str,
                      cancelled: Callable[[], bool] | None = None) -> list[dict]:
        """Fields on the create screen for one issue type ('fieldId', 'name', 'schema')."""
        return self._paged_values(
            f"{self.api}/issue/createmeta/{quote(project_key, safe='')}/issuetypes/"
            f"{quote(issue_type_id, safe='')}",
            ("fields", "values"), cancelled)

    def search(
        self,
        jql: str,
        field_ids: list[str],
        page_size: int = 100,
        progress: Callable[[int, int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Iterator[dict]:
        """Yield every issue matching `jql`, fetching page by page.

        `progress(done, total)` is called after each page; on Cloud `total` is
        Jira's approximate count (0 if unavailable).
        """
        search = self._search_cloud if self.is_cloud else self._search_dc
        return search(jql, field_ids, page_size, progress, cancelled)

    def _search_cloud(self, jql, field_ids, page_size, progress, cancelled):
        # Cloud removed /rest/api/3/search; /search/jql pages with nextPageToken
        # and returns no total, so the total comes from /search/approximate-count.
        try:
            total = int(self._request("POST", f"{self.api}/search/approximate-count",
                                      json={"jql": jql}).get("count", 0))
        except JiraError:
            total = 0
        timer = getattr(self._local, "timer", None)
        if timer:
            timer.step("Counted matching issues (Cloud approximate count)")
        done, token = 0, None
        while True:
            if cancelled and cancelled():
                return
            body = {"jql": jql, "maxResults": page_size, "fields": field_ids}
            if token:
                body["nextPageToken"] = token
            try:
                # Searches only read, so a timeout at the smallest page can be retried.
                data = self._request("POST", f"{self.api}/search/jql", json=body,
                                     cancelled=cancelled,
                                     retry_timeouts=page_size <= self.MIN_PAGE_SIZE)
            except Cancelled:
                return
            except JiraTimeout as exc:
                page_size = self._shrink(page_size, exc)
                continue
            issues = data.get("issues", [])
            yield from issues
            done += len(issues)
            if progress:
                # The count is approximate, so never report fewer than fetched.
                progress(done, max(total, done) if total else 0)
            token = data.get("nextPageToken")
            if not issues or not token or data.get("isLast"):
                return

    def _search_dc(
        self,
        jql: str,
        field_ids: list[str],
        page_size: int = 100,
        progress: Callable[[int, int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Iterator[dict]:
        """Yield every issue matching `jql`, fetching page by page."""
        start = 0
        while True:
            if cancelled and cancelled():
                return
            try:
                data = self._request(
                    "POST",
                    f"{self.api}/search",
                    json={
                        "jql": jql,
                        "startAt": start,
                        "maxResults": page_size,
                        "fields": field_ids,
                    },
                    cancelled=cancelled,
                    retry_timeouts=page_size <= self.MIN_PAGE_SIZE,
                )
            except Cancelled:
                return
            except JiraTimeout as exc:
                page_size = self._shrink(page_size, exc)
                continue
            issues = data.get("issues", [])
            total = data.get("total", 0)
            yield from issues
            start += len(issues)
            if progress:
                progress(start, total)
            if not issues or start >= total:
                return


def user_id(user: dict) -> str:
    """A user's username on Data Center, or accountId on Cloud."""
    return str(user.get("name") or user.get("accountId") or "")


def _retry_after(resp: requests.Response, attempt: int, cap: float) -> float:
    """Seconds to wait before retrying a 429: Jira's Retry-After (seconds or an HTTP
    date) if it sent one, otherwise 2, 4, 8... seconds."""
    value = (resp.headers.get("Retry-After") or "").strip()
    wait = None
    if value:
        try:
            wait = float(value)
        except ValueError:
            try:
                when = parsedate_to_datetime(value)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                wait = (when - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError):
                wait = None
    if wait is None:
        wait = 2.0 ** (attempt + 1)
    return max(0.0, min(wait, cap))


def _header_number(resp: requests.Response, name: str) -> float | None:
    try:
        return float(resp.headers.get(name, "").strip())
    except ValueError:
        return None


def _refill_time(resp: requests.Response) -> float | None:
    """Seconds for one request's worth of allowance to come back, from the X-RateLimit
    headers Jira Data Center's rate limiting sends (FillRate requests per Interval)."""
    rate = _header_number(resp, "X-RateLimit-FillRate")
    interval = _header_number(resp, "X-RateLimit-Interval-Seconds")
    if rate and rate > 0:
        return (interval if interval and interval > 0 else 1.0) / rate
    return None


def _blocked(resp: requests.Response) -> bool:
    """The headers say the account may make no requests at all, so retrying is pointless."""
    return _header_number(resp, "X-RateLimit-Limit") == 0 or \
        _header_number(resp, "X-RateLimit-FillRate") == 0


def _error_text(resp: requests.Response) -> str:
    """Pull a readable message out of a Jira (or Atlassian gateway) error response."""
    try:
        body = resp.json()
    except ValueError:
        text = resp.text or ""
        if "<html" in text[:500].lower():  # an HTML error page says nothing useful here
            return ""
        return " ".join(text.split())[:300]
    if not isinstance(body, dict):
        return str(body)[:300]
    msgs = [str(m) for m in body.get("errorMessages") or []]
    errors = body.get("errors")
    if isinstance(errors, dict):
        msgs += [f"{k}: {v}" for k, v in errors.items()]
    for key in ("message", "error_description", "error"):  # gateway-style bodies
        if isinstance(body.get(key), str) and body[key] not in msgs:
            msgs.append(body[key])
    return "; ".join(msgs)[:500]
