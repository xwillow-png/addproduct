import argparse
import importlib
import json
import sys


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default="\u91d1\u54e5\u4e0d\u7b80\u5355")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    sys.path.insert(0, "/opt/kanzhong-api")
    app = importlib.import_module("app")
    with app.db() as conn:
        with conn.cursor() as cur:
            like = f"%{args.name}%"
            cur.execute(
                """
                SELECT id, member_no, username, nickname, role
                FROM member_users
                WHERE username LIKE %s OR nickname LIKE %s OR member_no LIKE %s
                ORDER BY id
                """,
                (like, like, like),
            )
            users = cur.fetchall()
            print(json.dumps({"matched_users": users}, ensure_ascii=False, default=str))
            if len(users) != 1:
                print(json.dumps({"ok": False, "message": "matched user count is not 1"}, ensure_ascii=False))
                return 2

            user_id = users[0]["id"]
            cur.execute(
                """
                SELECT COUNT(*) AS total
                FROM douyin_products
                WHERE created_by_user_id IS NULL OR created_by_user_id = 0
                """
            )
            pending = cur.fetchone()["total"]
            print(json.dumps({"legacy_product_count": pending, "target_user_id": user_id}, ensure_ascii=False, default=str))
            if args.apply:
                cur.execute(
                    """
                    UPDATE douyin_products
                    SET created_by_user_id = %s
                    WHERE created_by_user_id IS NULL OR created_by_user_id = 0
                    """,
                    (user_id,),
                )
                print(json.dumps({"ok": True, "updated": cur.rowcount}, ensure_ascii=False, default=str))
            else:
                print(json.dumps({"ok": True, "dry_run": True}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
