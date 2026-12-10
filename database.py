import sqlite3
import json
import re
import csv
import io
import threading
from typing import List, Dict, Any, Optional

import config
from models import Lead

# On-disk SQLite: leads, contacted status and de-duplication survive restarts and new scans
_lock = threading.Lock()
_conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row

# Columns added after the first release - created on old databases by init_db()
_NEW_COLUMNS = {"country": "TEXT DEFAULT ''", "region": "TEXT DEFAULT ''", "category": "TEXT DEFAULT ''",
                "scan_id": "TEXT DEFAULT ''", "timezone": "TEXT DEFAULT ''", "hours": "TEXT DEFAULT ''",
                "serial": "TEXT DEFAULT ''", "organized_in": "TEXT DEFAULT ''"}


def init_db():
    with _lock:
        cursor = _conn.cursor()
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            business_name TEXT NOT NULL,
            source TEXT NOT NULL,
            service_needed TEXT NOT NULL,
            website TEXT,
            has_website INTEGER DEFAULT 1,
            location TEXT,
            email TEXT,
            phone TEXT,
            whatsapp TEXT,
            contact_name TEXT,
            social_links TEXT,
            pain_points TEXT,
            intent_level TEXT,
            budget_estimate TEXT,
            audit_score INTEGER,
            audit_summary TEXT,
            ai_pitch TEXT,
            status TEXT DEFAULT 'new',
            created_at TEXT,
            UNIQUE(business_name, phone, website)
        )
        """)
        # One row per scan (even scans that found 0 new leads), so "last scan" never falls back to an older batch
        cursor.execute("CREATE TABLE IF NOT EXISTS scans (scan_id TEXT PRIMARY KEY, lead_count INTEGER, created_at TEXT)")
        # USPTO serial numbers already looked at by trademark scans, so no case is fetched twice
        cursor.execute("CREATE TABLE IF NOT EXISTS tm_checked (serial INTEGER PRIMARY KEY, outcome TEXT, checked_at TEXT)")
        # Website Emergency scan results, one row per lead (the latest check)
        cursor.execute("""CREATE TABLE IF NOT EXISTS site_health (lead_id INTEGER PRIMARY KEY, status TEXT, severity TEXT,
                          tier TEXT, issues TEXT, checked_url TEXT, scan_id TEXT, checked_at TEXT)""")
        existing = {row["name"] for row in cursor.execute("PRAGMA table_info(leads)")}
        for col, ddl in _NEW_COLUMNS.items():
            if col not in existing:
                cursor.execute(f"ALTER TABLE leads ADD COLUMN {col} {ddl}")
        # Trademark leads saved before the serial column existed: take it from "USPTO serial 12345678" in the summary
        for row in cursor.execute("SELECT id, audit_summary FROM leads WHERE source = 'trademark' AND serial = ''").fetchall():
            m = re.search(r"USPTO serial (\d+)", row["audit_summary"] or "")
            if m:
                cursor.execute("UPDATE leads SET serial = ? WHERE id = ?", (m.group(1), row["id"]))
        _conn.commit()


def get_existing_signatures() -> set:
    """Returns set of all existing phone numbers, websites, business names and e-mails to prevent duplicates across scans."""
    with _lock:
        cursor = _conn.cursor()
        cursor.execute("SELECT business_name, phone, website, email FROM leads")
        sigs = set()
        for r in cursor.fetchall():
            if r["email"]:
                sigs.add(r["email"].strip().lower())
            if r["phone"]:
                sigs.add(r["phone"].strip())
            if r["website"]:
                sigs.add(r["website"].strip().lower())
            if r["business_name"]:
                sigs.add(r["business_name"].strip().lower())
        return sigs


def save_lead(lead: Lead) -> Optional[int]:
    """Saves a lead with deduplication."""
    with _lock:
        cursor = _conn.cursor()
        try:
            cursor.execute("""
            INSERT OR IGNORE INTO leads (
                business_name, source, service_needed, category, website, has_website,
                location, country, region, email, phone, whatsapp, contact_name, social_links,
                pain_points, intent_level, budget_estimate, audit_score,
                audit_summary, ai_pitch, status, created_at, scan_id, timezone, hours, serial, organized_in
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                lead.business_name,
                lead.source,
                lead.service_needed,
                lead.category or "",
                lead.website or "",
                1 if lead.has_website else 0,
                lead.location or "Global",
                (lead.country or "").upper(),
                lead.region or "",
                lead.email or "",
                lead.phone or "",
                lead.whatsapp or "",
                lead.contact_name or "",
                json.dumps(lead.social_links or {}),
                json.dumps(lead.pain_points or []),
                lead.intent_level or "High",
                lead.budget_estimate or "Unknown",
                lead.audit_score if lead.audit_score is not None else 50,
                lead.audit_summary or "",
                lead.ai_pitch or "",
                lead.status or "new",
                lead.created_at,
                lead.scan_id or "",
                lead.timezone or "",
                json.dumps(lead.hours) if lead.hours else "",
                lead.serial or "",
                lead.organized_in or ""
            ))
            _conn.commit()
            if cursor.rowcount == 0:
                row = _conn.execute(
                    "SELECT id FROM leads WHERE business_name = ? AND phone = ? AND website = ?",
                    (lead.business_name, lead.phone or "", lead.website or "")
                ).fetchone()
                return row["id"] if row else None
            return cursor.lastrowid
        except Exception as e:
            print(f"DB error: {e}")
            return None


def record_scan(scan_id: str, lead_count: int):
    with _lock:
        _conn.execute("INSERT OR REPLACE INTO scans (scan_id, lead_count, created_at) VALUES (?, ?, datetime('now'))",
                      (scan_id, lead_count))
        _conn.commit()


def tm_checked_serials(low: int, high: int) -> set:
    with _lock:
        return {r[0] for r in _conn.execute("SELECT serial FROM tm_checked WHERE serial BETWEEN ? AND ?", (low, high))}


def tm_mark_checked(serial: int, outcome: str):
    with _lock:
        _conn.execute("INSERT OR REPLACE INTO tm_checked (serial, outcome, checked_at) VALUES (?, ?, datetime('now'))",
                      (serial, outcome))
        _conn.commit()


def tm_highest_checked() -> int:
    with _lock:
        row = _conn.execute("SELECT MAX(serial) FROM tm_checked WHERE outcome != 'missing'").fetchone()
        return row[0] or 0


def get_latest_scan_id() -> str:
    with _lock:
        row = _conn.execute("SELECT MAX(scan_id) FROM scans").fetchone()
        return row[0] or ""


def get_latest_trademark_scan_id() -> str:
    with _lock:
        row = _conn.execute("SELECT MAX(scan_id) FROM leads WHERE source = 'trademark'").fetchone()
        return row[0] or ""


def emergency_candidates(country: str = "ALL", recheck_days: int = 7) -> List[Dict[str, Any]]:
    """Saved business leads (map scans - not trademark filers, whose 'website' is only their e-mail domain) with a
    website and a phone, whose website was not checked in the last `recheck_days` days."""
    query = ("SELECT l.id, l.business_name, l.website, l.country FROM leads l LEFT JOIN site_health h ON h.lead_id = l.id "
             "WHERE l.website != '' AND l.phone != '' AND l.status != 'closed' AND l.source != 'trademark' "
             "AND (h.checked_at IS NULL OR h.checked_at < datetime('now', ?))")
    params: list = [f"-{recheck_days} days"]
    if country and country.upper() != "ALL":
        query += " AND l.country = ?"
        params.append(country.upper())
    with _lock:
        return [dict(r) for r in _conn.execute(query + " ORDER BY l.id DESC", params)]


def save_site_health(lead_id: int, result: Dict[str, Any], scan_id: str):
    with _lock:
        _conn.execute("INSERT OR REPLACE INTO site_health (lead_id, status, severity, tier, issues, checked_url, scan_id, checked_at) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
                      (lead_id, result["status"], result.get("severity", ""), result.get("tier", ""),
                       json.dumps(result.get("issues", [])), result.get("url", ""), scan_id))
        _conn.commit()


def emergency_counts() -> Dict[str, int]:
    with _lock:
        rows = _conn.execute("SELECT tier, COUNT(*) FROM site_health WHERE status = 'emergency' GROUP BY tier").fetchall()
        checked = _conn.execute("SELECT COUNT(*) FROM site_health").fetchone()[0]
    out = {"hot": 0, "verify": 0, "checked": checked}
    out.update({r[0]: r[1] for r in rows if r[0]})
    return out


def set_organized_in(serial: str, place: str):
    with _lock:
        _conn.execute("UPDATE leads SET organized_in = ? WHERE serial = ?", (place, serial))
        _conn.commit()


def get_leads(source: Optional[str] = None, country: Optional[str] = None, service: Optional[str] = None,
              status: Optional[str] = None, search: Optional[str] = None, region: Optional[str] = None,
              limit: int = 200, scan_id: Optional[str] = None) -> List[Dict[str, Any]]:
    with _lock:
        cursor = _conn.cursor()
        query = "SELECT * FROM leads WHERE 1=1"
        params = []

        if scan_id is not None:
            query += " AND scan_id = ?"
            params.append(scan_id)

        if source and source != "all":
            query += " AND source = ?"
            params.append(source)
        if country and country != "all":
            query += " AND country = ?"
            params.append(country.upper())
        if region and region != "all":
            query += " AND region = ?"
            params.append(region)
        if service and service != "all":
            query += " AND service_needed = ?"
            params.append(service)
        if status and status != "all":
            query += " AND status = ?"
            params.append(status)
        if search:
            query += " AND (business_name LIKE ? OR website LIKE ? OR location LIKE ? OR pain_points LIKE ? OR category LIKE ?)"
            s = f"%{search}%"
            params.extend([s, s, s, s, s])

        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)

        cursor.execute(query, params)
        leads = []
        for row in cursor.fetchall():
            item = dict(row)
            try:
                item["social_links"] = json.loads(item["social_links"]) if item["social_links"] else {}
            except Exception:
                item["social_links"] = {}
            try:
                item["pain_points"] = json.loads(item["pain_points"]) if item["pain_points"] else []
            except Exception:
                item["pain_points"] = []
            try:
                item["hours"] = json.loads(item["hours"]) if item.get("hours") else None
            except Exception:
                item["hours"] = None
            leads.append(item)
        return leads


def set_timezone_and_hours(lead_id: int, timezone: str, hours: Optional[dict], hours_checked: bool = True):
    """Backfill for leads saved before opening hours were collected. hours "{}" = checked, none listed."""
    with _lock:
        _conn.execute("UPDATE leads SET timezone = ?, hours = ? WHERE id = ?",
                      (timezone or "", json.dumps(hours) if hours else ("{}" if hours_checked else ""), lead_id))
        _conn.commit()


_DAY_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
# Assumed 9-5 working days when a business lists no hours (0 = Sunday). Qatar's work week is Sun-Thu.
_USUAL_DAYS = {"QA": (0, 1, 2, 3, 4)}


def _usual_hours(country: str) -> dict:
    return {str(d): [[540, 1020]] for d in _USUAL_DAYS.get((country or "").upper(), (1, 2, 3, 4, 5))}


def hours_in_my_time(hours: Optional[dict], tz: str, country: str = "") -> str:
    """
    Business opening hours converted to THIS computer's time zone (the person making the calls), e.g.
    "Mon 07:00 PM - Tue 03:00 AM; ...". Uses the next real date of each weekday so daylight saving is right.
    Businesses without listed hours get the country's usual 9-5 work week, marked "(usual hours)".
    """
    if not tz:
        return ""
    try:
        from zoneinfo import ZoneInfo
        biz_tz = ZoneInfo(tz)
    except Exception:
        return ""
    import datetime as _dt
    listed = bool(hours)
    week = hours if listed else _usual_hours(country)
    today = _dt.datetime.now(biz_tz).date()
    spans = []
    for offset in range(7):
        day = today + _dt.timedelta(days=offset)
        for start, end in sorted(week.get(str((day.weekday() + 1) % 7)) or []):
            midnight = _dt.datetime.combine(day, _dt.time(0), tzinfo=biz_tz)
            s = (midnight + _dt.timedelta(minutes=start)).astimezone()
            e = (midnight + _dt.timedelta(minutes=end)).astimezone()
            spans.append((s.weekday(), s, e))
    spans.sort(key=lambda x: (x[0], x[1].time()))
    text = "; ".join(f"{s:%a %I:%M %p} - {e:%a %I:%M %p}" if s.date() != e.date() else f"{s:%a %I:%M %p}-{e:%I:%M %p}"
                     for _, s, e in spans)
    return text + ("" if listed else " (usual hours - not listed)")


def hours_text(hours: Optional[dict]) -> str:
    """{"1": [[540, 1020]]} -> "Mon 09:00-17:00; ..." for the CSV."""
    if not hours:
        return ""
    parts = []
    for d in range(7):
        ranges = hours.get(str(d)) or []
        if ranges:
            spans = ", ".join(f"{s // 60:02d}:{s % 60:02d}-{min(e, 1439) // 60:02d}:{min(e, 1439) % 60:02d}" if e < 1440
                              else f"{s // 60:02d}:{s % 60:02d}-24:00" for s, e in ranges)
            parts.append(f"{_DAY_NAMES[d]} {spans}")
    return "; ".join(parts)


def update_lead_status(lead_id: int, status: str):
    with _lock:
        cursor = _conn.cursor()
        cursor.execute("UPDATE leads SET status = ? WHERE id = ?", (status, lead_id))
        _conn.commit()


def get_stats() -> Dict[str, Any]:
    with _lock:
        cursor = _conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM leads")
        total = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM leads WHERE intent_level IN ('High', 'Extreme', 'First-Mover')")
        high_intent = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM leads WHERE has_website = 0")
        no_website = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM leads WHERE status = 'contacted'")
        contacted = cursor.fetchone()[0]

        cursor.execute("SELECT source, COUNT(*) as count FROM leads GROUP BY source")
        source_counts = {row["source"]: row["count"] for row in cursor.fetchall()}

        cursor.execute("SELECT service_needed, COUNT(*) as count FROM leads GROUP BY service_needed")
        service_counts = {row["service_needed"]: row["count"] for row in cursor.fetchall()}

        cursor.execute("SELECT country, COUNT(*) as count FROM leads GROUP BY country")
        country_counts = {row["country"] or "?": row["count"] for row in cursor.fetchall()}

        return {
            "total_leads": total,
            "high_intent_leads": high_intent,
            "no_website_leads": no_website,
            "contacted_leads": contacted,
            "by_source": source_counts,
            "by_service": service_counts,
            "by_country": country_counts,
        }


def export_leads_csv(scan_id: Optional[str] = None) -> str:
    """All leads, or only the leads found by one scan when scan_id is given."""
    leads = get_leads(limit=100000, scan_id=scan_id)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "ID", "Business Name", "USPTO Serial No.", "USPTO Record Link", "Category", "Source", "Service Needed", "Website", "Has Website",
        "Location", "Country", "Region", "Timezone", "Opening Hours (business local time)",
        "Opening Hours (YOUR time - call window)",
        "Email", "Phone", "WhatsApp", "Pain Points", "Intent Level",
        "Budget Estimate", "Audit Score", "Audit Summary", "AI Pitch", "Status", "Created At"
    ])
    for l in leads:
        writer.writerow([
            l.get("id"),
            l.get("business_name"),
            l.get("serial") or "",
            (f"https://tsdr.uspto.gov/#caseNumber={l['serial']}&caseType=SERIAL_NO&searchType=statusSearch"
             if l.get("serial") else ""),
            l.get("category"),
            l.get("source"),
            l.get("service_needed"),
            l.get("website"),
            "Yes" if l.get("has_website") else "No",
            l.get("location"),
            l.get("country"),
            l.get("region"),
            l.get("timezone"),
            hours_text(l.get("hours")),
            hours_in_my_time(l.get("hours"), l.get("timezone"), l.get("country")),
            l.get("email"),
            l.get("phone"),
            l.get("whatsapp"),
            " | ".join(l.get("pain_points", [])),
            l.get("intent_level"),
            l.get("budget_estimate"),
            l.get("audit_score"),
            l.get("audit_summary"),
            l.get("ai_pitch"),
            l.get("status"),
            l.get("created_at")
        ])
    return output.getvalue()


def export_trademark_csv(scan_id: Optional[str] = None) -> str:
    """Trademark leads only, in the short USPTO layout: brand (mark) + owner + contact details."""
    leads = get_leads(source="trademark", limit=100000, scan_id=scan_id)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Serial number", "Business name", "Primary telephone number", "Website URL",
                     "Place of organization/citizenship", "Owner name", "Email"])
    for l in leads:
        # The mark (brand name) is kept in the first pain point: 'Filed trademark "MARK" on <date> - ...'
        m = re.match(r'Filed trademark "(.*)" on ', (l.get("pain_points") or [""])[0])
        writer.writerow([
            l.get("serial") or "",
            (m.group(1) if m and m.group(1) else "") or l.get("business_name"),
            l.get("phone"),
            l.get("website"),
            l.get("organized_in") or "",
            l.get("business_name"),
            l.get("email"),
        ])
    return output.getvalue()


def export_emergency_csv(scan_id: Optional[str] = None) -> str:
    """Leads whose website is broken right now: HOT (site online but broken) first, then VERIFY (site gone)."""
    from harvester.site_health import opening_line
    query = ("SELECT l.*, h.severity, h.tier, h.issues, h.checked_url, h.checked_at FROM site_health h "
             "JOIN leads l ON l.id = h.lead_id WHERE h.status = 'emergency'")
    params = []
    if scan_id:
        query += " AND h.scan_id = ?"
        params.append(scan_id)
    query += (" ORDER BY CASE h.tier WHEN 'hot' THEN 0 ELSE 1 END, CASE h.severity WHEN 'critical' THEN 0 ELSE 1 END, "
              "l.country, l.business_name")
    with _lock:
        rows = [dict(r) for r in _conn.execute(query, params)]
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Priority", "Business name", "Category", "Phone (listed business number)", "Email", "Website",
                     "Problem", "Evidence (what we saw - re-checked)", "Location", "Country",
                     "Call window (YOUR time)", "What to say", "Checked at (UTC)", "Lead status"])
    for r in rows:
        issues = json.loads(r["issues"] or "[]")
        try:
            hours = json.loads(r["hours"]) if r.get("hours") else None
        except Exception:
            hours = None
        writer.writerow([
            "HOT - site online but broken" if r["tier"] == "hot" else "VERIFY - site gone, confirm business is open first",
            r["business_name"], r.get("category") or "", r.get("phone") or "", r.get("email") or "", r.get("website") or "",
            " | ".join(i["title"] for i in issues),
            " | ".join(i["evidence"] for i in issues),
            r.get("location") or "", r.get("country") or "",
            hours_in_my_time(hours, r.get("timezone") or "", r.get("country") or ""),
            opening_line(r["business_name"], r.get("website") or "", issues[0]) if issues else "",
            r["checked_at"], r.get("status") or "",
        ])
    return output.getvalue()


def clear_all_leads():
    with _lock:
        cursor = _conn.cursor()
        cursor.execute("DELETE FROM leads")
        cursor.execute("DELETE FROM scans")
        _conn.commit()
