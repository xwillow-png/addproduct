import app

app.ensure_schema()
with app.db() as conn:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT rank_score, content FROM douyin_comments
            WHERE product_id = %s
              AND source_type IN ('screenshot', 'screenshot_ocr')
            ORDER BY created_at DESC
            """,
            (3546894309716573689,),
        )
        rows = cur.fetchall()
print("count", len(rows))
for row in rows:
    print("-", row["rank_score"], row["content"])
