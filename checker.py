import json
import os
import sqlite3
import logging
import threading
import time
from datetime import datetime, timezone

import requests

log = logging.getLogger(__name__)

API_URL = "https://gilroyca-energovweb.tylerhost.net/apps/selfservice/api/energov/search/search"
_HEADERS = {
    "Content-Type": "application/json;charset=UTF-8",
    "Accept": "application/json, text/plain, */*",
    "tenantid": "1",
    "tenantname": "GilroyCA",
    "tyler-tenant-culture": "en-US",
    "tyler-tenanturl": "GilroyCA",
    "Referer": "https://gilroyca-energovweb.tylerhost.net/apps/SelfService",
}

DB_PATH = os.environ.get("DB_PATH", "/data/permits.db")
_SEED_TERMS = [t.strip() for t in os.environ.get("SEARCH_TERMS", "solar").split(",") if t.strip()]
EXACT_MATCH = os.environ.get("EXACT_MATCH", "false").lower() == "true"
PAGE_SIZE = int(os.environ.get("PAGE_SIZE", "100"))
PAGE_DELAY = float(os.environ.get("PAGE_DELAY", "1.5"))

# Distinct colors used for the keyword pills/map dots. Index 0..2 preserved
# for the original solar/fiber/frontier ordering so existing UIs look the same.
_COLOR_PALETTE = [
    "#f59e0b", "#3b82f6", "#8b5cf6", "#ef4444", "#10b981", "#ec4899",
    "#14b8a6", "#f97316", "#84cc16", "#6366f1", "#a855f7", "#06b6d4",
]


def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS permits (
                case_id     TEXT PRIMARY KEY,
                case_number TEXT,
                case_type   TEXT,
                status      TEXT,
                address     TEXT,
                apply_date  TEXT,
                issue_date  TEXT,
                description TEXT,
                keyword     TEXT,
                first_seen  TEXT,
                lat         REAL,
                lng         REAL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                ran_at    TEXT NOT NULL,
                new_found INTEGER NOT NULL DEFAULT 0
            )
        """)
        # One row. outage_sent_at is set while the owner has been told about an
        # outage and not yet told that it is over (see alerts.py).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS health_alert (
                id             INTEGER PRIMARY KEY CHECK (id = 1),
                outage_sent_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS search_terms (
                term        TEXT PRIMARY KEY,
                color       TEXT NOT NULL,
                enabled     INTEGER NOT NULL DEFAULT 1,
                exact_match INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS smtp_settings (
                id          INTEGER PRIMARY KEY CHECK (id = 1),
                host        TEXT,
                port        INTEGER NOT NULL DEFAULT 587,
                username    TEXT,
                password    TEXT,
                use_tls     INTEGER NOT NULL DEFAULT 1,
                use_ssl     INTEGER NOT NULL DEFAULT 0,
                from_addr   TEXT,
                to_addr     TEXT,
                base_url    TEXT,
                enabled     INTEGER NOT NULL DEFAULT 0,
                updated_at  TEXT
            )
        """)
        # Migrate existing DBs that are missing the newer columns
        _add_column_if_missing(conn, "permits", "issue_date", "TEXT")
        _add_column_if_missing(conn, "permits", "lat", "REAL")
        _add_column_if_missing(conn, "permits", "lng", "REAL")
        _add_column_if_missing(conn, "permits", "favorite", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "search_terms", "exact_match", "INTEGER NOT NULL DEFAULT 0")
        # Runs recorded before outcomes were tracked stay 'unknown', not failed.
        _add_column_if_missing(conn, "runs", "status", "TEXT NOT NULL DEFAULT 'unknown'")
        _add_column_if_missing(conn, "runs", "error", "TEXT")
        _add_column_if_missing(conn, "runs", "missed_terms", "TEXT")

        _bootstrap_search_terms(conn)


def _add_column_if_missing(conn, table, col, col_type):
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if col not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")
        log.info("Migrated: added column %s.%s", table, col)


def _next_color(used: set[str]) -> str:
    for c in _COLOR_PALETTE:
        if c not in used:
            return c
    return _COLOR_PALETTE[len(used) % len(_COLOR_PALETTE)]


def _bootstrap_search_terms(conn) -> None:
    """Seed search_terms from SEARCH_TERMS env var on first run only.

    Once the table has rows, the env var is ignored — the UI owns the list.
    Also backfills from existing permits.keyword values so old DBs surface
    their historical keywords in the management UI.
    """
    if conn.execute("SELECT 1 FROM search_terms LIMIT 1").fetchone():
        return

    historical = [
        r[0] for r in conn.execute(
            "SELECT DISTINCT keyword FROM permits WHERE keyword IS NOT NULL AND keyword != ''"
        )
    ]
    seed = list(dict.fromkeys([*_SEED_TERMS, *historical]))  # de-dupe, preserve order
    if not seed:
        return

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    used: set[str] = set()
    for term in seed:
        color = _next_color(used)
        used.add(color)
        conn.execute(
            "INSERT OR IGNORE INTO search_terms (term, color, enabled, created_at) VALUES (?,?,1,?)",
            (term, color, now),
        )
    log.info("Bootstrapped %d search term(s) into DB: %s", len(seed), ", ".join(seed))


def get_search_terms(enabled_only: bool = True) -> list[dict]:
    with get_db() as conn:
        q = "SELECT term, color, enabled, exact_match, created_at FROM search_terms"
        if enabled_only:
            q += " WHERE enabled = 1"
        q += " ORDER BY created_at ASC"
        return [dict(r) for r in conn.execute(q)]


def add_search_term(term: str, color: str | None = None, exact_match: bool = False) -> dict:
    term = term.strip()
    if not term:
        raise ValueError("term required")
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM search_terms WHERE term = ?", (term,)).fetchone():
            raise ValueError(f"term already exists: {term}")
        if not color:
            used = {r[0] for r in conn.execute("SELECT color FROM search_terms")}
            color = _next_color(used)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            "INSERT INTO search_terms (term, color, enabled, exact_match, created_at)"
            " VALUES (?,?,1,?,?)",
            (term, color, 1 if exact_match else 0, now),
        )
    log.info("Added search term: %s (exact=%s)", term, exact_match)
    return {
        "term": term, "color": color, "enabled": 1,
        "exact_match": 1 if exact_match else 0, "created_at": now,
    }


def update_search_term(
    term: str,
    *,
    enabled: bool | None = None,
    color: str | None = None,
    exact_match: bool | None = None,
) -> None:
    sets, args = [], []
    if enabled is not None:
        sets.append("enabled = ?")
        args.append(1 if enabled else 0)
    if color:
        sets.append("color = ?")
        args.append(color)
    if exact_match is not None:
        sets.append("exact_match = ?")
        args.append(1 if exact_match else 0)
    if not sets:
        return
    args.append(term)
    with get_db() as conn:
        cur = conn.execute(f"UPDATE search_terms SET {', '.join(sets)} WHERE term = ?", args)
        if cur.rowcount == 0:
            raise KeyError(term)


def delete_search_term(term: str, *, cascade_permits: bool = False) -> int:
    """Delete a search term. If cascade_permits, also delete permits tagged with it.

    Returns the number of permits removed (0 when cascade_permits is False).
    """
    with get_db() as conn:
        permits_deleted = 0
        if cascade_permits:
            cur = conn.execute("DELETE FROM permits WHERE keyword = ?", (term,))
            permits_deleted = cur.rowcount
        cur = conn.execute("DELETE FROM search_terms WHERE term = ?", (term,))
        if cur.rowcount == 0:
            raise KeyError(term)
    log.info("Deleted search term: %s (cascaded %d permit(s))", term, permits_deleted)
    return permits_deleted


def _build_body(keyword: str, page: int, exact_match: bool = EXACT_MATCH) -> dict:
    empty = {"PageNumber": 0, "PageSize": 0, "SortBy": None, "SortAscending": False}
    return {
        "Keyword": keyword,
        "ExactMatch": exact_match,
        "SearchModule": 1,
        "FilterModule": 2,
        "SearchMainAddress": False,
        "PermitCriteria": {
            "PermitNumber": None, "PermitTypeId": None, "PermitWorkclassId": None,
            "PermitStatusId": None, "ProjectName": None, "IssueDateFrom": None,
            "IssueDateTo": None, "Address": None, "Description": None,
            "ExpireDateFrom": None, "ExpireDateTo": None, "FinalDateFrom": None,
            "FinalDateTo": None, "ApplyDateFrom": None, "ApplyDateTo": None,
            "SearchMainAddress": False, "ContactId": None, "TypeId": None,
            "WorkClassIds": None, "ParcelNumber": None, "ExcludeCases": None,
            "EnableDescriptionSearch": False, **empty,
        },
        "PlanCriteria": empty.copy(),
        "InspectionCriteria": {
            "TypeId": [], "WorkClassIds": [], "ExcludeCases": [],
            "ExcludeFilterModules": [], "HiddenInspectionTypeIDs": None, **empty,
        },
        "CodeCaseCriteria": empty.copy(),
        "RequestCriteria": empty.copy(),
        "BusinessLicenseCriteria": empty.copy(),
        "ProfessionalLicenseCriteria": empty.copy(),
        "LicenseCriteria": {
            "EnableDescriptionSearchForBLicense": False,
            "EnableDescriptionSearchForPLicense": False,
            "EnableDescriptionSearchForOperationalPermit": False,
            "IsOperationalPermit": False,
            **empty,
        },
        "ProjectCriteria": empty.copy(),
        "ExcludeCases": None,
        "HiddenInspectionTypeIDs": None,
        "PageNumber": page,
        "PageSize": PAGE_SIZE,
        "SortBy": "relevance",
        "SortAscending": False,
    }


def _fetch_page(keyword: str, page: int, exact_match: bool = EXACT_MATCH) -> dict:
    # The portal sometimes answers a burst of requests with 401/429/5xx, so
    # retry with a backoff before giving up on the page.
    for attempt in range(4):
        resp = requests.post(
            API_URL, json=_build_body(keyword, page, exact_match),
            headers=_HEADERS, timeout=30,
        )
        if resp.status_code in (401, 429) or resp.status_code >= 500:
            if attempt < 3:
                time.sleep(5 * (attempt + 1))
                continue
        resp.raise_for_status()
        data = resp.json()
        # The portal can report an error inside an HTTP 200 reply; without this
        # it would read as "no results".
        if data.get("Success") is False or not isinstance(data.get("Result"), dict):
            raise ValueError("portal reply has no usable result")
        return data["Result"]


_WATCHED_FIELDS = ("status", "issue_date", "description", "address")


# The scheduler thread and the "Run check now" button can overlap. Two runs at once
# would insert the same permits and could fail on each other, so they take turns.
_run_lock = threading.Lock()


def _safe_reason(exc: Exception) -> str:
    """Plain words for an error. Never includes the exception's own text, which can
    hold URLs or proxy credentials; the full text goes to the log only."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"the city site answered with error {exc.response.status_code}"
    if isinstance(exc, requests.Timeout):
        return "the city site did not answer in time"
    if isinstance(exc, requests.ConnectionError):
        return "could not connect to the city site"
    if isinstance(exc, (ValueError, KeyError, AttributeError)):
        return "the city site sent a reply that could not be read"
    return f"unexpected error ({type(exc).__name__})"


def run_check() -> dict:
    """Check every enabled term and record the outcome in `runs`.

    Returns ran_at, status (ok / partial / failed), new_found, error, missed_terms.
    An unexpected exception is logged and recorded as a failed run, not raised.
    """
    with _run_lock:
        return _run_check()


def _run_check() -> dict:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    run = {
        "new_found": 0, "pages_read": 0, "terms_done": 0,
        "missed_terms": [], "problems": [], "favorite_changes": [],
    }
    terms: list[dict] = []
    crashed = False
    try:
        terms = get_search_terms(enabled_only=True)
        if terms:
            _scan(terms, now, run)
        else:
            log.warning("No enabled search terms — skipping run.")
            run["problems"].append("no search terms are switched on, so nothing was searched")
    except Exception as exc:
        log.exception("Permit check stopped early")
        crashed = True
        run["missed_terms"] += [t["term"] for t in terms[run["terms_done"]:]
                                if t["term"] not in run["missed_terms"]]
        run["problems"].append(f"the check stopped early: unexpected error ({type(exc).__name__})")

    if crashed or (run["missed_terms"] and not run["pages_read"]):
        status = "failed"
    elif run["missed_terms"]:
        status = "partial"
    else:
        status = "ok"
    result = {
        "ran_at": now,
        "status": status,
        "new_found": run["new_found"],
        "error": "; ".join(run["problems"])[:500] or None,
        "missed_terms": run["missed_terms"],
    }

    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO runs (ran_at, new_found, status, error, missed_terms)"
                " VALUES (?,?,?,?,?)",
                (now, result["new_found"], status, result["error"],
                 json.dumps(result["missed_terms"])),
            )
    finally:
        # These changes are already saved, so the next run will not see them again.
        changes = run["favorite_changes"]
        log.info("Check complete (%s) — %d new total, %d favorite change(s).",
                 status, result["new_found"], len(changes))
        if changes:
            try:
                from alerts import send_change_digest
                send_change_digest(changes)
            except Exception as exc:
                log.error("Failed to send alert email: %s", exc)

    return result


def _scan(terms: list[dict], now: str, run: dict) -> None:
    """Read every results page of every term, updating `run` as it goes."""
    with get_db() as conn:
        for t in terms:
            keyword = t["term"]
            exact = bool(t.get("exact_match"))
            log.info("Checking %r (exact_match=%s)", keyword, exact)
            new_permits = []
            page = 1
            total_pages = None

            while True:
                try:
                    result = _fetch_page(keyword, page, exact_match=exact)
                except Exception as exc:
                    log.error("API error on page %d for %r: %s", page, keyword, exc)
                    where = f" (stopped at page {page} of {total_pages})" if total_pages else ""
                    run["missed_terms"].append(keyword)
                    run["problems"].append(f"{keyword}: {_safe_reason(exc)}{where}")
                    break

                entities = result.get("EntityResults") or []
                total_pages = result.get("TotalPages") or 1
                page_new = 0
                page_changes: list[dict] = []

                for e in entities:
                    cid = e.get("CaseId")
                    if not cid:
                        continue
                    new_vals = {
                        "status":      e.get("CaseStatus"),
                        "address":     e.get("AddressDisplay"),
                        "issue_date":  (e.get("IssueDate") or "")[:10],
                        "description": e.get("Description") or "",
                    }
                    existing = conn.execute(
                        "SELECT status, issue_date, description, address, favorite, case_number "
                        "FROM permits WHERE case_id = ?",
                        (cid,),
                    ).fetchone()

                    if existing is None:
                        conn.execute(
                            """INSERT INTO permits
                               (case_id, case_number, case_type, status, address,
                                apply_date, issue_date, description, keyword, first_seen)
                               VALUES (?,?,?,?,?,?,?,?,?,?)""",
                            (
                                cid,
                                e.get("CaseNumber"),
                                e.get("CaseType"),
                                new_vals["status"],
                                new_vals["address"],
                                (e.get("ApplyDate") or "")[:10],
                                new_vals["issue_date"],
                                new_vals["description"],
                                keyword,
                                now,
                            ),
                        )
                        new_permits.append(e)
                        page_new += 1
                        continue

                    diffs = {
                        f: ((existing[f] or ""), (new_vals[f] or ""))
                        for f in _WATCHED_FIELDS
                        if (existing[f] or "") != (new_vals[f] or "")
                    }
                    if diffs:
                        conn.execute(
                            "UPDATE permits SET status=?, issue_date=?, description=?, address=? "
                            "WHERE case_id=?",
                            (
                                new_vals["status"], new_vals["issue_date"],
                                new_vals["description"], new_vals["address"], cid,
                            ),
                        )
                        if existing["favorite"]:
                            page_changes.append({
                                "case_id":     cid,
                                "case_number": existing["case_number"],
                                "keyword":     keyword,
                                "diffs":       diffs,
                            })

                # Save page by page: a later failure keeps what was read, and the
                # write lock is not held while waiting for the portal.
                conn.commit()
                run["pages_read"] += 1
                run["new_found"] += page_new
                run["favorite_changes"].extend(page_changes)
                log.info("  page %d/%d — %d new", page, total_pages, page_new)

                # Results are sorted by relevance, not date, so a new permit can
                # land on any page: always read them all (no early stop).
                if page >= total_pages:
                    break
                page += 1
                time.sleep(PAGE_DELAY)

            run["terms_done"] += 1
            if new_permits:
                log.info("%d new permit(s) for %r:", len(new_permits), keyword)
                for e in new_permits:
                    log.info(
                        "  %s | %s | %s | %s",
                        e.get("CaseNumber"),
                        e.get("CaseType"),
                        e.get("AddressDisplay"),
                        (e.get("ApplyDate") or "")[:10],
                    )
            else:
                log.info("No new permits for %r", keyword)


def get_last_run() -> dict | None:
    """The latest run in the same shape run_check returns, plus last_ok_at."""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        ok = conn.execute("SELECT MAX(ran_at) FROM runs WHERE status = 'ok'").fetchone()[0]
    if not row:
        return None
    return {
        "ran_at": row["ran_at"],
        "status": row["status"],
        "new_found": row["new_found"],
        "error": row["error"],
        "missed_terms": json.loads(row["missed_terms"] or "[]"),
        "last_ok_at": ok,
    }


def describe_run(run: dict) -> str:
    """One plain sentence for a run, shared by the list page and "Run check now"."""
    new = run["new_found"]
    if run["status"] == "ok":
        return f"{new} new" if not run["error"] else f"{new} new ({run['error']})"
    if run["status"] == "partial":
        return f"only partly worked, {new} new found so far"
    if run["status"] == "failed":
        return "failed" + (f", {new} new found before it stopped" if new else "")
    return f"{new} new (not known whether this check fully worked)"
