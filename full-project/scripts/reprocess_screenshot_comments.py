import app


def main():
    app.ensure_schema()
    with app.db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, product_id, uploaded_by_user_id, file_path, contribution_points
                FROM comment_screenshot_uploads
                WHERE ocr_status = 'done'
                ORDER BY id ASC
                """
            )
            uploads = cur.fetchall()
            affected_users = sorted({row["uploaded_by_user_id"] for row in uploads})
            old_points = {}
            for user_id in affected_users:
                cur.execute(
                    "SELECT COALESCE(SUM(contribution_points), 0) AS points FROM comment_screenshot_uploads WHERE uploaded_by_user_id = %s",
                    (user_id,),
                )
                old_points[user_id] = int(cur.fetchone()["points"] or 0)

            product_user_pairs = sorted({(row["product_id"], row["uploaded_by_user_id"]) for row in uploads})
            for product_id, user_id in product_user_pairs:
                cur.execute(
                    """
                    DELETE FROM douyin_comments
                    WHERE product_id = %s
                      AND created_by_user_id = %s
                      AND source_type IN ('screenshot', 'screenshot_ocr')
                    """,
                    (product_id, user_id),
                )

            for row in uploads:
                text, engine, error = app.ocr_screenshot_text(row["file_path"])
                if error or not text:
                    cur.execute(
                        """
                        UPDATE comment_screenshot_uploads
                        SET status = %s, ocr_status = %s, ocr_engine = %s, ocr_text = %s,
                            ocr_error = %s, recognized_count = 0, duplicate_count = 0,
                            contribution_points = 0, ocr_at = CURRENT_TIMESTAMP
                        WHERE id = %s
                        """,
                        ("ocr_failed", "failed", engine, text[:20000] if text else None, (error or "未识别到有效文字。")[:1000], row["id"]),
                    )
                    print(row["id"], "failed")
                    continue
                comments = app.comments_from_ocr_text(
                    text,
                    row["product_id"],
                    row["uploaded_by_user_id"],
                    app.member_username(cur, row["uploaded_by_user_id"]),
                    row["id"],
                )
                inserted, duplicates = app.insert_comments(cur, comments)
                points = app.contribution_for_comments(inserted, duplicates)
                status = "recognized" if inserted or duplicates else "ocr_done"
                cur.execute(
                    """
                    UPDATE comment_screenshot_uploads
                    SET status = %s, ocr_status = %s, ocr_engine = %s, ocr_text = %s,
                        ocr_error = NULL, recognized_count = %s, duplicate_count = %s,
                        contribution_points = %s, ocr_at = CURRENT_TIMESTAMP,
                        recognized_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                    """,
                    (status, "done", engine, text[:20000], inserted, duplicates, points, row["id"]),
                )
                print(row["id"], status, inserted, duplicates, points)

            for user_id in affected_users:
                cur.execute(
                    "SELECT COALESCE(SUM(contribution_points), 0) AS points FROM comment_screenshot_uploads WHERE uploaded_by_user_id = %s",
                    (user_id,),
                )
                new_points = int(cur.fetchone()["points"] or 0)
                delta = new_points - old_points[user_id]
                if delta:
                    cur.execute(
                        """
                        UPDATE member_users
                        SET points = GREATEST(points + %s, 0),
                            contribution_value = GREATEST(contribution_value + %s, 0)
                        WHERE id = %s
                        """,
                        (delta, delta, user_id),
                    )
                print("user", user_id, "delta", delta)


if __name__ == "__main__":
    main()
