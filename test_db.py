
import os
import psycopg2

try:
    conn = psycopg2.connect(os.getenv("SUPABASE_DB_URL"))
    print("SUCCESS: Connected to A SQUARE Supabase!")

    cursor = conn.cursor()
    cursor.execute("SELECT current_database();")
    print("Database:", cursor.fetchone()[0])

    cursor.close()
    conn.close()

except Exception as e:
    print("Connection failed:", e)
