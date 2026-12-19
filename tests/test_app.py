"""Automated test suite for Smart Attendance System (SmartAttend).

Run:
    .\\.venv\\Scripts\\python.exe -m pytest -v

All tests use clearly prefixed temporary records (`PYTEST_*`) and delete them
in teardown so existing demo data remains untouched.
"""
import os
import sys
import time
from datetime import date, timedelta

import pytest
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as sa_app
import features


@pytest.fixture(scope="module")
def test_accounts():
    """Ensure temporary test admin/teacher/student users exist for the test run."""
    db = sa_app.get_db()
    cur = db.cursor(dictionary=True)
    created_users = []
    created_student = None
    created_teacher = None

    def make_user(name, email, pw, role):
        cur.execute("SELECT user_id FROM users WHERE email=%s", (email,))
        row = cur.fetchone()
        if row:
            return row["user_id"]
        cur.execute(
            "INSERT INTO users (full_name, email, password_hash, role) VALUES (%s,%s,%s,%s)",
            (name, email, generate_password_hash(pw), role),
        )
        created_users.append(cur.lastrowid)
        return cur.lastrowid

    admin_uid = make_user("Pytest Admin", "pytest_admin@test.local", "Pytest@1234", "admin")
    teacher_uid = make_user("Pytest Teacher", "pytest_teacher@test.local", "Pytest@1234", "teacher")
    student_uid = make_user("Pytest Student", "pytest_student@test.local", "Pytest@1234", "student")

    cur.execute(
        "INSERT INTO teachers (user_id, employee_no, full_name, email, department) VALUES (%s,%s,%s,%s,%s)",
        (teacher_uid, "PYTEST-T01", "Pytest Teacher", "pytest_teacher@test.local", "CS"),
    )
    created_teacher = cur.lastrowid

    cur.execute(
        "INSERT INTO students (user_id, registration_no, full_name, email, department, semester) VALUES (%s,%s,%s,%s,%s,%s)",
        (student_uid, "PYTEST-S01", "Pytest Student", "pytest_student@test.local", "CS", 4),
    )
    created_student = cur.lastrowid
    db.commit()
    cur.close()
    db.close()

    yield {
        "admin_uid": admin_uid,
        "teacher_uid": teacher_uid,
        "student_uid": student_uid,
        "teacher_id": created_teacher,
        "student_id": created_student,
    }

    # Cleanup all temporary test artifacts
    db = sa_app.get_db()
    cur = db.cursor()
    try:
        cur.execute("DELETE FROM audit_log WHERE user_name LIKE 'Pytest%' OR details LIKE '%PYTEST%' OR details LIKE '%pytest%'")
        cur.execute("DELETE FROM qr_scans WHERE student_id=%s", (created_student,))
        cur.execute("DELETE FROM qr_sessions WHERE created_by IN (%s,%s)", (admin_uid, teacher_uid))
        cur.execute("DELETE FROM leave_requests WHERE student_id=%s", (created_student,))
        cur.execute(
            """DELETE FROM attendance WHERE enrollment_id IN (
                   SELECT enrollment_id FROM enrollments WHERE student_id=%s
               )""",
            (created_student,),
        )
        cur.execute("DELETE FROM enrollments WHERE student_id=%s", (created_student,))
        cur.execute("DELETE FROM classes WHERE class_name LIKE 'PYTEST%'")
        cur.execute("DELETE FROM courses WHERE course_code LIKE 'PYTEST%'")
        cur.execute("DELETE FROM students WHERE registration_no LIKE 'PYTEST%'")
        cur.execute("DELETE FROM teachers WHERE employee_no LIKE 'PYTEST%'")
        for uid in created_users:
            cur.execute("DELETE FROM users WHERE user_id=%s", (uid,))
        db.commit()
    finally:
        cur.close()
        db.close()


@pytest.fixture
def client():
    sa_app.app.config["TESTING"] = True
    with sa_app.app.test_client() as c:
        yield c


def login(client, email, password="Pytest@1234"):
    return client.post("/login", data={"email": email, "password": password}, follow_redirects=False)


# TC-01: Admin login succeeds and lands on dashboard
def test_tc01_admin_login(client, test_accounts):
    res = login(client, "pytest_admin@test.local")
    assert res.status_code == 302
    assert "/dashboard" in res.headers["Location"]
    dash = client.get("/dashboard")
    assert dash.status_code == 200
    assert date.today().strftime("%d %b %Y").encode() in dash.data


# TC-02: Teacher login succeeds and sees staff sidebar links
def test_tc02_teacher_login(client, test_accounts):
    res = login(client, "pytest_teacher@test.local")
    assert res.status_code == 302
    dash = client.get("/dashboard")
    assert dash.status_code == 200
    assert b"Leave Requests" in dash.data
    assert b"Early Warning" in dash.data
    assert b"Audit Log" not in dash.data


# TC-03: Student login redirects to My Attendance portal
def test_tc03_student_login_redirect(client, test_accounts):
    res = login(client, "pytest_student@test.local")
    assert res.status_code == 302
    follow = client.get("/dashboard", follow_redirects=True)
    assert follow.status_code == 200
    assert b"My attendance" in follow.data
    assert b"My Leaves" in follow.data


# TC-04: Invalid login fails safely with error flash
def test_tc04_invalid_login(client):
    res = login(client, "nobody@test.local", "WrongPass123")
    assert res.status_code == 200
    assert b"Email or password is incorrect." in res.data


# TC-05: Role-based access control blocks unauthorized roles
def test_tc05_rbac_restrictions(client, test_accounts):
    login(client, "pytest_student@test.local")
    assert client.get("/students").status_code == 302
    assert client.get("/audit").status_code == 302
    assert client.get("/api/students").status_code == 403

    client.get("/logout")
    login(client, "pytest_teacher@test.local")
    assert client.get("/students").status_code == 302
    assert client.get("/audit").status_code == 302
    assert client.post("/api/students", json={"registration_no": "X", "full_name": "Y"}).status_code == 403


# TC-06: Course creation and duplicate course code prevention
def test_tc06_course_create_and_duplicate(client, test_accounts):
    login(client, "pytest_admin@test.local")
    res = client.post("/courses", data={"course_code": "PYTEST-C1", "course_name": "Pytest Course", "credit_hours": 3}, follow_redirects=True)
    assert res.status_code == 200
    assert b"Course added successfully." in res.data

    dup = client.post("/courses", data={"course_code": "PYTEST-C1", "course_name": "Duplicate", "credit_hours": 3}, follow_redirects=True)
    assert b"Could not add course" in dup.data


# TC-07: Class creation shows course_code in dropdown and section update works
def test_tc07_class_create_and_section_edit(client, test_accounts):
    login(client, "pytest_admin@test.local")
    db = sa_app.get_db()
    cur = db.cursor()
    cur.execute("SELECT course_id FROM courses WHERE course_code='PYTEST-C1'")
    course_id = cur.fetchone()[0]
    cur.close()
    db.close()

    page = client.get("/classes")
    assert b"PYTEST-C1 - Pytest Course" in page.data

    res = client.post(
        "/classes",
        data={
            "class_name": "PYTEST-CLS1",
            "section": "A",
            "academic_year": "2026-27",
            "course_id": course_id,
            "teacher_id": test_accounts["teacher_id"],
        },
        follow_redirects=True,
    )
    assert b"Class created successfully." in res.data

    db = sa_app.get_db()
    cur = db.cursor()
    cur.execute("SELECT class_id FROM classes WHERE class_name='PYTEST-CLS1'")
    class_id = cur.fetchone()[0]
    cur.close()
    db.close()

    upd = client.post(f"/classes/edit/{class_id}", data={"section": "B"}, follow_redirects=True)
    assert b"Class section updated successfully." in upd.data


# TC-08: Enrollment creation and duplicate enrollment prevention
def test_tc08_enrollment_and_duplicate(client, test_accounts):
    login(client, "pytest_admin@test.local")
    db = sa_app.get_db()
    cur = db.cursor()
    cur.execute("SELECT class_id FROM classes WHERE class_name='PYTEST-CLS1'")
    class_id = cur.fetchone()[0]
    cur.close()
    db.close()

    res = client.post(
        "/enrollments",
        data={"student_id": test_accounts["student_id"], "class_id": class_id},
        follow_redirects=True,
    )
    assert b"Student enrolled successfully." in res.data

    dup = client.post(
        "/enrollments",
        data={"student_id": test_accounts["student_id"], "class_id": class_id},
        follow_redirects=True,
    )
    assert b"Could not enroll student" in dup.data


# TC-09: Attendance math (LATE_COUNTS_AS_PRESENT, raw present vs late, Excused excluded)
def test_tc09_attendance_math(test_accounts):
    db = sa_app.get_db()
    cur = db.cursor(dictionary=True)
    cur.execute(
        "SELECT enrollment_id FROM enrollments WHERE student_id=%s LIMIT 1",
        (test_accounts["student_id"],),
    )
    eid = cur.fetchone()["enrollment_id"]
    base = date.today() - timedelta(days=10)
    statuses = ["Present", "Late", "Absent", "Excused"]
    for i, st in enumerate(statuses):
        cur.execute(
            """INSERT INTO attendance (enrollment_id, attendance_date, status, marked_by)
               VALUES (%s,%s,%s,%s)
               ON DUPLICATE KEY UPDATE status=VALUES(status)""",
            (eid, base + timedelta(days=i), st, test_accounts["admin_uid"]),
        )
    db.commit()

    rows = features.fetch_report_rows(cur, student_id=test_accounts["student_id"])
    cur.close()
    db.close()
    assert len(rows) == 1
    r = rows[0]
    assert r["total"] == 3          # Excused excluded from denominator
    assert r["present"] == 1        # Raw Present (no double counting with Late)
    assert r["late"] == 1
    assert r["absent"] == 1
    assert r["excused"] == 1
    assert r["attended"] == 2       # Present + Late (LATE_COUNTS_AS_PRESENT=True)
    assert r["percentage"] == 66.7  # 2 / 3 * 100
    assert r["level"] == "warning"


# TC-10: Leave approval converts past Absent into Excused
def test_tc10_leave_approval_converts_absent(client, test_accounts):
    db = sa_app.get_db()
    cur = db.cursor(dictionary=True)
    absent_day = date.today() - timedelta(days=8)  # matches Absent from TC-09
    cur.execute(
        "INSERT INTO leave_requests (student_id, from_date, to_date, reason, status) VALUES (%s,%s,%s,%s,'Pending')",
        (test_accounts["student_id"], absent_day, absent_day, "PYTEST Medical leave"),
    )
    leave_id = cur.lastrowid
    db.commit()
    cur.close()
    db.close()

    login(client, "pytest_admin@test.local")
    res = client.post(f"/leaves/{leave_id}/decide", data={"action": "approve"}, follow_redirects=True)
    assert res.status_code == 200
    assert b"Leave approved." in res.data

    db = sa_app.get_db()
    cur = db.cursor(dictionary=True)
    cur.execute("SELECT status FROM attendance WHERE attendance_date=%s AND enrollment_id IN (SELECT enrollment_id FROM enrollments WHERE student_id=%s)", (absent_day, test_accounts["student_id"]))
    assert cur.fetchone()["status"] == "Excused"
    cur.close()
    db.close()


# TC-11: QR token HMAC generation and validation
def test_tc11_qr_token_validation():
    secret = "pytest-qr-secret-key"
    qr_id = 999
    now_window = int(time.time() // features.QR_WINDOW)
    valid_tok = features.qr_token(secret, qr_id, now_window)
    prev_tok = features.qr_token(secret, qr_id, now_window - 1)
    stale_tok = features.qr_token(secret, qr_id, now_window - 5)

    assert features.token_ok(secret, qr_id, valid_tok) is True
    assert features.token_ok(secret, qr_id, prev_tok) is True
    assert features.token_ok(secret, qr_id, stale_tok) is False
    assert features.token_ok(secret, qr_id, "invalidtoken") is False


# TC-12: REST API health (public) & auth enforcement
def test_tc12_api_health_and_auth(client):
    h = client.get("/api/health")
    assert h.status_code == 200
    data = h.get_json()
    assert data["success"] is True
    assert data["database"] == "connected"

    ov = client.get("/api/overview")
    assert ov.status_code == 401
    assert ov.get_json()["success"] is False


# TC-13: REST API POST /api/students & POST /api/attendance (supports Excused)
def test_tc13_api_post_endpoints(client, test_accounts):
    login(client, "pytest_admin@test.local")
    sres = client.post(
        "/api/students",
        json={
            "registration_no": "PYTEST-API-S1",
            "full_name": "Pytest API Student",
            "email": "pytest_api@test.local",
            "department": "CS",
            "semester": 4,
        },
    )
    assert sres.status_code == 201
    assert sres.get_json()["success"] is True

    db = sa_app.get_db()
    cur = db.cursor()
    cur.execute("SELECT enrollment_id FROM enrollments WHERE student_id=%s LIMIT 1", (test_accounts["student_id"],))
    eid = cur.fetchone()[0]
    cur.close()
    db.close()

    ares = client.post(
        "/api/attendance",
        json={
            "attendance_date": str(date.today() - timedelta(days=20)),
            "records": [{"enrollment_id": eid, "status": "Excused"}],
        },
    )
    assert ares.status_code == 200
    assert ares.get_json()["saved_records"] == 1


# TC-14: Excel & PDF report exports return valid downloadable files
def test_tc14_report_exports(client, test_accounts):
    login(client, "pytest_admin@test.local")
    xlsx = client.get("/reports/export")
    assert xlsx.status_code == 200
    assert b"PK" == xlsx.data[:2]  # valid ZIP/XLSX magic bytes

    pdf = client.get("/reports/export.pdf")
    assert pdf.status_code == 200
    assert b"%PDF" == pdf.data[:4]
