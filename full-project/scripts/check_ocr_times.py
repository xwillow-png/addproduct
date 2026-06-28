import app

app.ensure_schema()
with app.db() as conn:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT comment_id, comment_time, created_at, source_type, content
            FROM douyin_comments
            WHERE source_type IN ('screenshot', 'screenshot_ocr')
            ORDER BY created_at DESC
            """
        )
        rows = cur.fetchall()

for row in rows:
    print(row["comment_id"], repr(row["comment_time"]), row["created_at"], row["source_type"], row["content"][:50])
