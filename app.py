import os
import sys
from functools import wraps
from datetime import date, timedelta
import mysql.connector
from mysql.connector import Error
from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
import features
from features import staff_required, fetch_report_rows, dashboard_extras, audit

load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "change-this-development-secret")

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "user": os.getenv("DB_USER", "root"),
    "password": os.getenv("DB_PASSWORD", ""),
    "database": os.getenv("DB_NAME", "smart_attendance"),
    "port": int(os.getenv("DB_PORT", "3306"))
}

def get_db():
    return mysql.connector.connect(**DB_CONFIG)

def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped

def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        if session.get("role") != "admin":
            flash("You do not have permission to access that page.", "warning")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped

@app.route("/")
def home():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        try:
            db = get_db()
            cur = db.cursor(dictionary=True)
            cur.execute("SELECT user_id, full_name, email, password_hash, role FROM users WHERE email=%s", (email,))
            user = cur.fetchone()
            cur.close()
            db.close()
            if user and check_password_hash(user["password_hash"], password):
                session["user_id"] = user["user_id"]
                session["name"] = user["full_name"]
                session["role"] = user["role"]
                session["email"] = user["email"]
                nxt = session.pop("next_url", None)
                if nxt and nxt.startswith("/") and not nxt.startswith("//"):
                    return redirect(nxt)
                return redirect(url_for("dashboard"))
            flash("Email or password is incorrect.", "danger")
        except Error as e:
            flash(f"Database connection failed: {e}", "danger")
    return render_template("login.html")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/dashboard")
@login_required
def dashboard():
    if session.get("role") == "student":
        return redirect(url_for("my_attendance"))
    extras = {"class_bars": [], "trend": None}
    stats = {"students": 0, "teachers": 0, "present": 0, "absent": 0}
    recent = []
    week = []
    totals = {"Present": 0, "Absent": 0, "Late": 0}
    try:
        db = get_db()
        cur = db.cursor(dictionary=True)
        cur.execute("SELECT COUNT(*) AS total FROM students")
        stats["students"] = cur.fetchone()["total"]
        cur.execute("SELECT COUNT(*) AS total FROM teachers")
        stats["teachers"] = cur.fetchone()["total"]
        cur.execute("SELECT COUNT(*) AS total FROM attendance WHERE attendance_date=%s AND status='Present'", (date.today(),))
        stats["present"] = cur.fetchone()["total"]
        cur.execute("SELECT COUNT(*) AS total FROM attendance WHERE attendance_date=%s AND status='Absent'", (date.today(),))
        stats["absent"] = cur.fetchone()["total"]
        cur.execute("""SELECT s.full_name, s.registration_no, a.status, a.attendance_date
                       FROM attendance a JOIN enrollments e ON a.enrollment_id=e.enrollment_id
                       JOIN students s ON e.student_id=s.student_id
                       ORDER BY a.created_at DESC LIMIT 8""")
        recent = cur.fetchall()
        start = date.today() - timedelta(days=6)
        cur.execute("""SELECT attendance_date AS d, status, COUNT(*) AS c FROM attendance
                       WHERE attendance_date >= %s GROUP BY attendance_date, status""", (start,))
        by_day = {}
        for r in cur.fetchall():
            by_day.setdefault(r["d"], {})[r["status"]] = r["c"]
            if r["status"] in totals:
                totals[r["status"]] += r["c"]
        for i in range(7):
            d = start + timedelta(days=i)
            counts = by_day.get(d, {})
            week.append({"label": d.strftime("%a"), "present": counts.get("Present", 0),
                         "absent": counts.get("Absent", 0), "late": counts.get("Late", 0)})
        extras = dashboard_extras(cur)
        cur.close()
        db.close()
    except Error as e:
        flash(f"Could not load dashboard data: {e}", "danger")
    peak = max([w["present"] + w["absent"] + w["late"] for w in week] + [1])
    for w in week:
        w["pct"] = round(100 * (w["present"] + w["absent"] + w["late"]) / peak)
        n = (w["present"] + w["absent"] + w["late"]) or 1
        w["p_pct"], w["l_pct"], w["a_pct"] = (round(100 * w[k] / n) for k in ("present", "late", "absent"))
    grand = sum(totals.values())
    donut = {"total": grand}
    if grand:
        p = round(100 * totals["Present"] / grand)
        l = round(100 * totals["Late"] / grand)
        attended_total = totals["Present"] + (totals["Late"] if features.LATE_COUNTS_AS_PRESENT else 0)
        rate = round(100 * attended_total / grand)
        donut.update(present=p, late=l, absent=max(0, 100 - p - l), rate=rate,
                     label="attended" if features.LATE_COUNTS_AS_PRESENT else "present")
    return render_template("dashboard.html", stats=stats, recent=recent, week=week, totals=totals,
                           donut=donut, class_bars=extras["class_bars"], trend=extras["trend"],
                           today=date.today().strftime("%a, %d %b %Y"))

@app.route("/students", methods=["GET", "POST"])
@admin_required
def students():
    if request.method == "POST":
        reg = request.form.get("registration_no", "").strip()
        name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip() or None
        department = request.form.get("department", "").strip() or None
        semester = request.form.get("semester", type=int)
        p_name = request.form.get("parent_name", "").strip() or None
        p_phone = request.form.get("parent_phone", "").strip() or None
        p_email = request.form.get("parent_email", "").strip().lower() or None
        if not reg or not name:
            flash("Registration number and student name are required.", "warning")
        elif semester is not None and not (1 <= semester <= 12):
            flash("Semester must be between 1 and 12.", "warning")
        else:
            db = cur = None
            try:
                db = get_db()
                cur = db.cursor()
                cur.execute("""INSERT INTO students
                    (registration_no, full_name, email, department, semester,
                     parent_name, parent_phone, parent_email)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (reg, name, email, department, semester, p_name, p_phone, p_email))
                audit(cur, "STUDENT_ADDED", f"{reg} - {name}")
                db.commit()
                flash("Student added successfully.", "success")
                return redirect(url_for("students"))
            except Error as e:
                if db:
                    db.rollback()
                flash(f"Could not add student: {e}", "danger")
            finally:
                if cur:
                    cur.close()
                if db:
                    db.close()
    db = get_db()
    cur = db.cursor(dictionary=True)
    cur.execute("SELECT * FROM students ORDER BY student_id DESC")
    rows = cur.fetchall()
    cur.close()
    db.close()
    return render_template("students.html", students=rows)

@app.route("/students/delete/<int:student_id>", methods=["POST"])
@admin_required
def delete_student(student_id):
    db = get_db()
    cur = db.cursor()

    try:
        cur.execute(
            "SELECT user_id FROM students WHERE student_id=%s",
            (student_id,)
        )
        student = cur.fetchone()

        if not student:
            flash("Student not found.", "warning")

        elif student[0] is not None:
            flash("Cannot delete this student because a login account is linked.", "danger")

        else:
            cur.execute(
                "SELECT COUNT(*) FROM enrollments WHERE student_id=%s",
                (student_id,)
            )
            enrollments = cur.fetchone()[0]

            cur.execute(
                "SELECT COUNT(*) FROM leave_requests WHERE student_id=%s",
                (student_id,)
            )
            leaves = cur.fetchone()[0]

            if enrollments > 0 or leaves > 0:
                flash(
                    "Cannot delete this student because enrollment or leave records exist.",
                    "danger"
                )
            else:
                cur.execute(
                    "DELETE FROM students WHERE student_id=%s",
                    (student_id,)
                )
                audit(cur, "STUDENT_DELETED", f"student #{student_id}")
                db.commit()
                flash("Student deleted successfully.", "success")

    except Error as e:
        db.rollback()
        flash(f"Could not delete student: {e}", "danger")

    finally:
        cur.close()
        db.close()

    return redirect(url_for("students"))

@app.route("/teachers", methods=["GET", "POST"])
@admin_required
def teachers():
    if request.method == "POST":
        emp = request.form.get("employee_no", "").strip()
        name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip() or None
        dept = request.form.get("department", "").strip() or None
        if not emp or not name:
            flash("Employee number and teacher name are required.", "warning")
        else:
            db = cur = None
            try:
                db = get_db()
                cur = db.cursor()
                cur.execute("INSERT INTO teachers (employee_no, full_name, email, department) VALUES (%s,%s,%s,%s)",
                            (emp, name, email, dept))
                audit(cur, "TEACHER_ADDED", f"{emp} - {name}")
                db.commit()
                flash("Teacher added successfully.", "success")
                return redirect(url_for("teachers"))
            except Error as e:
                if db:
                    db.rollback()
                flash(f"Could not add teacher: {e}", "danger")
            finally:
                if cur:
                    cur.close()
                if db:
                    db.close()
    db = get_db()
    cur = db.cursor(dictionary=True)
    cur.execute("SELECT * FROM teachers ORDER BY teacher_id DESC")
    rows = cur.fetchall()
    cur.close()
    db.close()
    return render_template("teachers.html", teachers=rows)

@app.route("/courses", methods=["GET", "POST"])
@admin_required
def courses():
    if request.method == "POST":
        code = request.form.get("course_code", "").strip()
        name = request.form.get("course_name", "").strip()
        hours = request.form.get("credit_hours", 3, type=int)
        if not code or not name:
            flash("Course code and course name are required.", "warning")
        elif hours is None or not (1 <= hours <= 6):
            flash("Credit hours must be between 1 and 6.", "warning")
        else:
            db = cur = None
            try:
                db = get_db()
                cur = db.cursor()
                cur.execute("INSERT INTO courses (course_code, course_name, credit_hours) VALUES (%s,%s,%s)",
                            (code, name, hours))
                audit(cur, "COURSE_ADDED", f"{code} - {name}")
                db.commit()
                flash("Course added successfully.", "success")
                return redirect(url_for("courses"))
            except Error as e:
                if db:
                    db.rollback()
                flash(f"Could not add course: {e}", "danger")
            finally:
                if cur:
                    cur.close()
                if db:
                    db.close()
    db = get_db()
    cur = db.cursor(dictionary=True)
    cur.execute("SELECT * FROM courses ORDER BY course_id DESC")
    rows = cur.fetchall()
    cur.close()
    db.close()
    return render_template("courses.html", courses=rows)

@app.route("/courses/delete/<int:course_id>", methods=["POST"])
@admin_required
def delete_course(course_id):
    db = get_db()
    cur = db.cursor()

    try:
        # Check whether this course is already assigned to a class
        cur.execute(
            "SELECT COUNT(*) FROM classes WHERE course_id=%s",
            (course_id,)
        )
        linked = cur.fetchone()[0]

        if linked > 0:
            flash("Cannot delete this course because it is assigned to a class.", "danger")
        else:
            cur.execute(
                "DELETE FROM courses WHERE course_id=%s",
                (course_id,)
            )
            audit(cur, "COURSE_DELETED", f"course #{course_id}")
            db.commit()
            flash("Course deleted successfully.", "success")

    except Error as e:
        db.rollback()
        flash(f"Could not delete course: {e}", "danger")

    finally:
        cur.close()
        db.close()

    return redirect(url_for("courses"))


@app.route("/classes", methods=["GET", "POST"])
@admin_required
def classes():
    if request.method == "POST":
        class_name = request.form.get("class_name", "").strip()
        section = request.form.get("section", "").strip() or None
        academic_year = request.form.get("academic_year", "").strip() or None
        course_id = request.form.get("course_id", type=int)
        teacher_id = request.form.get("teacher_id", type=int)
        if not class_name or not course_id or not teacher_id:
            flash("Class name, course, and teacher are required.", "warning")
        else:
            db = cur = None
            try:
                db = get_db()
                cur = db.cursor()
                cur.execute("""INSERT INTO classes (class_name, section, academic_year, course_id, teacher_id)
                               VALUES (%s,%s,%s,%s,%s)""",
                            (class_name, section, academic_year, course_id, teacher_id))
                audit(cur, "CLASS_CREATED", f"{class_name} {section or ''}".strip())
                db.commit()
                flash("Class created successfully.", "success")
                return redirect(url_for("classes"))
            except Error as e:
                if db:
                    db.rollback()
                flash(f"Could not create class: {e}", "danger")
            finally:
                if cur:
                    cur.close()
                if db:
                    db.close()
    db = get_db()
    cur = db.cursor(dictionary=True)
    cur.execute("""SELECT cl.*, c.course_name, t.full_name AS teacher_name
                   FROM classes cl JOIN courses c ON cl.course_id=c.course_id
                   JOIN teachers t ON cl.teacher_id=t.teacher_id ORDER BY cl.class_id DESC""")
    rows = cur.fetchall()
    cur.execute("SELECT course_id, course_code, course_name FROM courses ORDER BY course_name")
    courses_list = cur.fetchall()
    cur.execute("SELECT teacher_id, full_name FROM teachers ORDER BY full_name")
    teachers_list = cur.fetchall()
    cur.close()
    db.close()
    return render_template("classes.html", classes=rows, courses=courses_list, teachers=teachers_list)

@app.route("/classes/edit/<int:class_id>", methods=["POST"])
@admin_required
def edit_class(class_id):
    new_section = request.form.get("section", "").strip()

    db = get_db()
    cur = db.cursor()

    try:
        cur.execute(
            "UPDATE classes SET section=%s WHERE class_id=%s",
            (new_section, class_id)
        )
        audit(cur, "CLASS_UPDATED", f"class #{class_id} section -> '{new_section}'")
        db.commit()
        flash("Class section updated successfully.", "success")

    except Error as e:
        db.rollback()
        flash(f"Could not update class: {e}", "danger")

    finally:
        cur.close()
        db.close()

    return redirect(url_for("classes"))


@app.route("/enrollments", methods=["GET", "POST"])
@admin_required
def enrollments():
    if request.method == "POST":
        student_id = request.form.get("student_id", type=int)
        class_id = request.form.get("class_id", type=int)
        if not student_id or not class_id:
            flash("Please select both a student and a class.", "warning")
        else:
            db = cur = None
            try:
                db = get_db()
                cur = db.cursor()
                cur.execute("INSERT INTO enrollments (student_id, class_id, enrollment_date) VALUES (%s,%s,%s)",
                            (student_id, class_id, date.today()))
                audit(cur, "STUDENT_ENROLLED", f"student #{student_id} -> class #{class_id}")
                db.commit()
                flash("Student enrolled successfully.", "success")
                return redirect(url_for("enrollments"))
            except Error as e:
                if db:
                    db.rollback()
                flash(f"Could not enroll student: {e}", "danger")
            finally:
                if cur:
                    cur.close()
                if db:
                    db.close()
    db = get_db()
    cur = db.cursor(dictionary=True)
    cur.execute("""SELECT e.enrollment_id, s.full_name AS student_name, s.registration_no,
                   cl.class_name, cl.section FROM enrollments e
                   JOIN students s ON e.student_id=s.student_id
                   JOIN classes cl ON e.class_id=cl.class_id ORDER BY e.enrollment_id DESC""")
    rows = cur.fetchall()
    cur.execute("SELECT student_id, full_name, registration_no FROM students ORDER BY full_name")
    students_list = cur.fetchall()
    cur.execute("SELECT class_id, class_name, section FROM classes ORDER BY class_name")
    classes_list = cur.fetchall()
    cur.close()
    db.close()
    return render_template("enrollments.html", enrollments=rows, students=students_list, classes=classes_list)

@app.route("/attendance", methods=["GET", "POST"])
@staff_required
def attendance():
    db = get_db()
    cur = db.cursor(dictionary=True)
    if request.method == "POST":
        class_id = request.form.get("class_id")
        attendance_date = request.form.get("attendance_date") or str(date.today())
        try:
            cur.execute("""SELECT e.enrollment_id, e.student_id, s.full_name FROM enrollments e
                           JOIN students s ON e.student_id=s.student_id WHERE e.class_id=%s""", (class_id,))
            enrolled = cur.fetchall()
            ids = [r["enrollment_id"] for r in enrolled]
            old = {}
            if ids:
                marks = ",".join(["%s"] * len(ids))
                cur.execute(f"SELECT enrollment_id, status FROM attendance WHERE attendance_date=%s AND enrollment_id IN ({marks})",
                            (attendance_date, *ids))
                old = {r["enrollment_id"]: r["status"] for r in cur.fetchall()}
            cur.execute("""SELECT student_id FROM leave_requests WHERE status='Approved'
                           AND from_date <= %s AND to_date >= %s""", (attendance_date, attendance_date))
            on_leave = {r["student_id"] for r in cur.fetchall()}
            changes, saved = [], 0
            for r in enrolled:
                status = request.form.get(f"status_{r['enrollment_id']}")
                if status not in ("Present", "Absent", "Late", "Excused"):
                    continue
                if status == "Absent" and r["student_id"] in on_leave:
                    status = "Excused"   # approved leave turns an absence into an excused day
                cur.execute("""INSERT INTO attendance (enrollment_id, attendance_date, status, marked_by)
                               VALUES (%s,%s,%s,%s)
                               ON DUPLICATE KEY UPDATE status=VALUES(status), marked_by=VALUES(marked_by)""",
                            (r["enrollment_id"], attendance_date, status, session["user_id"]))
                saved += 1
                before = old.get(r["enrollment_id"])
                if before and before != status:
                    changes.append(f"{r['full_name']}: {before} -> {status}")
            audit(cur, "ATTENDANCE_SAVED", f"class #{class_id}, {attendance_date}, {saved} record(s)")
            for line in changes:
                audit(cur, "ATTENDANCE_CHANGED", f"class #{class_id}, {attendance_date}: {line}")
            db.commit()
            flash("Attendance saved successfully." + (f" {len(changes)} earlier entr{'y was' if len(changes) == 1 else 'ies were'} changed (logged)." if changes else ""), "success")
        except Error as e:
            db.rollback()
            flash(f"Could not save attendance: {e}", "danger")
        cur.close()
        db.close()
        return redirect(url_for("attendance", class_id=class_id, date=attendance_date))
    cur.execute("SELECT class_id, class_name, section FROM classes ORDER BY class_name")
    classes_list = cur.fetchall()
    selected_class = request.args.get("class_id", type=int)
    chosen_date = features.parse_date(request.args.get("date")) or date.today()
    roster = []
    if selected_class:
        cur.execute("""SELECT e.enrollment_id, e.student_id, s.full_name, s.registration_no,
                       a.status AS current_status
                       FROM enrollments e JOIN students s ON e.student_id=s.student_id
                       LEFT JOIN attendance a ON a.enrollment_id=e.enrollment_id AND a.attendance_date=%s
                       WHERE e.class_id=%s ORDER BY s.full_name""", (chosen_date, selected_class))
        roster = cur.fetchall()
        cur.execute("""SELECT student_id FROM leave_requests WHERE status='Approved'
                       AND from_date <= %s AND to_date >= %s""", (chosen_date, chosen_date))
        on_leave = {r["student_id"] for r in cur.fetchall()}
        for r in roster:
            r["on_leave"] = r["student_id"] in on_leave
    cur.close()
    db.close()
    return render_template("attendance.html", classes=classes_list, roster=roster,
                           selected_class=selected_class, chosen_date=str(chosen_date))

# ---------------- REST API ----------------
def api_login_required(view):
    """Return JSON errors for API requests instead of redirecting to the login page."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return jsonify({"success": False, "error": "Authentication required. Please log in first."}), 401
        if session.get("role") == "student":
            return jsonify({"success": False, "error": "Staff permission required."}), 403
        return view(*args, **kwargs)
    return wrapped

def api_admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return jsonify({"success": False, "error": "Authentication required."}), 401
        if session.get("role") != "admin":
            return jsonify({"success": False, "error": "Admin permission required."}), 403
        return view(*args, **kwargs)
    return wrapped

@app.get("/api/health")
def api_health():
    """Simple service status endpoint; does not expose database credentials."""
    try:
        db = get_db()
        db.close()
        return jsonify({"success": True, "application": "Smart Attendance System", "status": "online", "database": "connected"})
    except Error:
        return jsonify({"success": False, "application": "Smart Attendance System", "status": "online", "database": "unavailable"}), 503

@app.get("/api/overview")
@api_login_required
def api_overview():
    try:
        db = get_db()
        cur = db.cursor(dictionary=True)
        cur.execute("SELECT COUNT(*) AS total_students FROM students")
        students_total = cur.fetchone()["total_students"]
        cur.execute("SELECT COUNT(*) AS total_teachers FROM teachers")
        teachers_total = cur.fetchone()["total_teachers"]
        cur.execute("SELECT COUNT(*) AS present_today FROM attendance WHERE attendance_date=%s AND status='Present'", (date.today(),))
        present = cur.fetchone()["present_today"]
        cur.execute("SELECT COUNT(*) AS absent_today FROM attendance WHERE attendance_date=%s AND status='Absent'", (date.today(),))
        absent = cur.fetchone()["absent_today"]
        cur.close()
        db.close()
        return jsonify({"success": True, "data": {
            "date": str(date.today()), "students": students_total, "teachers": teachers_total,
            "present_today": present, "absent_today": absent
        }})
    except Error:
        return jsonify({"success": False, "error": "Could not load overview data."}), 500

@app.route("/api/students", methods=["GET", "POST"])
@api_login_required
def api_students():
    if request.method == "POST":
        if session.get("role") != "admin":
            return jsonify({"success": False, "error": "Admin permission required."}), 403
        data = request.get_json(silent=True) or {}
        reg = str(data.get("registration_no", "")).strip()
        name = str(data.get("full_name", "")).strip()
        if not reg or not name:
            return jsonify({"success": False, "error": "registration_no and full_name are required."}), 400
        try:
            db = get_db()
            cur = db.cursor()
            cur.execute("""INSERT INTO students (registration_no, full_name, email, department, semester)
                           VALUES (%s,%s,%s,%s,%s)""",
                        (reg, name, data.get("email") or None, data.get("department") or None, data.get("semester")))
            new_id = cur.lastrowid
            audit(cur, "API_STUDENT_CREATED", f"{reg} - {name} (id #{new_id})")
            db.commit()
            cur.close()
            db.close()
            return jsonify({"success": True, "message": "Student created.", "student_id": new_id}), 201
        except Error as e:
            return jsonify({"success": False, "error": "Could not create student. Check for duplicate registration number or invalid data."}), 409
    try:
        db = get_db()
        cur = db.cursor(dictionary=True)
        cur.execute("""SELECT student_id, registration_no, full_name, email, department, semester
                       FROM students ORDER BY full_name""")
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify({"success": True, "count": len(rows), "data": rows})
    except Error:
        return jsonify({"success": False, "error": "Could not load students."}), 500

@app.route("/api/attendance", methods=["GET", "POST"])
@api_login_required
def api_attendance():
    if request.method == "POST":
        if session.get("role") not in ("admin", "teacher"):
            return jsonify({"success": False, "error": "Only admin or teacher accounts can mark attendance."}), 403
        data = request.get_json(silent=True) or {}
        items = data.get("records")
        if not isinstance(items, list) or not items:
            return jsonify({"success": False, "error": "Send a non-empty records array."}), 400
        attendance_date = data.get("attendance_date") or str(date.today())
        db = cur = None
        try:
            # Validate the date before writing records.
            date.fromisoformat(attendance_date)
            for item in items:
                if not isinstance(item, dict) or not item.get("enrollment_id") or item.get("status") not in ("Present", "Absent", "Late", "Excused"):
                    return jsonify({"success": False, "error": "Each record needs enrollment_id and status: Present, Absent, Late, or Excused."}), 400
            db = get_db()
            cur = db.cursor()
            for item in items:
                cur.execute("""INSERT INTO attendance (enrollment_id, attendance_date, status, marked_by)
                               VALUES (%s,%s,%s,%s)
                               ON DUPLICATE KEY UPDATE status=VALUES(status), marked_by=VALUES(marked_by)""",
                            (item["enrollment_id"], attendance_date, item["status"], session["user_id"]))
            audit(cur, "API_ATTENDANCE_SAVED", f"{len(items)} record(s) for {attendance_date}")
            db.commit()
            return jsonify({"success": True, "message": "Attendance saved.", "saved_records": len(items), "attendance_date": attendance_date})
        except ValueError:
            return jsonify({"success": False, "error": "attendance_date must use YYYY-MM-DD format."}), 400
        except Error:
            if db:
                db.rollback()
            return jsonify({"success": False, "error": "Could not save attendance. Check enrollment IDs and database constraints."}), 400
        finally:
            if cur:
                cur.close()
            if db:
                db.close()

    class_id = request.args.get("class_id", type=int)
    on_date = request.args.get("date")
    try:
        if on_date:
            date.fromisoformat(on_date)
        db = get_db()
        cur = db.cursor(dictionary=True)
        query = """SELECT a.attendance_id, a.enrollment_id, s.full_name, s.registration_no,
                          cl.class_name, a.attendance_date, a.status
                   FROM attendance a
                   JOIN enrollments e ON a.enrollment_id=e.enrollment_id
                   JOIN students s ON e.student_id=s.student_id
                   JOIN classes cl ON e.class_id=cl.class_id
                   WHERE 1=1"""
        params = []
        if class_id:
            query += " AND cl.class_id=%s"
            params.append(class_id)
        if on_date:
            query += " AND a.attendance_date=%s"
            params.append(on_date)
        query += " ORDER BY a.attendance_date DESC, s.full_name"
        cur.execute(query, tuple(params))
        rows = cur.fetchall()
        for row in rows:
            row["attendance_date"] = str(row["attendance_date"])
        cur.close()
        db.close()
        return jsonify({"success": True, "count": len(rows), "data": rows})
    except ValueError:
        return jsonify({"success": False, "error": "date must use YYYY-MM-DD format."}), 400
    except Error:
        return jsonify({"success": False, "error": "Could not load attendance."}), 500

@app.get("/api/reports")
@api_login_required
def api_reports():
    try:
        db = get_db()
        cur = db.cursor(dictionary=True)
        rows = fetch_report_rows(cur)
        keep = ("full_name", "registration_no", "class_name", "total", "present", "late", "absent",
                "excused", "percentage", "level", "advice")
        rows = [{k: r[k] for k in keep} for r in rows]
        cur.close()
        db.close()
        return jsonify({"success": True, "count": len(rows), "attendance_warning_threshold": features.TARGET, "data": rows})
    except Error:
        return jsonify({"success": False, "error": "Could not generate reports."}), 500

@app.get("/api-docs")
@staff_required
def api_docs():
    return render_template("api_docs.html")

@app.cli.command("create-admin")
def create_admin():
    """Create the first admin account: flask --app app create-admin"""
    import getpass
    name = input("Admin full name: ").strip()
    email = input("Admin email: ").strip().lower()
    password = getpass.getpass("Admin password: ")
    if not name or not email or len(password) < 8:
        print("Name/email are required and password must be at least 8 characters.")
        return
    db = get_db()
    cur = db.cursor()
    cur.execute("""INSERT INTO users (full_name, email, password_hash, role)
                   VALUES (%s,%s,%s,'admin')""",
                (name, email, generate_password_hash(password)))
    db.commit()
    cur.close()
    db.close()
    print("Admin account created successfully.")

features.register(app, get_db)
try:
    features.ensure_schema(get_db)
except Exception as exc:   # database not reachable yet: the app still starts and shows the error on login
    print("Schema check skipped:", exc)

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "check-db":
        try:
            db = get_db()
            print("Database connection successful!")
            db.close()
        except Error as e:
            print("Database connection failed:", e)
    else:
        # Set APP_HOST=0.0.0.0 in .env to let phones on the same WiFi open the app (needed for QR scanning).
        host = os.getenv("APP_HOST", "127.0.0.1")
        app.run(host=host, port=int(os.getenv("APP_PORT", "5000")), debug=(host == "127.0.0.1"))
