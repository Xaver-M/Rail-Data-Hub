"""
health_check.py – checks the daily crawler run against the last 7 days and mails a report
if something looks wrong.

Runs on the VM right after rdh-crawlers.service (OnSuccess/OnFailure, see
deploy/install_systemd.sh). It looks at the database, not at the crawler logs, because
the failures that matter often look "successful" in the logs (crawler finished with 0
records, run cut off by the timeout while half of the corridors were still missing).

Checks
  1. Coverage: every (source, route_id) that delivered data on >= 3 of the last 7 days
     is expected today.  red = 0 records today, yellow = < 50 % of its 7-day median.
     source = operator for rail/bus, "google_flights" for all flight rows (airlines
     vary from day to day, the corridor is what matters).
  2. Operator totals: same rule per source (catches a crawler that is down completely).
  3. Run: result of rdh-crawlers.service (timeout / failure) and crawlers marked FAILED
     or running > 3x their usual time (scheduler logs).

Mail: only if there is a red/yellow finding; additionally a short "all OK" mail on
HEALTH_HEARTBEAT_WEEKDAY (default Monday), so a silently broken check gets noticed.

Settings (.env):
  ALERT_SMTP_HOST, ALERT_SMTP_PORT (587 = STARTTLS, 465 = SSL), ALERT_SMTP_USER,
  ALERT_SMTP_PASSWORD, ALERT_MAIL_FROM, ALERT_MAIL_TO (comma-separated)
  HEALTH_IGNORE            sources not checked (default: db,db_parsebot – known gap)
  HEALTH_HEARTBEAT_WEEKDAY 0=Monday ... 6=Sunday, -1 = never (default 0)

Usage:
  python scheduler/health_check.py                     # check today, mail if needed
  python scheduler/health_check.py --dry-run           # print the report, never mail
  python scheduler/health_check.py --date 2026-12-11 --dry-run   # check a past day
"""

import argparse
import glob
import os
import re
import smtplib
import ssl
import statistics
import subprocess
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dotenv import load_dotenv

load_dotenv()

HISTORY_DAYS = 7
MIN_HISTORY_DAYS = 3        # a key must have delivered on >= 3 of the last 7 days to be expected
YELLOW_RATIO = 0.5
SLOW_FACTOR = 3.0           # crawler runtime > 3x its median ...
SLOW_MIN_S = 20 * 60        # ... and > 20 minutes
FLIGHT_SOURCE = "google_flights"
LOG_DIR = os.path.join(os.path.dirname(__file__), "..", "logs")


# ─────────────────────────────────────────────────────────────
# DATA
# ─────────────────────────────────────────────────────────────

def daily_counts(day: date) -> dict:
    """{(source, route_id): {date: n}} for the day and the HISTORY_DAYS before it (UTC days)."""
    import psycopg2
    conn = psycopg2.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=os.getenv("DB_PORT", "5432"),
        dbname=os.getenv("DB_NAME", "rail_data"),
        user=os.getenv("DB_USER", "rail_user"),
        password=os.getenv("DB_PASSWORD"),
    )
    start = datetime.combine(day - timedelta(days=HISTORY_DAYS), datetime.min.time(), timezone.utc)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), timezone.utc)
    with conn, conn.cursor() as cur:
        cur.execute("""
            SELECT CASE WHEN fare_class LIKE 'economy\\_%%' THEN %s ELSE operator END AS source,
                   COALESCE(route_id, '?') AS route_id,
                   (collected_at AT TIME ZONE 'UTC')::date AS day,
                   COUNT(*)
            FROM price_observations
            WHERE collected_at >= %s AND collected_at < %s
            GROUP BY 1, 2, 3
        """, (FLIGHT_SOURCE, start, end))
        rows = cur.fetchall()
    conn.close()

    counts = defaultdict(dict)
    for source, route_id, d, n in rows:
        counts[(source, route_id)][d] = n
    return counts


def classify(per_day: dict, day: date):
    """-> (status, today, median) or None if the key is not expected today."""
    hist = [per_day.get(day - timedelta(days=i), 0) for i in range(1, HISTORY_DAYS + 1)]
    delivered = [n for n in hist if n > 0]
    if len(delivered) < MIN_HISTORY_DAYS:
        return None
    med = statistics.median(delivered)
    today = per_day.get(day, 0)
    if today == 0:
        return "red", today, med
    if today < YELLOW_RATIO * med:
        return "yellow", today, med
    return "ok", today, med


def check_coverage(counts: dict, day: date, ignore: set):
    findings, n_expected = [], 0
    totals = defaultdict(lambda: defaultdict(int))
    for (source, route_id), per_day in counts.items():
        if source in ignore:
            continue
        for d, n in per_day.items():
            totals[source][d] += n
        res = classify(per_day, day)
        if res is None:
            continue
        n_expected += 1
        if res[0] != "ok":
            findings.append((res[0], source, route_id, res[1], res[2]))

    op_findings = []
    for source, per_day in totals.items():
        res = classify(per_day, day)
        if res and res[0] != "ok":
            op_findings.append((res[0], source, res[1], res[2]))
    return findings, op_findings, n_expected


# ─────────────────────────────────────────────────────────────
# RUN (systemd + scheduler log)
# ─────────────────────────────────────────────────────────────

def service_result() -> str | None:
    try:
        out = subprocess.run(["systemctl", "show", "rdh-crawlers.service", "-p", "Result"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return out.split("=", 1)[1] if "=" in out else None
    except Exception:
        return None             # not on the VM / no systemd


RUN_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2}) [\d:]+ \| \w+ \| Crawler (\S+) (finished|FAILED) after (\d+)s")


def scheduler_runs() -> dict:
    """{crawler: {date: (status, seconds)}} from all scheduler logs (rotated ones included)."""
    runs = defaultdict(dict)
    for path in glob.glob(os.path.join(LOG_DIR, "scheduler*.log")):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = RUN_LINE.match(line)
                    if m:
                        d = date.fromisoformat(m.group(1))
                        runs[m.group(2)][d] = (m.group(3), int(m.group(4)))
        except OSError:
            pass
    return runs


def check_run(day: date, ignore: set) -> list[str]:
    issues = []
    if day == datetime.now(timezone.utc).date():
        result = service_result()
        if result and result != "success":
            hint = " (cut off by the time limit – crawlers at the end of the run are incomplete)" \
                if result == "timeout" else ""
            issues.append(f"rdh-crawlers.service result: {result}{hint}")

    for crawler, per_day in sorted(scheduler_runs().items()):
        if crawler in ignore or day not in per_day:
            continue
        status, secs = per_day[day]
        if status == "FAILED":
            issues.append(f"Crawler {crawler} FAILED after {secs // 60} min")
            continue
        hist = [s for d, (st, s) in per_day.items()
                if st == "finished" and day - timedelta(days=HISTORY_DAYS) <= d < day]
        if len(hist) >= MIN_HISTORY_DAYS:
            med = statistics.median(hist)
            if secs > SLOW_FACTOR * med and secs > SLOW_MIN_S:
                issues.append(f"Crawler {crawler} took {secs // 60} min (usually {med / 60:.0f} min)")
    return issues


# ─────────────────────────────────────────────────────────────
# REPORT + MAIL
# ─────────────────────────────────────────────────────────────

def build_report(day, findings, op_findings, n_expected, run_issues):
    reds = [f for f in findings if f[0] == "red"]
    yellows = [f for f in findings if f[0] == "yellow"]
    op_red = [f for f in op_findings if f[0] == "red"]
    problem = bool(findings or op_findings or run_issues)

    if problem:
        parts = []
        if run_issues:
            parts.append("run problem")
        if reds or op_red:
            parts.append(f"{len(reds)} routes without data")
        if yellows:
            parts.append(f"{len(yellows)} routes low")
        subject = f"[RDH] Crawler check {day:%d.%m.%Y}: " + ", ".join(parts)
    else:
        subject = f"[RDH] Crawler check {day:%d.%m.%Y}: all OK ({n_expected} routes)"

    lines = [f"Rail Data Hub – daily crawler check for {day:%A, %d.%m.%Y} (UTC)",
             f"Expected route/source combinations: {n_expected} "
             f"(delivered on >= {MIN_HISTORY_DAYS} of the last {HISTORY_DAYS} days)", ""]

    if run_issues:
        lines += ["RUN", *[f"  ! {i}" for i in run_issues], ""]

    if op_findings:
        lines += ["SOURCES (total records today vs. 7-day median)"]
        for status, source, today, med in sorted(op_findings):
            lines.append(f"  {'RED   ' if status == 'red' else 'YELLOW'} {source:<18} {today:>7} (usually {med:,.0f})")
        lines.append("")

    for title, group in (("RED – no data today", reds), ("YELLOW – less than half of usual", yellows)):
        if not group:
            continue
        lines.append(title)
        by_source = defaultdict(list)
        for _, source, route_id, today, med in group:
            by_source[source].append((route_id, today, med))
        for source in sorted(by_source):
            items = sorted(by_source[source])
            lines.append(f"  {source} ({len(items)})")
            for route_id, today, med in items:
                lines.append(f"      {route_id:<28} {today:>6} (usually {med:,.0f})")
        lines.append("")

    if not problem:
        lines.append("Everything delivered as usual.")
    lines += ["", "Logs on the VM: ~/Rail-Data-Hub/logs/   |   "
                  "re-check: venv/bin/python scheduler/health_check.py --dry-run"]
    return problem, subject, "\n".join(lines)


def send_mail(subject: str, body: str):
    host = os.getenv("ALERT_SMTP_HOST")
    to = [a.strip() for a in os.getenv("ALERT_MAIL_TO", "").split(",") if a.strip()]
    if not host or not to:
        raise RuntimeError("ALERT_SMTP_HOST / ALERT_MAIL_TO not set in .env")
    port = int(os.getenv("ALERT_SMTP_PORT", "587"))
    user, password = os.getenv("ALERT_SMTP_USER"), os.getenv("ALERT_SMTP_PASSWORD")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.getenv("ALERT_MAIL_FROM") or user
    msg["To"] = ", ".join(to)
    msg.set_content(body)

    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
            if user:
                s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls(context=ctx)
            if user:
                s.login(user, password)
            s.send_message(msg)


def main() -> int:
    ap = argparse.ArgumentParser(description="Check the daily crawler run and mail problems.")
    ap.add_argument("--date", help="UTC day to check (YYYY-MM-DD), default today")
    ap.add_argument("--dry-run", action="store_true", help="print the report, do not send mail")
    ap.add_argument("--force-mail", action="store_true", help="send the mail even if all is OK")
    args = ap.parse_args()

    day = date.fromisoformat(args.date) if args.date else datetime.now(timezone.utc).date()
    ignore = {s.strip() for s in os.getenv("HEALTH_IGNORE", "db,db_parsebot").split(",") if s.strip()}

    counts = daily_counts(day)
    findings, op_findings, n_expected = check_coverage(counts, day, ignore)
    run_issues = check_run(day, ignore)
    problem, subject, body = build_report(day, findings, op_findings, n_expected, run_issues)

    print(subject)
    print(body)

    heartbeat_day = int(os.getenv("HEALTH_HEARTBEAT_WEEKDAY", "0"))
    if args.dry_run:
        return 0
    if problem or args.force_mail or day.weekday() == heartbeat_day:
        send_mail(subject, body)
        print("-> mail sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
