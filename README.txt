SMART ATTENDANCE SYSTEM (SmartAttend) - SETUP GUIDE
===================================================

REQUIREMENTS
- Python 3.10 or newer (Python 3.12+ recommended)
- MySQL Server
- MySQL Workbench (optional, useful for running database.sql)
- VS Code (recommended)

1. CLONE OR EXTRACT THE PROJECT
Clone the repository or extract the folder, e.g.:
D:\Smart_Attendance_System

2. CREATE THE DATABASE
Open MySQL Workbench, connect to your local MySQL server, open database.sql,
and execute the complete script. It creates the smart_attendance database
and all 12 tables (users, students, teachers, courses, classes, enrollments,
attendance, leave_requests, audit_log, qr_sessions, qr_scans, alert_log).
Note: The app also runs features.ensure_schema() at startup to safely upgrade
older schemas.

3. CONFIGURE ENVIRONMENT VARIABLES
Copy .env.example to .env and replace YOUR_MYSQL_PASSWORD with your own
MySQL password. Optionally configure SMTP settings for live alert emails
(otherwise emails run in demo mode and print to the terminal).
Do not commit or share your .env file.

4. OPEN THE PROJECT IN VS CODE
Open the Smart_Attendance_System folder in VS Code.

5. CREATE AND ACTIVATE A VIRTUAL ENVIRONMENT
In PowerShell:
py -m venv .venv
.\.venv\Scripts\Activate.ps1

If PowerShell blocks activation, run once in the same terminal:
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass

6. INSTALL PYTHON DEPENDENCIES
python -m pip install -r requirements.txt

7. CREATE YOUR ADMIN LOGIN
flask --app app create-admin

Enter your name, email and a password of at least 8 characters when prompted.
This stores a securely hashed admin password in the users table.

8. START THE APPLICATION
python app.py

Open http://127.0.0.1:5000 in your browser and sign in as admin.

RECOMMENDED FIRST-TIME DATA ENTRY ORDER
1. Add teachers (and optionally create teacher login accounts).
2. Add courses.
3. Create classes (assign a course and teacher).
4. Add students (with parent contact details and optional student logins).
5. Enroll students in classes.
6. Mark attendance manually or start a rotating QR session.
7. View Dashboard graphs, Reports (Excel/PDF export), Early Warning,
   Leave Requests, Alerts, and Audit Log.

ATTENDANCE CALCULATION RULES
- Attendance is unique per enrollment and date. Re-saving updates the record.
- Statuses: Present, Absent, Late, Excused.
- Target attendance: 75% (Critical below 60%).
- LATE_COUNTS_AS_PRESENT = True in features.py:
  Attendance % = (Present + Late) / (Present + Late + Absent) * 100.
- Excused days (from approved leave requests) are excluded from the denominator.
- Report and Portal tables display raw Present, Late, Absent, and Excused counts
  separately so Present + Late + Absent = Sessions.

SECURITY NOTES
- Use a strong SECRET_KEY, dedicated least-privilege MySQL user, HTTPS,
  CSRF protection, rate limiting, and backups before any public deployment.

9. REST API
After logging into the web app, open REST API Guide (/api-docs) from the sidebar.
Available endpoints:
- GET  /api/health      (public status check)
- GET  /api/overview    (staff login required)
- GET  /api/students    (staff login required)
- POST /api/students    (admin only; JSON body)
- GET  /api/attendance  (staff login required; optional ?class_id= &date= filters)
- POST /api/attendance  (admin/teacher role; JSON records array, supports Excused)
- GET  /api/reports     (staff login required)

Protected API endpoints use the authenticated Flask session cookie.
