import sqlite3
import json

db_path = r"C:\Users\Dharmendra\Lead_Generation_Utility\backend\leadgen.db"
conn = sqlite3.connect(db_path)
cursor = conn.cursor()

cursor.execute("SELECT discovery_report, notes FROM lead_jobs ORDER BY created_at DESC LIMIT 1;")
job = cursor.fetchone()
if job:
    report = json.loads(job[0]) if job[0] else {}
    notes = json.loads(job[1]) if job[1] else []
    print("--- NOTES ---")
    print(json.dumps(notes, indent=2))
    print("\n--- DISCOVERY REPORT ---")
    print(json.dumps(report, indent=2))

conn.close()
