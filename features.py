"""SmartAttend extra features.

Reports with filters (Excel + PDF), warning levels and "safe to skip" advice,
student portal + calendar, leave requests, email / WhatsApp alerts,
absence early-warning projection, rotating-QR attendance with geofence and
proxy detection, audit log, account creation and change password.

The module never imports app.py. app.py calls register(app, get_db).
"""
import calendar
import hmac
import hashlib
import math
import os
import secrets
import smtplib
import socket
import time
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from functools import wraps
from io import BytesIO
from urllib.parse import quote

from flask import (flash, jsonify, redirect, render_template, request,
                   send_file, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------- settings
TARGET = 75                  # required attendance %
CRITICAL = 60                # below this -> Critical
LATE_COUNTS_AS_PRESENT = True
QR_WINDOW = 30               # seconds a QR token stays valid (plus one grace window)
PROJECTION_SESSIONS = 10     # sessions used by the early-warning projection
ALERT_COOLDOWN_DAYS = 7      # do not email the same student/class/level again within this time
STAFF = ("admin", "teacher")


# ---------------------------------------------------------------- helpers
def as_date(v):
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


def as_dt(v):
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    return datetime.fromisoformat(str(v))


def parse_date(text):
    try:
        return date.fromisoformat((text or "").strip())
    except ValueError:
        return None


def login_required(view):
    @wraps(view)
    def wrapped(*a, **k):
        if "user_id" not in session:
            return redirect(url_for("login"))
        return view(*a, **k)
    return wrapped


def role_required(*roles):
    def deco(view):
        @wraps(view)
        def wrapped(*a, **k):
            if "user_id" not in session:
                return redirect(url_for("login"))
            if session.get("role") not in roles:
                flash("You do not have permission to open that page.", "warning")
                return redirect(url_for("dashboard"))
            return view(*a, **k)
        return wrapped
    return deco


staff_required = role_required(*STAFF)
admin_required = role_required("admin")
student_required = role_required("student")


class Conn:
    """Tiny context manager: with Conn(get_db) as c: c.cur / c.db"""
    def __init__(self, get_db):
        self.get_db = get_db

    def __enter__(self):
        self.db = self.get_db()
        self.cur = self.db.cursor(dictionary=True)
        return self

    def __exit__(self, *exc):
        try:
            self.cur.close()
        finally:
            self.db.close()


def audit(cur, action, details=""):
    """Write one audit row. The caller commits."""
    cur.execute("INSERT INTO audit_log (user_id, user_name, action, details) VALUES (%s,%s,%s,%s)",
                (session.get("user_id"), session.get("name"), action, str(details)[:2000]))


# ---------------------------------------------------------------- schema
def ensure_schema(get_db):
    """Create / upgrade the tables used by the extra features. Safe to run on every start."""
    db = get_db()
    cur = db.cursor()
    try:
        cur.execute("""SELECT COLUMN_TYPE FROM information_schema.COLUMNS
                       WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='attendance' AND COLUMN_NAME='status'""")
        row = cur.fetchone()
        if row and "Excused" not in str(row[0]):
            cur.execute("ALTER TABLE attendance MODIFY status "
                        "ENUM('Present','Absent','Late','Excused') NOT NULL")
        for col, ddl in (("parent_name", "VARCHAR(100)"), ("parent_phone", "VARCHAR(25)"),
                         ("parent_email", "VARCHAR(100)")):
            cur.execute("""SELECT COUNT(*) FROM information_schema.COLUMNS
                           WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='students' AND COLUMN_NAME=%s""", (col,))
            if cur.fetchone()[0] == 0:
                cur.execute(f"ALTER TABLE students ADD COLUMN {col} {ddl} NULL")
        cur.execute("""CREATE TABLE IF NOT EXISTS leave_requests (
            leave_id INT AUTO_INCREMENT PRIMARY KEY,
            student_id INT NOT NULL,
            from_date DATE NOT NULL,
            to_date DATE NOT NULL,
            reason VARCHAR(255) NOT NULL,
            status ENUM('Pending','Approved','Rejected') NOT NULL DEFAULT 'Pending',
            reviewed_by INT NULL,
            reviewed_at DATETIME NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (student_id) REFERENCES students(student_id) ON DELETE CASCADE
        )""")
        cur.execute("""CREATE TABLE IF NOT EXISTS audit_log (
            log_id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NULL,
            user_name VARCHAR(100),
            action VARCHAR(60) NOT NULL,
            details TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        cur.execute("""CREATE TABLE IF NOT EXISTS qr_sessions (
            qr_id INT AUTO_INCREMENT PRIMARY KEY,
            class_id INT NOT NULL,
            secret VARCHAR(64) NOT NULL,
            session_date DATE NOT NULL,
            started_at DATETIME NOT NULL,
            expires_at DATETIME NOT NULL,
            late_after_min INT NOT NULL DEFAULT 10,
            lat DOUBLE NULL,
            lng DOUBLE NULL,
            radius_m INT NULL,
            created_by INT NOT NULL,
            is_active TINYINT NOT NULL DEFAULT 1,
            FOREIGN KEY (class_id) REFERENCES classes(class_id) ON DELETE CASCADE
        )""")
        cur.execute("""CREATE TABLE IF NOT EXISTS qr_scans (
            scan_id INT AUTO_INCREMENT PRIMARY KEY,
            qr_id INT NOT NULL,
            student_id INT NOT NULL,
            device_id VARCHAR(64),
            ip VARCHAR(45),
            user_agent VARCHAR(255),
            lat DOUBLE NULL,
            lng DOUBLE NULL,
            distance_m INT NULL,
            status VARCHAR(10) NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (qr_id, student_id),
            FOREIGN KEY (qr_id) REFERENCES qr_sessions(qr_id) ON DELETE CASCADE
        )""")
        cur.execute("""CREATE TABLE IF NOT EXISTS alert_log (
            alert_id INT AUTO_INCREMENT PRIMARY KEY,
            student_id INT NOT NULL,
            class_id INT NOT NULL,
            level VARCHAR(10) NOT NULL,
            recipient VARCHAR(100),
            sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        db.commit()
    finally:
        cur.close()
        db.close()


# ---------------------------------------------------------------- core attendance maths
def attendance_insight(attended, total):
    """Level + plain-language advice (safe-to-skip / recovery plan)."""
    attended, total = int(attended or 0), int(total or 0)
    if total == 0:
        return {"level": "none", "label": "No records", "advice": "No sessions recorded yet."}
    pct = 100 * attended / total
    if pct >= TARGET:
        skip = max(0, math.floor(attended * 100 / TARGET - total))
        advice = (f"Can miss {skip} more session{'s' if skip != 1 else ''} and stay above {TARGET}%."
                  if skip else f"On the edge: missing the next session drops below {TARGET}%.")
        return {"level": "good", "label": "On track", "advice": advice}
    need = math.ceil((TARGET * total - 100 * attended) / (100 - TARGET))
    level, label = ("critical", "Critical") if pct < CRITICAL else ("warning", "Warning")
    return {"level": level, "label": label,
            "advice": f"Needs {need} consecutive session{'s' if need != 1 else ''} to reach {TARGET}%."}


def fetch_report_rows(cur, class_id=None, student_id=None, d_from=None, d_to=None):
    """One row per student-per-class. Excused days are left out of the percentage."""
    join_extra, params = "", []
    if d_from:
        join_extra += " AND a.attendance_date >= %s"
        params.append(d_from)
    if d_to:
        join_extra += " AND a.attendance_date <= %s"
        params.append(d_to)
    where, wparams = [], []
    if class_id:
        where.append("cl.class_id=%s")
        wparams.append(class_id)
    if student_id:
        where.append("s.student_id=%s")
        wparams.append(student_id)
    sql = f"""SELECT s.student_id, s.full_name, s.registration_no, s.email, s.parent_name,
                     s.parent_phone, s.parent_email, cl.class_id, cl.class_name,
              COALESCE(SUM(CASE WHEN a.status='Present' THEN 1 ELSE 0 END),0) AS n_present,
              COALESCE(SUM(CASE WHEN a.status='Late' THEN 1 ELSE 0 END),0) AS n_late,
              COALESCE(SUM(CASE WHEN a.status='Absent' THEN 1 ELSE 0 END),0) AS n_absent,
              COALESCE(SUM(CASE WHEN a.status='Excused' THEN 1 ELSE 0 END),0) AS n_excused
              FROM students s
              JOIN enrollments e ON s.student_id=e.student_id
              JOIN classes cl ON e.class_id=cl.class_id
              LEFT JOIN attendance a ON e.enrollment_id=a.enrollment_id{join_extra}
              {('WHERE ' + ' AND '.join(where)) if where else ''}
              GROUP BY e.enrollment_id, s.student_id, s.full_name, s.registration_no, s.email,
                       s.parent_name, s.parent_phone, s.parent_email, cl.class_id, cl.class_name
              ORDER BY s.full_name, cl.class_name"""
    cur.execute(sql, tuple(params + wparams))
    rows = cur.fetchall()
    for r in rows:
        present, late = int(r["n_present"]), int(r["n_late"])
        absent, excused = int(r["n_absent"]), int(r["n_excused"])
        attended = present + (late if LATE_COUNTS_AS_PRESENT else 0)
        total = present + late + absent
        r.update(present=present, attended=attended, late=late, absent=absent, excused=excused, total=total,
                 percentage=round(100 * attended / total, 1) if total else None)
        r.update(attendance_insight(attended, total))
    return rows


def summarize(rows):
    return {"critical": sum(r["level"] == "critical" for r in rows),
            "warning": sum(r["level"] == "warning" for r in rows),
            "good": sum(r["level"] == "good" for r in rows)}


# ---------------------------------------------------------------- dashboard charts
def dashboard_extras(cur):
    att = "('Present','Late')" if LATE_COUNTS_AS_PRESENT else "('Present')"
    cur.execute(f"""SELECT cl.class_name, cl.section,
        SUM(CASE WHEN a.status IN {att} THEN 1 ELSE 0 END) AS att,
        SUM(CASE WHEN a.status IN ('Present','Late','Absent') THEN 1 ELSE 0 END) AS tot
        FROM classes cl JOIN enrollments e ON e.class_id=cl.class_id
        JOIN attendance a ON a.enrollment_id=e.enrollment_id
        GROUP BY cl.class_id, cl.class_name, cl.section""")
    class_bars = []
    for r in cur.fetchall():
        if r["tot"]:
            pct = round(100 * int(r["att"]) / int(r["tot"]))
            level = "good" if pct >= TARGET else ("warning" if pct >= CRITICAL else "critical")
            name = r["class_name"] + (f" {r['section']}" if r["section"] else "")
            class_bars.append({"name": name, "pct": pct, "level": level})
    class_bars = sorted(class_bars, key=lambda x: -x["pct"])[:8]

    start = date.today() - timedelta(days=29)
    cur.execute(f"""SELECT a.attendance_date AS d,
        SUM(CASE WHEN a.status IN {att} THEN 1 ELSE 0 END) AS att,
        SUM(CASE WHEN a.status IN ('Present','Late','Absent') THEN 1 ELSE 0 END) AS tot
        FROM attendance a WHERE a.attendance_date >= %s GROUP BY a.attendance_date""", (start,))
    W, H, PL, PR, PT, PB = 640, 210, 40, 16, 14, 30
    pw, ph = W - PL - PR, H - PT - PB
    pts = []
    for r in sorted(cur.fetchall(), key=lambda x: as_date(x["d"])):
        if r["tot"]:
            d = as_date(r["d"])
            pct = round(100 * int(r["att"]) / int(r["tot"]))
            x = PL + pw * (d - start).days / 29
            y = PT + ph * (1 - pct / 100)
            pts.append({"x": round(x, 1), "y": round(y, 1), "pct": pct, "label": d.strftime("%d %b")})
    trend = {"w": W, "h": H, "pl": PL, "pr": W - PR, "pt": PT, "pb": H - PB,
             "target_y": round(PT + ph * (1 - TARGET / 100), 1),
             "dots": pts, "points": " ".join(f"{p['x']},{p['y']}" for p in pts),
             "area": (f"{pts[0]['x']},{H - PB} " + " ".join(f"{p['x']},{p['y']}" for p in pts)
                      + f" {pts[-1]['x']},{H - PB}") if len(pts) > 1 else "",
             "ticks": [{"y": round(PT + ph * (1 - v / 100), 1), "v": v} for v in (0, 50, 100)],
             "x0": (start).strftime("%d %b"), "x1": date.today().strftime("%d %b")}
    return {"class_bars": class_bars, "trend": trend}


# ---------------------------------------------------------------- calendar
STATUS_RANK = {"Absent": 4, "Late": 3, "Excused": 2, "Present": 1}


def month_calendar(cur, student_id, year, month):
    first = date(year, month, 1)
    last = date(year, month, calendar.monthrange(year, month)[1])
    cur.execute("""SELECT a.attendance_date AS d, a.status FROM attendance a
                   JOIN enrollments e ON a.enrollment_id=e.enrollment_id
                   WHERE e.student_id=%s AND a.attendance_date >= %s AND a.attendance_date <= %s""",
                (student_id, first, last))
    by_day = {}
    for r in cur.fetchall():
        d = as_date(r["d"])
        old = by_day.get(d)
        if old is None or STATUS_RANK[r["status"]] > STATUS_RANK[old]:
            by_day[d] = r["status"]
    cal = calendar.Calendar(firstweekday=0)
    weeks = []
    for week in cal.monthdatescalendar(year, month):
        weeks.append([{"day": d.day, "status": by_day.get(d), "today": d == date.today()}
                      if d.month == month else None for d in week])
    prev_m = (first - timedelta(days=1)).strftime("%Y-%m")
    next_m = (last + timedelta(days=1)).strftime("%Y-%m")
    counts = {s: sum(1 for v in by_day.values() if v == s) for s in STATUS_RANK}
    return {"title": first.strftime("%B %Y"), "weeks": weeks, "prev": prev_m, "next": next_m,
            "counts": counts}


def parse_month(text):
    try:
        y, m = (text or "").split("-")
        y, m = int(y), int(m)
        date(y, m, 1)
        return y, m
    except (ValueError, AttributeError):
        t = date.today()
        return t.year, t.month


# ---------------------------------------------------------------- email / WhatsApp
def smtp_configured():
    return all(os.getenv(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"))


def send_email(to, subject, body):
    """Send through SMTP, or print to the terminal when SMTP is not configured (demo mode)."""
    if not smtp_configured():
        print(f"\n--- [DEMO EMAIL: SMTP not configured] ---\nTo: {to}\nSubject: {subject}\n\n{body}\n---")
        return "demo"
    msg = EmailMessage()
    msg["From"] = os.getenv("SMTP_FROM") or os.getenv("SMTP_USER")
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP(os.getenv("SMTP_HOST"), int(os.getenv("SMTP_PORT", "587")), timeout=15) as s:
        s.starttls()
        s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD"))
        s.send_message(msg)
    return "email"


def alert_text(r, parent=False):
    who = f"Parent/Guardian of {r['full_name']}" if parent else r["full_name"]
    return (f"Dear {who},\n\nAttendance in {r['class_name']} is {r['percentage']}% ({r['label']}). "
            f"The required minimum is {TARGET}%.\n{r['advice']}\n\n"
            f"Please attend regularly or contact the teacher.\n\n- SmartAttend")


def whatsapp_link(phone, text):
    if not phone:
        return None
    raw = phone.strip()
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return None
    if raw.startswith("+"):
        pass
    elif digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = os.getenv("DEFAULT_COUNTRY_CODE", "92") + digits[1:]
    return f"https://wa.me/{digits}?text={quote(text)}"


# ---------------------------------------------------------------- early-warning projection
def project_rows(raw):
    """raw: list of dict rows ordered by enrollment, date. Returns one projection per enrollment."""
    groups = {}
    for r in raw:
        g = groups.setdefault(r["enrollment_id"], {"meta": r, "marks": []})
        g["marks"].append(1 if r["status"] in (("Present", "Late") if LATE_COUNTS_AS_PRESENT else ("Present",)) else 0)
    out = []
    for g in groups.values():
        marks, total = g["marks"], len(g["marks"])
        attended = sum(marks)
        overall = attended / total
        recent_marks = marks[-5:]
        recent = sum(recent_marks) / len(recent_marks)
        item = {"full_name": g["meta"]["full_name"], "registration_no": g["meta"]["registration_no"],
                "class_name": g["meta"]["class_name"], "total": total, "current": round(100 * overall, 1),
                "recent": round(100 * recent)}
        if total < 3:
            item.update(risk="nodata", risk_label="Needs more data", projected=None, trend="–", trend_val=0)
        else:
            expected = 0.6 * recent + 0.4 * overall
            projected = 100 * (attended + expected * PROJECTION_SESSIONS) / (total + PROJECTION_SESSIONS)
            delta = 100 * (recent - overall)
            risk = ("critical", "High risk") if projected < CRITICAL else \
                   (("warning", "At risk") if projected < TARGET else ("good", "Safe"))
            item.update(risk=risk[0], risk_label=risk[1], projected=round(projected, 1),
                        trend="▲" if delta > 5 else ("▼" if delta < -5 else "▬"), trend_val=round(delta))
        out.append(item)
    order = {"critical": 0, "warning": 1, "good": 2, "nodata": 3}
    return sorted(out, key=lambda x: (order[x["risk"]], x["projected"] if x["projected"] is not None else 101))


# ---------------------------------------------------------------- QR helpers
def qr_token(secret, qr_id, window):
    return hmac.new(secret.encode(), f"{qr_id}:{window}".encode(), hashlib.sha256).hexdigest()[:16]


def token_ok(secret, qr_id, token):
    w = int(time.time() // QR_WINDOW)
    return any(hmac.compare_digest(qr_token(secret, qr_id, x), token or "") for x in (w, w - 1))


def haversine_m(lat1, lng1, lat2, lng2):
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def qr_active(row):
    return bool(row) and int(row["is_active"]) == 1 and datetime.now() < as_dt(row["expires_at"])


# ================================================================ routes
def register(app, get_db):
    def conn():
        return Conn(get_db)

    app.jinja_env.filters["dt"] = lambda v: as_dt(v).strftime("%d %b %Y, %H:%M") if v else "—"
    app.jinja_env.filters["d"] = lambda v: as_date(v).strftime("%d %b %Y") if v else "—"

    # ------------------------------------------------ change password
    @app.route("/change-password", methods=["GET", "POST"])
    @login_required
    def change_password():
        if request.method == "POST":
            cur_pw = request.form.get("current_password", "")
            new_pw = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")
            with conn() as c:
                c.cur.execute("SELECT password_hash FROM users WHERE user_id=%s", (session["user_id"],))
                row = c.cur.fetchone()
                if not row or not check_password_hash(row["password_hash"], cur_pw):
                    flash("Current password is incorrect.", "danger")
                elif len(new_pw) < 8:
                    flash("New password must be at least 8 characters.", "warning")
                elif new_pw != confirm:
                    flash("New password and confirmation do not match.", "warning")
                elif new_pw == cur_pw:
                    flash("Choose a password different from the current one.", "warning")
                else:
                    c.cur.execute("UPDATE users SET password_hash=%s WHERE user_id=%s",
                                  (generate_password_hash(new_pw), session["user_id"]))
                    audit(c.cur, "PASSWORD_CHANGE", "User changed own password")
                    c.db.commit()
                    flash("Password changed successfully.", "success")
                    return redirect(url_for("change_password"))
        return render_template("change_password.html")

    # ------------------------------------------------ reports + export
    def report_filters():
        class_id = request.args.get("class_id", type=int)
        d_from = parse_date(request.args.get("from"))
        d_to = parse_date(request.args.get("to"))
        return class_id, d_from, d_to

    @app.route("/reports")
    @staff_required
    def reports():
        class_id, d_from, d_to = report_filters()
        with conn() as c:
            c.cur.execute("SELECT class_id, class_name, section FROM classes ORDER BY class_name")
            classes = c.cur.fetchall()
            rows = fetch_report_rows(c.cur, class_id=class_id, d_from=d_from, d_to=d_to)
        export_args = {k: v for k, v in (("class_id", class_id), ("from", d_from), ("to", d_to)) if v}
        return render_template("reports.html", reports=rows, summary=summarize(rows), classes=classes,
                               class_id=class_id, d_from=d_from or "", d_to=d_to or "",
                               export_args=export_args, target=TARGET, critical=CRITICAL)

    @app.route("/reports/export")
    @staff_required
    def export_reports():
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        class_id, d_from, d_to = report_filters()
        with conn() as c:
            rows = fetch_report_rows(c.cur, class_id=class_id, d_from=d_from, d_to=d_to)
            audit(c.cur, "EXPORT_EXCEL", f"{len(rows)} rows")
            c.db.commit()
        wb = Workbook()
        ws = wb.active
        ws.title = "Attendance report"
        ws.append(["Student", "Registration No.", "Class", "Sessions", "Present", "Late", "Absent",
                   "Excused", "Attendance %", "Status", "Advice"])
        for cell in ws[1]:
            cell.font = Font(bold=True, color="1B1704")
            cell.fill = PatternFill("solid", fgColor="F7C948")
            cell.alignment = Alignment(horizontal="center")
        fills = {"critical": "FDE2E2", "warning": "FEF3C7", "good": "DCFCE7"}
        for r in rows:
            ws.append([r["full_name"], r["registration_no"], r["class_name"], r["total"], r["present"],
                       r["late"], r["absent"], r["excused"], float(r["percentage"] or 0), r["label"], r["advice"]])
            if r["level"] in fills:
                ws.cell(row=ws.max_row, column=10).fill = PatternFill("solid", fgColor=fills[r["level"]])
        for col, w in zip("ABCDEFGHIJK", (24, 18, 22, 10, 10, 8, 8, 9, 14, 12, 52)):
            ws.column_dimensions[col].width = w
        ws.freeze_panes = "A2"
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(buf, as_attachment=True, download_name=f"attendance_report_{date.today()}.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @app.route("/reports/export.pdf")
    @staff_required
    def export_reports_pdf():
        try:
            from reportlab.lib import colors
            from reportlab.lib.pagesizes import A4, landscape
            from reportlab.lib.styles import getSampleStyleSheet
            from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
        except ImportError:
            flash("PDF export needs the reportlab library: run  pip install reportlab", "warning")
            return redirect(url_for("reports"))
        class_id, d_from, d_to = report_filters()
        with conn() as c:
            rows = fetch_report_rows(c.cur, class_id=class_id, d_from=d_from, d_to=d_to)
            audit(c.cur, "EXPORT_PDF", f"{len(rows)} rows")
            c.db.commit()
        buf = BytesIO()
        doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=28, rightMargin=28,
                                topMargin=28, bottomMargin=28)
        styles = getSampleStyleSheet()
        sub = f"Generated {date.today():%d %b %Y} | Target {TARGET}% | Critical below {CRITICAL}%"
        data = [["Student", "Reg. No.", "Class", "Sessions", "Present", "Late", "Absent", "Excused", "%", "Status"]]
        for r in rows:
            data.append([r["full_name"], r["registration_no"], r["class_name"], r["total"], r["present"],
                         r["late"], r["absent"], r["excused"], f"{r['percentage'] or 0}", r["label"]])
        t = Table(data, repeatRows=1)
        style = [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F7C948")),
                 ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#1B1704")),
                 ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 9),
                 ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD0D8")),
                 ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F6F7F9")]),
                 ("ALIGN", (3, 0), (-2, -1), "CENTER"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]
        tint = {"critical": "#FDE2E2", "warning": "#FEF3C7", "good": "#DCFCE7"}
        for i, r in enumerate(rows, start=1):
            if r["level"] in tint:
                style.append(("BACKGROUND", (9, i), (9, i), colors.HexColor(tint[r["level"]])))
        t.setStyle(TableStyle(style))
        doc.build([Paragraph("Attendance Report", styles["Title"]), Paragraph(sub, styles["Normal"]),
                   Spacer(1, 12), t])
        buf.seek(0)
        return send_file(buf, as_attachment=True, download_name=f"attendance_report_{date.today()}.pdf",
                         mimetype="application/pdf")

    # ------------------------------------------------ student portal + calendar
    def render_portal(student, is_self):
        y, m = parse_month(request.args.get("month"))
        with conn() as c:
            rows = fetch_report_rows(c.cur, student_id=student["student_id"])
            cal = month_calendar(c.cur, student["student_id"], y, m)
            c.cur.execute("""SELECT a.attendance_date AS d, cl.class_name FROM attendance a
                             JOIN enrollments e ON a.enrollment_id=e.enrollment_id
                             JOIN classes cl ON e.class_id=cl.class_id
                             WHERE e.student_id=%s AND a.status='Absent'
                             ORDER BY a.attendance_date DESC""", (student["student_id"],))
            absent_dates = c.cur.fetchall()[:30]
            c.cur.execute("""SELECT COUNT(*) AS n FROM leave_requests
                             WHERE student_id=%s AND status='Pending'""", (student["student_id"],))
            pending = c.cur.fetchone()["n"]
        return render_template("portal.html", student=student, rows=rows, cal=cal, absent_dates=absent_dates,
                               is_self=is_self, pending=pending, target=TARGET, critical=CRITICAL,
                               month=f"{y}-{m:02d}")

    @app.route("/my-attendance")
    @student_required
    def my_attendance():
        with conn() as c:
            c.cur.execute("SELECT * FROM students WHERE user_id=%s", (session["user_id"],))
            student = c.cur.fetchone()
        if not student:
            flash("Your login is not linked to a student record yet. Please ask the admin.", "warning")
            return render_template("portal.html", student=None, rows=[], cal=None, absent_dates=[],
                                   is_self=True, pending=0, target=TARGET, critical=CRITICAL, month="")
        return render_portal(student, True)

    @app.route("/calendar/<int:student_id>")
    @staff_required
    def student_calendar(student_id):
        with conn() as c:
            c.cur.execute("SELECT * FROM students WHERE student_id=%s", (student_id,))
            student = c.cur.fetchone()
        if not student:
            flash("Student not found.", "warning")
            return redirect(url_for("reports"))
        return render_portal(student, False)

    # ------------------------------------------------ leave requests
    def own_student(cur):
        cur.execute("SELECT * FROM students WHERE user_id=%s", (session["user_id"],))
        return cur.fetchone()

    @app.route("/my-leaves", methods=["GET", "POST"])
    @student_required
    def my_leaves():
        with conn() as c:
            student = own_student(c.cur)
            if request.method == "POST" and student:
                f, t = parse_date(request.form.get("from_date")), parse_date(request.form.get("to_date"))
                reason = request.form.get("reason", "").strip()
                if not f or not t or not reason:
                    flash("Please fill in both dates and a reason.", "warning")
                elif t < f:
                    flash("The end date cannot be before the start date.", "warning")
                elif (t - f).days > 30:
                    flash("A single leave request can cover at most 31 days.", "warning")
                else:
                    c.cur.execute("""INSERT INTO leave_requests (student_id, from_date, to_date, reason)
                                     VALUES (%s,%s,%s,%s)""", (student["student_id"], f, t, reason[:255]))
                    audit(c.cur, "LEAVE_REQUEST", f"{student['full_name']} {f} to {t}")
                    c.db.commit()
                    flash("Leave request sent. Your teacher will review it.", "success")
                    return redirect(url_for("my_leaves"))
            leaves = []
            if student:
                c.cur.execute("""SELECT lr.*, u.full_name AS reviewer FROM leave_requests lr
                                 LEFT JOIN users u ON lr.reviewed_by=u.user_id
                                 WHERE lr.student_id=%s ORDER BY lr.leave_id DESC""", (student["student_id"],))
                leaves = c.cur.fetchall()
        return render_template("leaves_student.html", leaves=leaves, student=student, today=str(date.today()))

    def teacher_scope(cur):
        """None = no restriction (admin). Otherwise a SQL fragment + params limiting students to this teacher."""
        if session.get("role") == "admin":
            return None
        cur.execute("SELECT teacher_id FROM teachers WHERE user_id=%s", (session["user_id"],))
        t = cur.fetchone()
        return ("lr.student_id IN (SELECT e.student_id FROM enrollments e JOIN classes c ON e.class_id=c.class_id "
                "WHERE c.teacher_id=%s)", (t["teacher_id"] if t else -1,))

    @app.route("/leaves")
    @staff_required
    def leaves():
        with conn() as c:
            scope = teacher_scope(c.cur)
            where, params = (f"WHERE {scope[0]}", scope[1]) if scope else ("", ())
            c.cur.execute(f"""SELECT lr.leave_id, lr.from_date, lr.to_date, lr.reason, lr.status,
                    lr.created_at, lr.reviewed_at, s.full_name, s.registration_no, rv.full_name AS reviewer
                    FROM leave_requests lr JOIN students s ON lr.student_id=s.student_id
                    LEFT JOIN users rv ON lr.reviewed_by=rv.user_id {where}
                    ORDER BY CASE WHEN lr.status='Pending' THEN 0 ELSE 1 END, lr.leave_id DESC
                    LIMIT 200""", params)
            items = c.cur.fetchall()
        return render_template("leaves_staff.html", items=items,
                               pending=sum(1 for i in items if i["status"] == "Pending"))

    @app.route("/leaves/<int:leave_id>/decide", methods=["POST"])
    @staff_required
    def leave_decide(leave_id):
        action = request.form.get("action")
        if action not in ("approve", "reject"):
            return redirect(url_for("leaves"))
        with conn() as c:
            scope = teacher_scope(c.cur)
            extra, params = (f" AND {scope[0]}", scope[1]) if scope else ("", ())
            c.cur.execute(f"""SELECT lr.* FROM leave_requests lr
                              WHERE lr.leave_id=%s AND lr.status='Pending'{extra}""", (leave_id,) + tuple(params))
            lr = c.cur.fetchone()
            if not lr:
                flash("Request not found, already decided, or not in your classes.", "warning")
                return redirect(url_for("leaves"))
            status = "Approved" if action == "approve" else "Rejected"
            c.cur.execute("""UPDATE leave_requests SET status=%s, reviewed_by=%s, reviewed_at=%s
                             WHERE leave_id=%s""", (status, session["user_id"], datetime.now(), leave_id))
            converted = 0
            if status == "Approved":
                # Absences already recorded inside the leave period become Excused.
                c.cur.execute("""UPDATE attendance SET status='Excused'
                                 WHERE status='Absent' AND attendance_date >= %s AND attendance_date <= %s
                                 AND enrollment_id IN (SELECT enrollment_id FROM enrollments WHERE student_id=%s)""",
                              (lr["from_date"], lr["to_date"], lr["student_id"]))
                converted = c.cur.rowcount
            audit(c.cur, f"LEAVE_{status.upper()}",
                  f"leave #{leave_id} student #{lr['student_id']} {lr['from_date']}..{lr['to_date']}; "
                  f"{converted} absence(s) excused")
            c.db.commit()
        flash(f"Leave {status.lower()}." + (f" {converted} past absence(s) marked Excused." if converted else ""),
              "success")
        return redirect(url_for("leaves"))

    # ------------------------------------------------ alerts (email + WhatsApp)
    @app.route("/alerts")
    @staff_required
    def alerts():
        with conn() as c:
            rows = [r for r in fetch_report_rows(c.cur) if r["level"] in ("warning", "critical")]
        rows.sort(key=lambda r: (r["level"] != "critical", r["percentage"] or 0))
        for r in rows:
            r["wa_student"] = None
            r["wa_parent"] = whatsapp_link(r["parent_phone"], alert_text(r, parent=True))
            r["can_email"] = bool(r["email"] or r["parent_email"])
        return render_template("alerts.html", rows=rows, smtp=smtp_configured(), cooldown=ALERT_COOLDOWN_DAYS)

    @app.route("/alerts/send", methods=["POST"])
    @staff_required
    def alerts_send():
        only_sid = request.form.get("student_id", type=int)
        only_cid = request.form.get("class_id", type=int)
        force = request.form.get("force") == "1"
        sent = recent = no_contact = failed = 0
        mode = None
        since = datetime.now() - timedelta(days=ALERT_COOLDOWN_DAYS)
        with conn() as c:
            rows = [r for r in fetch_report_rows(c.cur) if r["level"] in ("warning", "critical")]
            if only_sid:
                rows = [r for r in rows if r["student_id"] == only_sid and r["class_id"] == only_cid]
            for r in rows:
                targets = [(a, alert_text(r, parent=p)) for a, p in ((r["email"], False), (r["parent_email"], True)) if a]
                if not targets:
                    no_contact += 1
                    continue
                if not force:
                    c.cur.execute("""SELECT COUNT(*) AS n FROM alert_log WHERE student_id=%s AND class_id=%s
                                     AND level=%s AND sent_at >= %s""",
                                  (r["student_id"], r["class_id"], r["level"], since))
                    if c.cur.fetchone()["n"]:
                        recent += 1
                        continue
                for addr, body in targets:
                    try:
                        mode = send_email(addr, f"Attendance alert: {r['full_name']} ({r['label']})", body)
                        c.cur.execute("""INSERT INTO alert_log (student_id, class_id, level, recipient)
                                         VALUES (%s,%s,%s,%s)""", (r["student_id"], r["class_id"], r["level"], addr))
                        sent += 1
                    except Exception as exc:  # network / auth problems must not crash the page
                        failed += 1
                        print("Email failed:", exc)
            audit(c.cur, "ALERTS_SENT", f"sent={sent} skipped_recent={recent} no_contact={no_contact} failed={failed}")
            c.db.commit()
        parts = [f"{sent} message(s) {'printed in the terminal (demo mode, SMTP not set)' if mode == 'demo' else 'sent'}"]
        if recent:
            parts.append(f"{recent} skipped (already alerted in the last {ALERT_COOLDOWN_DAYS} days)")
        if no_contact:
            parts.append(f"{no_contact} have no email on file")
        if failed:
            parts.append(f"{failed} failed")
        flash("; ".join(parts) + ".", "danger" if failed and not sent else "success")
        return redirect(url_for("alerts"))

    # ------------------------------------------------ early-warning projection
    @app.route("/insights")
    @staff_required
    def insights():
        with conn() as c:
            c.cur.execute("""SELECT e.enrollment_id, s.full_name, s.registration_no, cl.class_name,
                             a.attendance_date, a.status
                             FROM enrollments e JOIN students s ON e.student_id=s.student_id
                             JOIN classes cl ON e.class_id=cl.class_id
                             JOIN attendance a ON a.enrollment_id=e.enrollment_id
                             WHERE a.status <> 'Excused'
                             ORDER BY e.enrollment_id, a.attendance_date""")
            raw = c.cur.fetchall()
        items = project_rows(raw)
        return render_template("insights.html", items=items, n=PROJECTION_SESSIONS, target=TARGET,
                               at_risk=sum(1 for i in items if i["risk"] in ("warning", "critical")))

    # ------------------------------------------------ QR attendance
    @app.route("/qr/start", methods=["POST"])
    @staff_required
    def qr_start():
        class_id = request.form.get("class_id", type=int)
        minutes = min(max(request.form.get("duration", 15, type=int) or 15, 1), 180)
        late_after = min(max(request.form.get("late_after", 10, type=int) or 0, 0), 120)
        lat = request.form.get("lat", type=float)
        lng = request.form.get("lng", type=float)
        radius = request.form.get("radius", 100, type=int) or 100
        use_geo = request.form.get("use_geo") == "1" and lat is not None and lng is not None
        if not class_id:
            flash("Choose a class first.", "warning")
            return redirect(url_for("attendance"))
        if request.form.get("use_geo") == "1" and not use_geo:
            flash("Location was requested but could not be read. Allow location access, or untick the option.", "warning")
            return redirect(url_for("attendance", class_id=class_id))
        now = datetime.now()
        with conn() as c:
            c.cur.execute("SELECT class_name FROM classes WHERE class_id=%s", (class_id,))
            cl = c.cur.fetchone()
            if not cl:
                flash("Class not found.", "warning")
                return redirect(url_for("attendance"))
            c.cur.execute("""INSERT INTO qr_sessions (class_id, secret, session_date, started_at, expires_at,
                             late_after_min, lat, lng, radius_m, created_by)
                             VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                          (class_id, secrets.token_hex(16), date.today(), now, now + timedelta(minutes=minutes),
                           late_after, lat if use_geo else None, lng if use_geo else None,
                           radius if use_geo else None, session["user_id"]))
            qr_id = c.cur.lastrowid
            audit(c.cur, "QR_START", f"class '{cl['class_name']}' session #{qr_id}, {minutes} min, "
                                     f"geofence={'%sm' % radius if use_geo else 'off'}")
            c.db.commit()
        return redirect(url_for("qr_page", qr_id=qr_id))

    def get_qr(cur, qr_id):
        cur.execute("""SELECT q.*, cl.class_name, cl.section FROM qr_sessions q
                       JOIN classes cl ON q.class_id=cl.class_id WHERE q.qr_id=%s""", (qr_id,))
        return cur.fetchone()

    @app.route("/qr/<int:qr_id>")
    @staff_required
    def qr_page(qr_id):
        with conn() as c:
            q = get_qr(c.cur, qr_id)
        if not q:
            flash("QR session not found.", "warning")
            return redirect(url_for("attendance"))
        port = request.environ.get("SERVER_PORT", "5000")
        base = os.getenv("PUBLIC_BASE_URL") or f"http://{lan_ip()}:{port}"
        return render_template("qr.html", q=q, active=qr_active(q), base_url=base.rstrip("/"), window=QR_WINDOW)

    @app.route("/qr/<int:qr_id>/token")
    @staff_required
    def qr_token_json(qr_id):
        with conn() as c:
            q = get_qr(c.cur, qr_id)
        if not q:
            return jsonify({"active": False}), 404
        if not qr_active(q):
            return jsonify({"active": False})
        w = int(time.time() // QR_WINDOW)
        return jsonify({"active": True, "path": url_for("scan", qr_id=qr_id, token=qr_token(q["secret"], qr_id, w)),
                        "seconds_left": QR_WINDOW - int(time.time() % QR_WINDOW),
                        "expires_at": as_dt(q["expires_at"]).strftime("%H:%M")})

    @app.route("/qr/<int:qr_id>/status")
    @staff_required
    def qr_status(qr_id):
        with conn() as c:
            q = get_qr(c.cur, qr_id)
            if not q:
                return jsonify({"error": "not found"}), 404
            c.cur.execute("""SELECT sc.*, s.full_name, s.registration_no FROM qr_scans sc
                             JOIN students s ON sc.student_id=s.student_id
                             WHERE sc.qr_id=%s ORDER BY sc.scan_id DESC""", (qr_id,))
            scans = c.cur.fetchall()
            c.cur.execute("SELECT COUNT(*) AS n FROM enrollments WHERE class_id=%s", (q["class_id"],))
            enrolled = c.cur.fetchone()["n"]
        by_device = {}
        for s in scans:
            if s["device_id"]:
                by_device.setdefault(s["device_id"], set()).add(s["student_id"])
        out = []
        for s in scans:
            others = len(by_device.get(s["device_id"], ())) - 1 if s["device_id"] else 0
            out.append({"name": s["full_name"], "reg": s["registration_no"], "status": s["status"],
                        "time": as_dt(s["created_at"]).strftime("%H:%M:%S"),
                        "distance": s["distance_m"],
                        "flag": f"Same phone used for {others + 1} students" if others > 0 else ""})
        return jsonify({"active": qr_active(q), "scanned": len(out), "enrolled": enrolled,
                        "flagged": sum(1 for o in out if o["flag"]), "scans": out})

    @app.route("/qr/<int:qr_id>/end", methods=["POST"])
    @staff_required
    def qr_end(qr_id):
        with conn() as c:
            c.cur.execute("UPDATE qr_sessions SET is_active=0 WHERE qr_id=%s", (qr_id,))
            audit(c.cur, "QR_END", f"session #{qr_id}")
            c.db.commit()
        flash("QR session ended.", "success")
        return redirect(url_for("attendance"))

    def scan_error(msg, code=400):
        if request.method == "POST":
            return jsonify({"ok": False, "message": msg}), code
        return render_template("scan.html", ok=False, message=msg, q=None, qr_id=None, token=None, bare=True)

    @app.route("/scan/<int:qr_id>/<token>", methods=["GET", "POST"])
    def scan(qr_id, token):
        if "user_id" not in session:
            session["next_url"] = request.path
            flash("Please sign in with your student account, then scan the QR again.", "warning")
            return redirect(url_for("login"))
        if session.get("role") != "student":
            return scan_error("Only student accounts can mark attendance by QR.", 403)
        with conn() as c:
            q = get_qr(c.cur, qr_id)
            if not q or not token_ok(q["secret"], qr_id, token):
                return scan_error("This QR code has expired. Scan the current code on the screen again.")
            if not qr_active(q):
                return scan_error("This attendance session has ended.")
            student = own_student(c.cur)
            if not student:
                return scan_error("Your login is not linked to a student record. Please contact the admin.")
            c.cur.execute("SELECT enrollment_id FROM enrollments WHERE student_id=%s AND class_id=%s",
                          (student["student_id"], q["class_id"]))
            enr = c.cur.fetchone()
            if not enr:
                return scan_error("You are not enrolled in this class.", 403)
            c.cur.execute("SELECT status FROM qr_scans WHERE qr_id=%s AND student_id=%s", (qr_id, student["student_id"]))
            already = c.cur.fetchone()
            if request.method == "GET":
                return render_template("scan.html", ok=True, message="", q=q, qr_id=qr_id, token=token, bare=True,
                                       already=already["status"] if already else None, student=student)
            if already:
                return jsonify({"ok": True, "message": f"Already marked {already['status']}."})
            data = request.get_json(silent=True) or {}
            lat, lng, acc = data.get("lat"), data.get("lng"), data.get("accuracy") or 0
            distance = None
            if q["radius_m"]:
                try:
                    lat, lng, acc = float(lat), float(lng), float(acc)
                except (TypeError, ValueError):
                    return jsonify({"ok": False, "message": "Location is required for this class. "
                                                            "Allow location access and try again."}), 400
                distance = haversine_m(float(q["lat"]), float(q["lng"]), lat, lng)
                if distance - min(acc, 50) > int(q["radius_m"]):
                    audit(c.cur, "QR_REJECTED_LOCATION", f"{student['full_name']} {int(distance)}m away, session #{qr_id}")
                    c.db.commit()
                    return jsonify({"ok": False, "message": f"You appear to be {int(distance)} m from the class "
                                                            f"(limit {q['radius_m']} m)."}), 403
            late = (datetime.now() - as_dt(q["started_at"])).total_seconds() > int(q["late_after_min"]) * 60
            status = "Late" if late else "Present"
            c.cur.execute("""INSERT INTO attendance (enrollment_id, attendance_date, status, marked_by)
                             VALUES (%s,%s,%s,%s)
                             ON DUPLICATE KEY UPDATE status=VALUES(status), marked_by=VALUES(marked_by)""",
                          (enr["enrollment_id"], q["session_date"], status, q["created_by"]))
            c.cur.execute("""INSERT INTO qr_scans (qr_id, student_id, device_id, ip, user_agent, lat, lng,
                             distance_m, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                          (qr_id, student["student_id"], str(data.get("device_id") or "")[:64],
                           (request.remote_addr or "")[:45], (request.headers.get("User-Agent") or "")[:255],
                           lat if q["radius_m"] else None, lng if q["radius_m"] else None,
                           int(distance) if distance is not None else None, status))
            audit(c.cur, "QR_SCAN", f"{student['full_name']} marked {status} via QR session #{qr_id}")
            c.db.commit()
        return jsonify({"ok": True, "message": f"Attendance marked: {status}."})

    # ------------------------------------------------ audit log
    @app.route("/audit")
    @admin_required
    def audit_log():
        action = request.args.get("action", "").strip()
        with conn() as c:
            c.cur.execute("SELECT DISTINCT action FROM audit_log ORDER BY action")
            actions = [r["action"] for r in c.cur.fetchall()]
            if action:
                c.cur.execute("SELECT * FROM audit_log WHERE action=%s ORDER BY log_id DESC LIMIT 300", (action,))
            else:
                c.cur.execute("SELECT * FROM audit_log ORDER BY log_id DESC LIMIT 300")
            logs = c.cur.fetchall()
        return render_template("audit.html", logs=logs, actions=actions, action=action)

    # ------------------------------------------------ accounts + parent contacts (admin)
    @app.route("/accounts/create", methods=["POST"])
    @admin_required
    def create_account():
        kind = request.form.get("kind")
        rid = request.form.get("record_id", type=int)
        password = request.form.get("password", "")
        back = "students" if kind == "student" else "teachers"
        if kind not in ("student", "teacher") or not rid:
            return redirect(url_for("dashboard"))
        if len(password) < 8:
            flash("Login password must be at least 8 characters.", "warning")
            return redirect(url_for(back))
        table, pk = ("students", "student_id") if kind == "student" else ("teachers", "teacher_id")
        with conn() as c:
            c.cur.execute(f"SELECT * FROM {table} WHERE {pk}=%s", (rid,))
            rec = c.cur.fetchone()
            if not rec or rec.get("user_id"):
                flash("Record not found or it already has a login.", "warning")
                return redirect(url_for(back))
            email = (rec.get("email") or "").strip().lower()
            if not email:
                flash("Add an email address to this record first. It becomes the login email.", "warning")
                return redirect(url_for(back))
            c.cur.execute("SELECT user_id FROM users WHERE email=%s", (email,))
            if c.cur.fetchone():
                flash("That email already belongs to another login.", "danger")
                return redirect(url_for(back))
            c.cur.execute("INSERT INTO users (full_name, email, password_hash, role) VALUES (%s,%s,%s,%s)",
                          (rec["full_name"], email, generate_password_hash(password), kind))
            uid = c.cur.lastrowid
            c.cur.execute(f"UPDATE {table} SET user_id=%s WHERE {pk}=%s", (uid, rid))
            audit(c.cur, "ACCOUNT_CREATED", f"{kind} login for {rec['full_name']} ({email})")
            c.db.commit()
        flash(f"Login created. {rec['full_name']} can sign in with {email}.", "success")
        return redirect(url_for(back))

    @app.route("/students/<int:student_id>/parent", methods=["POST"])
    @admin_required
    def update_parent(student_id):
        with conn() as c:
            c.cur.execute("""UPDATE students SET parent_name=%s, parent_phone=%s, parent_email=%s
                             WHERE student_id=%s""",
                          (request.form.get("parent_name", "").strip() or None,
                           request.form.get("parent_phone", "").strip() or None,
                           request.form.get("parent_email", "").strip().lower() or None, student_id))
            audit(c.cur, "PARENT_CONTACT_UPDATED", f"student #{student_id}")
            c.db.commit()
        flash("Parent contact saved.", "success")
        return redirect(url_for("students"))
