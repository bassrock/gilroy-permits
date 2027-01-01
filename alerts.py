import html
import logging
import smtplib
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage

from checker import get_db

log = logging.getLogger(__name__)

_FIELDS = ("host", "port", "username", "password", "use_tls", "use_ssl",
           "from_addr", "to_addr", "base_url", "enabled")
MASKED = "***"


def get_smtp_settings() -> dict | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM smtp_settings WHERE id=1").fetchone()
    return dict(row) if row else None


def get_smtp_settings_safe() -> dict:
    """Same as get_smtp_settings but with password masked. Always returns a dict."""
    s = get_smtp_settings() or {}
    out = {k: s.get(k) for k in _FIELDS}
    out["port"] = out["port"] or 587
    out["use_tls"] = 1 if s.get("use_tls", 1) else 0
    out["use_ssl"] = 1 if s.get("use_ssl", 0) else 0
    out["enabled"] = 1 if s.get("enabled", 0) else 0
    out["password"] = MASKED if s.get("password") else ""
    return out


def save_smtp_settings(**fields) -> None:
    current = get_smtp_settings() or {}
    # Preserve password if caller sent the mask sentinel
    if fields.get("password") == MASKED:
        fields["password"] = current.get("password")
    merged = {k: fields.get(k, current.get(k)) for k in _FIELDS}
    # Normalize booleans
    for b in ("use_tls", "use_ssl", "enabled"):
        merged[b] = 1 if merged.get(b) else 0
    merged["port"] = int(merged.get("port") or 587)
    merged["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    cols = list(merged.keys())
    placeholders = ",".join("?" for _ in cols)
    assignments = ",".join(f"{c}=excluded.{c}" for c in cols)
    sql = (
        f"INSERT INTO smtp_settings (id,{','.join(cols)}) VALUES (1,{placeholders}) "
        f"ON CONFLICT(id) DO UPDATE SET {assignments}"
    )
    with get_db() as conn:
        conn.execute(sql, [merged[c] for c in cols])
    log.info("Saved SMTP settings (enabled=%s, host=%s)", merged["enabled"], merged["host"])


def _send(subject: str, body_html: str) -> bool:
    """Send one email. Returns False when alerts are switched off."""
    s = get_smtp_settings()
    if not s or not s.get("enabled"):
        log.info("SMTP disabled or unconfigured — skipping send")
        return False
    if not (s.get("host") and s.get("from_addr") and s.get("to_addr")):
        raise ValueError("SMTP host / from_addr / to_addr must be set")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = s["from_addr"]
    msg["To"] = s["to_addr"]
    msg.set_content("This message has an HTML body. View it in an HTML-capable client.")
    msg.add_alternative(body_html, subtype="html")

    smtp_cls = smtplib.SMTP_SSL if s.get("use_ssl") else smtplib.SMTP
    accepted = False
    try:
        with smtp_cls(s["host"], int(s["port"] or 587), timeout=30) as srv:
            if s.get("use_tls") and not s.get("use_ssl"):
                srv.starttls()
            if s.get("username"):
                srv.login(s["username"], s.get("password") or "")
            srv.send_message(msg)
            accepted = True
    except Exception as exc:
        # An error while closing the connection comes after the server took the
        # message; treating it as a failed send would make the caller send it again.
        if not accepted:
            raise
        log.warning("Mail server error after accepting the message: %s", exc)
    log.info("Sent email %r to %s", subject, s["to_addr"])
    return True


def send_test() -> None:
    body = (
        "<p>This is a test email from the Gilroy permits checker.</p>"
        "<p style='color:#6b7280;font-size:.85rem'>If you got this, alerts are configured correctly.</p>"
    )
    _send("Gilroy permits — test email", body)


def _render_diff_html(changes: list[dict], base_url: str) -> str:
    rows = []
    for c in changes:
        link = f"{base_url.rstrip('/')}/permit/{c['case_id']}" if base_url else None
        title_html = (
            f'<a href="{html.escape(link)}" style="color:#2563eb;text-decoration:none">'
            f'{html.escape(c["case_number"] or c["case_id"])}</a>'
            if link else html.escape(c["case_number"] or c["case_id"])
        )
        diff_rows = "".join(
            f'<tr><td style="padding:.15rem .6rem;color:#6b7280;font-size:.8rem">{html.escape(f)}</td>'
            f'<td style="padding:.15rem .6rem;font-size:.85rem">'
            f'<span style="color:#9ca3af;text-decoration:line-through">{html.escape(old) or "—"}</span>'
            f' &rarr; <strong>{html.escape(new) or "—"}</strong></td></tr>'
            for f, (old, new) in c["diffs"].items()
        )
        rows.append(
            '<div style="border:1px solid #e5e7eb;border-radius:.5rem;padding:.75rem 1rem;margin-bottom:.75rem;background:#fff">'
            f'<div style="font-weight:600;margin-bottom:.4rem">{title_html} '
            f'<span style="color:#6b7280;font-weight:400;font-size:.8rem">· keyword: {html.escape(c.get("keyword") or "")}</span></div>'
            f'<table style="border-collapse:collapse">{diff_rows}</table>'
            '</div>'
        )
    return (
        '<div style="font-family:system-ui,-apple-system,sans-serif;background:#f3f4f6;padding:1.5rem;color:#1f2937">'
        f'<h2 style="font-size:1.1rem;margin:0 0 1rem">{len(changes)} favorited permit(s) updated</h2>'
        + "".join(rows)
        + '</div>'
    )


def send_change_digest(changes: list[dict]) -> None:
    if not changes:
        return
    s = get_smtp_settings()
    if not s or not s.get("enabled"):
        log.info("SMTP disabled — %d favorite change(s) not sent", len(changes))
        return
    base_url = s.get("base_url") or ""
    subject = f"Gilroy permits: {len(changes)} favorite(s) updated"
    _send(subject, _render_diff_html(changes, base_url))


# ---------------------------------------------------------------------------
# "The daily check is not working" / "working again" emails
# ---------------------------------------------------------------------------

def _day_is_bad(conn, day: str) -> bool:
    """True when no check on this UTC day fully worked. A day without any check is
    bad too; 'unknown' runs (from before outcomes were recorded) never count as bad."""
    statuses = {r[0] for r in conn.execute(
        "SELECT status FROM runs WHERE substr(ran_at, 1, 10) = ?", (day,)
    )}
    return not statuses & {"ok", "unknown"}


def _set_outage_sent(value: str | None) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO health_alert (id, outage_sent_at) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET outage_sent_at = excluded.outage_sent_at",
            (value,),
        )


def _send_once(subject: str, body_html: str, before: str | None, after: str | None) -> bool:
    """Save the new state first, then send; put the old state back if sending raises.

    This order means a crash or restart halfway can lose an email, never repeat one.
    """
    _set_outage_sent(after)
    try:
        return _send(subject, body_html)
    except Exception:
        _set_outage_sent(before)
        raise


def update_health_alert(run: dict) -> None:
    """Email the owner about an outage or a recovery, at most once each.

    Call only after the scheduled daily check, never after a start-up or manual run.
    `run` is the result of that check. Raises if the email cannot be sent; the next
    daily check then tries again.
    """
    today = run["ran_at"][:10]
    yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    with get_db() as conn:
        row = conn.execute("SELECT outage_sent_at FROM health_alert WHERE id = 1").fetchone()
        sent_at = row[0] if row else None
        first_day = (conn.execute("SELECT MIN(ran_at) FROM runs").fetchone()[0] or today)[:10]
        last_ok = conn.execute("SELECT MAX(ran_at) FROM runs WHERE status = 'ok'").fetchone()[0]
        two_bad_days = (
            first_day <= yesterday  # a new install has no yesterday to judge
            and _day_is_bad(conn, yesterday) and _day_is_bad(conn, today)
        )

    if sent_at:
        # An ok run with an error note searched nothing (no terms switched on).
        if run["status"] == "ok" and not run["error"]:
            if not _send_once(
                "Gilroy permits: working again",
                f"<p>The daily permit check is working again. Today's check ({today}) read "
                f"every search term and found {run['new_found']} new permit(s).</p>",
                before=sent_at, after=None,
            ):
                log.info("Checks recovered, but email is off: no message sent")
        return
    if not two_bad_days:
        return

    missed = ", ".join(run["missed_terms"]) or "not known"
    last_ok_text = f"{last_ok[:16].replace('T', ' ')} UTC" if last_ok else "none recorded yet"
    body = (
        f"<p>No permit check fully worked on {yesterday} or {today} (UTC). "
        "New permits may be missing from the list.</p>"
        f"<p>Search terms missed today: {html.escape(missed)}<br>"
        f"Reason: {html.escape(run['error'] or 'not known')}<br>"
        f"Last check that fully worked: {last_ok_text}</p>"
        "<p>The app keeps trying every day. You will get one more email when it works again.</p>"
    )
    base_url = (get_smtp_settings() or {}).get("base_url")
    if base_url:
        body += f'<p><a href="{html.escape(base_url)}">Open the permits page</a></p>'
    if not _send_once("Gilroy permits: the daily check is not working", body,
                      before=None, after=run["ran_at"]):
        _set_outage_sent(None)  # nobody was told, so there is nothing to follow up
        log.warning("Checks failed two days in a row, but email is off: no message sent")
