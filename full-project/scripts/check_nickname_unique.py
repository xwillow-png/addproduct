import json
import sys

sys.path.insert(0, "/opt/kanzhong-api")
import app

app.ensure_schema()
with app.db() as conn:
    with conn.cursor() as cur:
        cur.execute("SHOW INDEX FROM member_users WHERE Key_name = 'uniq_member_nickname'")
        index_rows = cur.fetchall()
        cur.execute(
            """
            SELECT nickname, COUNT(*) AS total
            FROM member_users
            WHERE nickname IS NOT NULL AND TRIM(nickname) <> ''
            GROUP BY nickname
            HAVING COUNT(*) > 1
            """
        )
        duplicates = cur.fetchall()
print(json.dumps({"unique_index_rows": len(index_rows), "duplicates": duplicates}, ensure_ascii=False, default=str))
