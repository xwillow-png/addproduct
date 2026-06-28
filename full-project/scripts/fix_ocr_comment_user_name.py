import app


def main():
    app.ensure_schema()
    with app.db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT c.created_by_user_id, m.username
                FROM douyin_comments c
                JOIN member_users m ON m.id = c.created_by_user_id
                WHERE c.source_type IN ('screenshot', 'screenshot_ocr')
                  AND c.created_by_user_id IS NOT NULL
                """
            )
            users = cur.fetchall()
            total = 0
            for user in users:
                name = app.ocr_comment_user_name(user["username"])
                cur.execute(
                    """
                    UPDATE douyin_comments
                    SET user_name = %s
                    WHERE source_type IN ('screenshot', 'screenshot_ocr')
                      AND created_by_user_id = %s
                    """,
                    (name, user["created_by_user_id"]),
                )
                print(user["created_by_user_id"], name, cur.rowcount)
                total += cur.rowcount
    print("updated", total)


if __name__ == "__main__":
    main()
