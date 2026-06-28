import app


def main():
    app.ensure_schema()
    with app.db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT comment_id, created_at
                FROM douyin_comments
                WHERE source_type IN ('screenshot', 'screenshot_ocr')
                  AND (comment_time IS NULL OR comment_time = '' OR comment_time = '0000-00-00 00:00:00')
                """
            )
            rows = cur.fetchall()
            updated = 0
            for row in rows:
                created_at = row["created_at"]
                if hasattr(created_at, "strftime"):
                    value = created_at.strftime("%Y-%m-%d %H:%M:%S")
                else:
                    value = str(created_at)[:19]
                cur.execute(
                    "UPDATE douyin_comments SET comment_time = %s WHERE comment_id = %s",
                    (value, row["comment_id"]),
                )
                updated += cur.rowcount
            cur.execute(
                """
                UPDATE douyin_comments
                SET comment_time = DATE_FORMAT(created_at, '%Y-%m-%d %H:%i:%s')
                WHERE source_type IN ('screenshot', 'screenshot_ocr')
                  AND (comment_time IS NULL OR comment_time = '' OR comment_time = '0000-00-00 00:00:00')
                """
            )
            updated += cur.rowcount
            print("updated", updated)


if __name__ == "__main__":
    main()
