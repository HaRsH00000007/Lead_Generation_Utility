import sqlite3
import json

db_path = r"C:\Users\Dharmendra\Lead_Generation_Utility\backend\leadgen.db"
conn = sqlite3.connect(db_path)
cursor = conn.cursor()

print("--- RECENT JOBS ---")
cursor.execute("""
    SELECT job_id, search_query, input_value, status, error, 
           businesses_discovered, unique_companies, final_leads, 
           sources_discovered, sources_scanned, sources_blocked,
           notes, failure_breakdown
    FROM lead_jobs 
    ORDER BY created_at DESC 
    LIMIT 10;
""")

jobs = cursor.fetchall()
for j in jobs:
    print(f"Job ID: {j[0]}")
    print(f"  Search Query: {j[1]}")
    print(f"  Input Value: {j[2]}")
    print(f"  Status: {j[3]}")
    print(f"  Error: {j[4]}")
    print(f"  Discovered Businesses: {j[5]} | Unique Co: {j[6]} | Leads: {j[7]}")
    print(f"  Sources: Discovered {j[8]} | Scanned {j[9]} | Blocked {j[10]}")
    if j[11]:
        print("  Notes:", j[11])
    if j[12]:
        print("  Failures:", j[12])
    print("-" * 60)

print("\n--- RECENT SOURCE PAGES ---")
cursor.execute("""
    SELECT url, fetch_status, http_status, error
    FROM source_pages
    ORDER BY created_at DESC
    LIMIT 15;
""")
pages = cursor.fetchall()
for p in pages:
    print(f"URL: {p[0]} | Status: {p[1]} | HTTP: {p[2]} | Error: {p[3]}")

conn.close()
