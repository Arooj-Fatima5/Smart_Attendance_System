SMART ATTENDANCE SYSTEM - SETUP GUIDE
=====================================

REQUIREMENTS
- Python 3.10 or newer (Python 3.12 recommended)
- MySQL Server
- MySQL Workbench (optional, useful for running database.sql)
- VS Code (recommended)

1. EXTRACT THE ZIP
Extract Smart_Attendance_System.zip to a folder, for example:
D:\Smart_Attendance_System

2. CREATE THE DATABASE
Open MySQL Workbench, connect to your local MySQL server, open database.sql,
and execute the complete script. It creates the smart_attendance database
and its seven tables.

3. CONFIGURE THE DATABASE PASSWORD
In the project folder, copy .env.example and rename the copy to .env.
Open .env and replace YOUR_MYSQL_ROOT_PASSWORD with your own MySQL password.
Do not share your .env file or password.

4. OPEN THE PROJECT IN VS CODE
Open the extracted Smart_Attendance_System folder in VS Code.

5. CREATE AND ACTIVATE A VIRTUAL ENVIRONMENT
In the VS Code terminal (PowerShell), run:

py -m venv .venv
.\.venv\Scripts\Activate.ps1

If PowerShell blocks activation, run this once in the same terminal:
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
Then activate again.

6. INSTALL THE PYTHON LIBRARIES
python -m pip install -r requirements.txt

7. CREATE YOUR ADMIN LOGIN
Run:
flask --app app create-admin

Enter your name, email and a password of at least 8 characters when prompted.
This creates a securely hashed admin password in the users table.

8. START THE APPLICATION
Run:
python app.py

Open this address in your browser:
http://127.0.0.1:5000

Sign in using the admin email and password you created.

RECOMMENDED FIRST-TIME DATA ENTRY ORDER
1. Add teachers.
2. Add courses.
3. Create classes (assign a course and teacher).
4. Add students.
5. Enroll students in classes.
6. Open Mark Attendance and record attendance.
7. Open Reports to see attendance percentages.

IMPORTANT NOTES
- This is an educational PBL starter application, intended to run locally.
- The first version provides admin management, attendance entry and reports.
- Teacher/student self-service login screens and edit/delete workflows can be
  added as the next development milestone.
- Attendance is unique per enrollment and date. Re-saving that date updates
  the existing status rather than creating a duplicate.
- Attendance percentage = Present sessions / Recorded sessions * 100.
- Late is recorded separately and is not counted as Present in the current report.
- For a real deployment, use a strong SECRET_KEY, a dedicated MySQL user with
  limited permissions, HTTPS, backups and production security settings.

\n9. REST API (NEW)\n\nAfter logging into the application, open REST API Guide from the sidebar.\nAvailable endpoints:\n- GET /api/health (public status check)\n- GET /api/overview (login required)\n- GET /api/students (login required)\n- POST /api/students (admin only; JSON body)\n- GET /api/attendance (login required; optional class_id and date filters)\n- POST /api/attendance (admin/teacher role; JSON records array)\n- GET /api/reports (login required)\n\nThe API returns JSON responses. The web app's login session is used for protected\nendpoints. This starter version does not include API-token authentication or a\npublic mobile-app deployment configuration.\n