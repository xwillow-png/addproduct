import app


def main():
    app.ensure_schema()
    processed = 0
    with app.db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, product_id, uploaded_by_user_id, file_path
                FROM comment_screenshot_uploads
                WHERE (ocr_status IS NULL OR ocr_status = 'pending' OR status = 'pending'
                       OR ocr_engine IS NULL OR ocr_engine NOT LIKE 'rapidocr%')
                ORDER BY created_at DESC
                LIMIT 20
                """
            )
            rows = cur.fetchall()
            for row in rows:
                result = app.run_screenshot_ocr(
                    cur,
                    row["id"],
                    row["product_id"],
                    row["uploaded_by_user_id"],
                    row["file_path"],
                )
                print(row["id"], result["status"], result["inserted"], result["duplicates"], result["points"])
                processed += 1
    print("processed", processed)


if __name__ == "__main__":
    main()
