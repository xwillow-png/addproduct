import json
import hashlib
import html
import os
import random
import re
import subprocess
import time
import urllib.parse
import uuid
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pymysql
import requests
from PIL import Image
from flask import Flask, jsonify, request, send_from_directory, session
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename


app = Flask(__name__)
app.secret_key = os.environ.get("APP_SECRET_KEY", "kanzhong-member-session-v1")
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_UPLOAD_MB", "8")) * 1024 * 1024
RAPID_OCR_ENGINE = None


def db():
    return pymysql.connect(
        host=os.environ["MYSQL_HOST"],
        port=int(os.environ.get("MYSQL_PORT", "3306")),
        user=os.environ["MYSQL_USER"],
        password=os.environ["MYSQL_PASSWORD"],
        database=os.environ["MYSQL_DATABASE"],
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def generate_member_no(cur, min_length=5):
    length = max(5, int(min_length or 5))
    while length <= 12:
      capacity = 9 * (10 ** (length - 1))
      try:
          cur.execute(
              "SELECT COUNT(*) AS total FROM member_users WHERE CHAR_LENGTH(member_no) = %s",
              (length,),
          )
          used = int((cur.fetchone() or {}).get("total") or 0)
          if used >= capacity:
              length += 1
              continue
      except Exception:
          pass
      for _ in range(800):
          candidate = str(random.randint(1, 9)) + "".join(str(random.randint(0, 9)) for _ in range(length - 1))
          cur.execute("SELECT id FROM member_users WHERE member_no = %s LIMIT 1", (candidate,))
          if not cur.fetchone():
              return candidate
      length += 1
    raise RuntimeError("无法生成唯一会员ID")


def normalize_member_numbers(cur):
    cur.execute("SELECT id, member_no, nickname FROM member_users ORDER BY id ASC")
    rows = cur.fetchall()
    for row in rows:
        user_id = int(row["id"])
        current = str(row.get("member_no") or "").strip()
        old_sequential = str(user_id).zfill(5) if user_id <= 99999 else str(user_id)
        should_reset = (not current) or (not current.isdigit()) or current.startswith("0") or current == old_sequential
        nickname = (row.get("nickname") or "").strip()
        default_nickname = (not nickname) or nickname in {f"用户昵称{current}", f"用户昵称{old_sequential}"}
        if should_reset:
            new_no = generate_member_no(cur, 5)
            new_nickname = f"用户昵称{new_no}" if default_nickname else nickname
            cur.execute(
                "UPDATE member_users SET member_no = %s, nickname = %s WHERE id = %s",
                (new_no, new_nickname, user_id),
            )
        elif not nickname:
            cur.execute(
                "UPDATE member_users SET nickname = %s WHERE id = %s",
                (f"用户昵称{current}", user_id),
            )


def normalize_duplicate_member_nicknames(cur):
    cur.execute(
        """
        SELECT nickname
        FROM member_users
        WHERE nickname IS NOT NULL AND TRIM(nickname) <> ''
        GROUP BY nickname
        HAVING COUNT(*) > 1
        """
    )
    duplicate_names = [row["nickname"] for row in cur.fetchall()]
    for nickname in duplicate_names:
        cur.execute(
            """
            SELECT id, member_no
            FROM member_users
            WHERE nickname = %s
            ORDER BY id ASC
            """,
            (nickname,),
        )
        rows = cur.fetchall()
        for row in rows[1:]:
            member_no = row.get("member_no") or fallback_member_no(row)
            cur.execute(
                "UPDATE member_users SET nickname = %s WHERE id = %s",
                (f"用户昵称{member_no}", row["id"]),
            )


def fallback_member_no(row):
    user_id = int((row or {}).get("id") or 0)
    if user_id <= 0:
        return "10000"
    return str(((user_id * 7919 + 12345) % 90000) + 10000)


def ensure_schema():
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_products (
                  product_id BIGINT NOT NULL PRIMARY KEY,
                  product_url VARCHAR(500) NOT NULL,
                  title VARCHAR(500) NOT NULL,
                  brand_name VARCHAR(120) NULL,
                  shop_name VARCHAR(200) NULL,
                  min_price DECIMAL(10,2) NULL,
                  max_price DECIMAL(10,2) NULL,
                  sales_count BIGINT NULL,
                  source VARCHAR(50) NOT NULL DEFAULT 'douyin',
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            for ddl in [
                "ALTER TABLE douyin_products ADD COLUMN category VARCHAR(100) NULL AFTER source",
                "ALTER TABLE douyin_products ADD COLUMN brand_name VARCHAR(120) NULL AFTER title",
                "ALTER TABLE douyin_products ADD COLUMN image_url TEXT NULL AFTER sales_count",
                "ALTER TABLE douyin_products ADD COLUMN resolved_url TEXT NULL AFTER product_url",
                "ALTER TABLE douyin_products ADD COLUMN created_by_user_id BIGINT NULL AFTER source",
                "ALTER TABLE douyin_products ADD COLUMN is_recommended TINYINT(1) NOT NULL DEFAULT 0 AFTER created_by_user_id",
                "ALTER TABLE douyin_products ADD COLUMN recommend_home TINYINT(1) NOT NULL DEFAULT 0 AFTER is_recommended",
                "ALTER TABLE douyin_products ADD COLUMN recommend_list TINYINT(1) NOT NULL DEFAULT 0 AFTER recommend_home",
                "ALTER TABLE douyin_products ADD COLUMN recommended_by_user_id BIGINT NULL AFTER is_recommended",
                "ALTER TABLE douyin_products ADD COLUMN recommended_at TIMESTAMP NULL AFTER recommended_by_user_id",
                "ALTER TABLE douyin_products ADD INDEX idx_products_recommended (is_recommended)",
                "ALTER TABLE douyin_products ADD INDEX idx_products_recommend_home (recommend_home)",
                "ALTER TABLE douyin_products ADD INDEX idx_products_recommend_list (recommend_list)",
            ]:
                try:
                    cur.execute(ddl)
                except Exception:
                    pass
            try:
                cur.execute(
                    """
                    UPDATE douyin_products
                    SET recommend_home = 1, recommend_list = 1
                    WHERE is_recommended = 1
                      AND COALESCE(recommend_home, 0) = 0
                      AND COALESCE(recommend_list, 0) = 0
                    """
                )
            except Exception:
                pass
            backfill_product_brands(cur)
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_invite_codes (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  code VARCHAR(80) NOT NULL UNIQUE,
                  max_uses INT NOT NULL DEFAULT 1,
                  used_count INT NOT NULL DEFAULT 0,
                  is_active TINYINT(1) NOT NULL DEFAULT 1,
                  note VARCHAR(200) NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_users (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  member_no VARCHAR(20) NULL UNIQUE,
                  username VARCHAR(80) NOT NULL UNIQUE,
                  nickname VARCHAR(80) NULL,
                  avatar_url TEXT NULL,
                  password_hash VARCHAR(255) NOT NULL,
                  invite_code VARCHAR(80) NOT NULL,
                  role VARCHAR(20) NOT NULL DEFAULT 'user',
                  level_name VARCHAR(50) NOT NULL DEFAULT '普通会员',
                  points INT NOT NULL DEFAULT 0,
                  contribution_value INT NOT NULL DEFAULT 0,
                  total_purchase_amount DECIMAL(12,2) NOT NULL DEFAULT 0,
                  status VARCHAR(20) NOT NULL DEFAULT 'active',
                  douyin_id VARCHAR(120) NULL,
                  wechat_id VARCHAR(120) NULL,
                  mobile VARCHAR(30) NULL,
                  city VARCHAR(80) NULL,
                  district VARCHAR(80) NULL,
                  shipping_address VARCHAR(255) NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  last_login_at TIMESTAMP NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_product_likes (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  user_id BIGINT NOT NULL,
                  product_id BIGINT NOT NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  UNIQUE KEY uniq_member_product_like (user_id, product_id),
                  INDEX idx_member_likes_user (user_id),
                  INDEX idx_member_likes_product (product_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_purchase_feedback (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  user_id BIGINT NOT NULL,
                  product_id BIGINT NOT NULL,
                  rating TINYINT NULL,
                  content TEXT NOT NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                  INDEX idx_member_feedback_user (user_id),
                  INDEX idx_member_feedback_product (product_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_addresses (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  user_id BIGINT NOT NULL,
                  receiver_name VARCHAR(80) NOT NULL,
                  mobile VARCHAR(20) NOT NULL,
                  province VARCHAR(80) NULL,
                  city VARCHAR(80) NOT NULL,
                  district VARCHAR(80) NOT NULL,
                  street VARCHAR(120) NULL,
                  detail_address VARCHAR(255) NOT NULL,
                  address_label VARCHAR(40) NULL,
                  latitude DECIMAL(10,7) NULL,
                  longitude DECIMAL(10,7) NULL,
                  is_default TINYINT(1) NOT NULL DEFAULT 0,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                  INDEX idx_member_addresses_user (user_id),
                  INDEX idx_member_addresses_default (user_id, is_default)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            seed_invite_code(cur)
            for ddl in [
                "ALTER TABLE member_addresses ADD COLUMN latitude DECIMAL(10,7) NULL AFTER address_label",
                "ALTER TABLE member_addresses ADD COLUMN longitude DECIMAL(10,7) NULL AFTER latitude",
            ]:
                try:
                    cur.execute(ddl)
                except Exception:
                    pass
            for ddl in [
                "ALTER TABLE member_users ADD COLUMN member_no VARCHAR(20) NULL AFTER id",
                "ALTER TABLE member_users ADD COLUMN nickname VARCHAR(80) NULL AFTER username",
                "ALTER TABLE member_users ADD COLUMN avatar_url TEXT NULL AFTER nickname",
                "ALTER TABLE member_users ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'user' AFTER invite_code",
                "ALTER TABLE member_users ADD COLUMN level_name VARCHAR(50) NOT NULL DEFAULT '普通会员' AFTER role",
                "ALTER TABLE member_users ADD COLUMN points INT NOT NULL DEFAULT 0 AFTER level_name",
                "ALTER TABLE member_users ADD COLUMN contribution_value INT NOT NULL DEFAULT 0 AFTER points",
                "ALTER TABLE member_users ADD COLUMN total_purchase_amount DECIMAL(12,2) NOT NULL DEFAULT 0 AFTER contribution_value",
                "ALTER TABLE member_users ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'active' AFTER total_purchase_amount",
                "ALTER TABLE member_users ADD COLUMN douyin_id VARCHAR(120) NULL AFTER status",
                "ALTER TABLE member_users ADD COLUMN wechat_id VARCHAR(120) NULL AFTER douyin_id",
                "ALTER TABLE member_users ADD COLUMN mobile VARCHAR(30) NULL AFTER wechat_id",
                "ALTER TABLE member_users ADD COLUMN city VARCHAR(80) NULL AFTER mobile",
                "ALTER TABLE member_users ADD COLUMN district VARCHAR(80) NULL AFTER city",
                "ALTER TABLE member_users ADD COLUMN shipping_address VARCHAR(255) NULL AFTER district",
            ]:
                try:
                    cur.execute(ddl)
                except Exception:
                    pass
            normalize_member_numbers(cur)
            normalize_duplicate_member_nicknames(cur)
            try:
                cur.execute("ALTER TABLE member_users ADD UNIQUE INDEX uniq_member_no (member_no)")
            except Exception:
                pass
            try:
                cur.execute("ALTER TABLE member_users ADD UNIQUE INDEX uniq_member_nickname (nickname)")
            except Exception:
                pass
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_orders (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  user_id BIGINT NOT NULL,
                  product_id BIGINT NULL,
                  order_no VARCHAR(120) NULL,
                  purchase_amount DECIMAL(12,2) NOT NULL DEFAULT 0,
                  purchase_platform VARCHAR(50) NOT NULL DEFAULT 'douyin',
                  purchase_time DATE NULL,
                  proof_link TEXT NULL,
                  referrer_user_id BIGINT NULL,
                  status VARCHAR(30) NOT NULL DEFAULT 'pending',
                  review_note VARCHAR(500) NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                  UNIQUE KEY uniq_member_order_no (order_no),
                  INDEX idx_member_orders_user (user_id),
                  INDEX idx_member_orders_status (status),
                  INDEX idx_member_orders_referrer (referrer_user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            for ddl in [
                "ALTER TABLE member_orders ADD COLUMN referrer_user_id BIGINT NULL AFTER proof_link",
                "ALTER TABLE member_orders ADD INDEX idx_member_orders_referrer (referrer_user_id)",
            ]:
                try:
                    cur.execute(ddl)
                except Exception:
                    pass
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS product_true_shares (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  user_id BIGINT NOT NULL,
                  product_id BIGINT NOT NULL,
                  order_id BIGINT NOT NULL,
                  feeling TEXT NOT NULL,
                  reason TEXT NOT NULL,
                  status VARCHAR(30) NOT NULL DEFAULT 'published',
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                  UNIQUE KEY uniq_true_share_order (order_id),
                  INDEX idx_true_shares_product (product_id),
                  INDEX idx_true_shares_user (user_id),
                  INDEX idx_true_shares_status (status)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS product_true_share_likes (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  share_id BIGINT NOT NULL,
                  user_id BIGINT NOT NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  UNIQUE KEY uniq_true_share_like (share_id, user_id),
                  INDEX idx_true_share_likes_share (share_id),
                  INDEX idx_true_share_likes_user (user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS product_true_share_comments (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  share_id BIGINT NOT NULL,
                  user_id BIGINT NOT NULL,
                  content TEXT NOT NULL,
                  status VARCHAR(30) NOT NULL DEFAULT 'published',
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                  INDEX idx_true_share_comments_share (share_id),
                  INDEX idx_true_share_comments_user (user_id),
                  INDEX idx_true_share_comments_status (status)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_friendships (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  user_id BIGINT NOT NULL,
                  friend_user_id BIGINT NOT NULL,
                  source VARCHAR(50) NOT NULL DEFAULT 'invite',
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  UNIQUE KEY uniq_member_friend_pair (user_id, friend_user_id),
                  INDEX idx_member_friend_user (user_id),
                  INDEX idx_member_friend_friend (friend_user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_share_visits (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  sharer_user_id BIGINT NOT NULL,
                  visitor_user_id BIGINT NULL,
                  product_id BIGINT NULL,
                  source_url VARCHAR(500) NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  INDEX idx_share_visits_sharer (sharer_user_id),
                  INDEX idx_share_visits_visitor (visitor_user_id),
                  INDEX idx_share_visits_product (product_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_referral_rewards (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  order_id BIGINT NOT NULL,
                  referrer_user_id BIGINT NOT NULL,
                  buyer_user_id BIGINT NOT NULL,
                  product_id BIGINT NULL,
                  purchase_amount DECIMAL(12,2) NOT NULL DEFAULT 0,
                  points INT NOT NULL DEFAULT 0,
                  status VARCHAR(30) NOT NULL DEFAULT 'granted',
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                  UNIQUE KEY uniq_referral_reward_order (order_id),
                  INDEX idx_referral_referrer (referrer_user_id),
                  INDEX idx_referral_buyer (buyer_user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_order_review_logs (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  order_id BIGINT NOT NULL,
                  user_id BIGINT NOT NULL,
                  admin_user_id BIGINT NOT NULL,
                  old_status VARCHAR(30) NULL,
                  new_status VARCHAR(30) NOT NULL,
                  review_note VARCHAR(500) NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  INDEX idx_order_review_order (order_id),
                  INDEX idx_order_review_user (user_id),
                  INDEX idx_order_review_admin (admin_user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS product_surveys (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  user_id BIGINT NOT NULL,
                  product_id BIGINT NOT NULL,
                  liked VARCHAR(20) NOT NULL,
                  purchased_current VARCHAR(20) NULL,
                  experience TEXT NULL,
                  preferred_product VARCHAR(500) NULL,
                  competitor_purchased VARCHAR(20) NULL,
                  competitor_proof_link TEXT NULL,
                  competitor_order_no VARCHAR(120) NULL,
                  competitor_purchase_amount DECIMAL(12,2) NULL,
                  competitor_purchase_platform VARCHAR(50) NOT NULL DEFAULT '竞争品牌购物凭证',
                  would_watch_live VARCHAR(20) NOT NULL,
                  certificate_no VARCHAR(80) NOT NULL,
                  certificate_title VARCHAR(200) NOT NULL DEFAULT '专属荣誉证书',
                  survey_version INT NOT NULL DEFAULT 1,
                  completed_count INT NOT NULL DEFAULT 1,
                  product_category VARCHAR(100) NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                  UNIQUE KEY uniq_product_survey_user_product (user_id, product_id),
                  INDEX idx_product_surveys_user (user_id),
                  INDEX idx_product_surveys_product (product_id),
                  INDEX idx_product_surveys_category (product_category)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            for ddl in [
                "ALTER TABLE product_surveys ADD COLUMN survey_version INT NOT NULL DEFAULT 1 AFTER certificate_title",
                "ALTER TABLE product_surveys ADD COLUMN completed_count INT NOT NULL DEFAULT 1 AFTER survey_version",
            ]:
                try:
                    cur.execute(ddl)
                except Exception:
                    pass
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS product_survey_progress (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  user_id BIGINT NOT NULL,
                  product_id BIGINT NOT NULL,
                  liked VARCHAR(20) NULL,
                  purchased_current VARCHAR(20) NULL,
                  purchase_proof_choice VARCHAR(20) NULL,
                  experience TEXT NULL,
                  preferred_product VARCHAR(500) NULL,
                  competitor_purchased VARCHAR(20) NULL,
                  competitor_proof_link TEXT NULL,
                  competitor_order_no VARCHAR(120) NULL,
                  competitor_purchase_amount DECIMAL(12,2) NULL,
                  would_watch_live VARCHAR(20) NULL,
                  progress_json MEDIUMTEXT NOT NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                  UNIQUE KEY uniq_survey_progress_user_product (user_id, product_id),
                  INDEX idx_survey_progress_user (user_id),
                  INDEX idx_survey_progress_product (product_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            for ddl in [
                "ALTER TABLE product_survey_progress ADD COLUMN liked VARCHAR(20) NULL AFTER product_id",
                "ALTER TABLE product_survey_progress ADD COLUMN purchased_current VARCHAR(20) NULL AFTER liked",
                "ALTER TABLE product_survey_progress ADD COLUMN purchase_proof_choice VARCHAR(20) NULL AFTER purchased_current",
                "ALTER TABLE product_survey_progress ADD COLUMN experience TEXT NULL AFTER purchase_proof_choice",
                "ALTER TABLE product_survey_progress ADD COLUMN preferred_product VARCHAR(500) NULL AFTER experience",
                "ALTER TABLE product_survey_progress ADD COLUMN competitor_purchased VARCHAR(20) NULL AFTER preferred_product",
                "ALTER TABLE product_survey_progress ADD COLUMN competitor_proof_link TEXT NULL AFTER competitor_purchased",
                "ALTER TABLE product_survey_progress ADD COLUMN competitor_order_no VARCHAR(120) NULL AFTER competitor_proof_link",
                "ALTER TABLE product_survey_progress ADD COLUMN competitor_purchase_amount DECIMAL(12,2) NULL AFTER competitor_order_no",
                "ALTER TABLE product_survey_progress ADD COLUMN would_watch_live VARCHAR(20) NULL AFTER competitor_purchase_amount",
            ]:
                try:
                    cur.execute(ddl)
                except Exception:
                    pass
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_checkins (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  user_id BIGINT NOT NULL,
                  checkin_date DATE NOT NULL,
                  checkin_type VARCHAR(50) NOT NULL DEFAULT 'daily',
                  note VARCHAR(300) NULL,
                  points INT NOT NULL DEFAULT 1,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  UNIQUE KEY uniq_member_checkin_day (user_id, checkin_date),
                  INDEX idx_member_checkins_user (user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_contribution_logs (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  user_id BIGINT NOT NULL,
                  product_id BIGINT NULL,
                  order_id BIGINT NULL,
                  points_delta INT NOT NULL,
                  source_type VARCHAR(50) NOT NULL,
                  description VARCHAR(500) NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  INDEX idx_contribution_logs_user (user_id),
                  INDEX idx_contribution_logs_product (product_id),
                  INDEX idx_contribution_logs_order (order_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS member_reward_claims (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  user_id BIGINT NOT NULL,
                  reward_month VARCHAR(7) NOT NULL,
                  amount DECIMAL(12,2) NOT NULL DEFAULT 0,
                  source_type VARCHAR(50) NOT NULL DEFAULT 'ranking',
                  status VARCHAR(30) NOT NULL DEFAULT 'pending',
                  requested_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  paid_at TIMESTAMP NULL,
                  paid_by_user_id BIGINT NULL,
                  reviewed_at TIMESTAMP NULL,
                  reviewed_by_user_id BIGINT NULL,
                  reject_reason VARCHAR(500) NULL,
                  claimed_at TIMESTAMP NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                  UNIQUE KEY uniq_member_reward_month (user_id, reward_month),
                  INDEX idx_member_reward_user (user_id),
                  INDEX idx_member_reward_month (reward_month),
                  INDEX idx_member_reward_status (status)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            for ddl in [
                "ALTER TABLE member_reward_claims MODIFY COLUMN status VARCHAR(30) NOT NULL DEFAULT 'pending'",
                "ALTER TABLE member_reward_claims MODIFY COLUMN claimed_at TIMESTAMP NULL",
                "ALTER TABLE member_reward_claims ADD COLUMN source_type VARCHAR(50) NOT NULL DEFAULT 'ranking' AFTER amount",
                "ALTER TABLE member_reward_claims ADD COLUMN requested_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP AFTER status",
                "ALTER TABLE member_reward_claims ADD COLUMN paid_at TIMESTAMP NULL AFTER requested_at",
                "ALTER TABLE member_reward_claims ADD COLUMN paid_by_user_id BIGINT NULL AFTER paid_at",
                "ALTER TABLE member_reward_claims ADD COLUMN reviewed_at TIMESTAMP NULL AFTER paid_by_user_id",
                "ALTER TABLE member_reward_claims ADD COLUMN reviewed_by_user_id BIGINT NULL AFTER reviewed_at",
                "ALTER TABLE member_reward_claims ADD COLUMN reject_reason VARCHAR(500) NULL AFTER reviewed_by_user_id",
                "ALTER TABLE member_reward_claims ADD INDEX idx_member_reward_status (status)",
            ]:
                try:
                    cur.execute(ddl)
                except Exception:
                    pass
            try:
                cur.execute(
                    """
                    UPDATE member_reward_claims
                    SET status = 'pending', claimed_at = NULL
                    WHERE status = 'claimed'
                      AND paid_at IS NULL
                      AND paid_by_user_id IS NULL
                    """
                )
            except Exception:
                pass
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS justoneapi_usage_logs (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  endpoint VARCHAR(200) NOT NULL,
                  business_code VARCHAR(20) NULL,
                  billed TINYINT(1) NOT NULL DEFAULT 0,
                  cost DECIMAL(10,2) NOT NULL DEFAULT 0,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  INDEX idx_justoneapi_usage_created (created_at),
                  INDEX idx_justoneapi_usage_endpoint (endpoint)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_comments (
                  comment_id BIGINT NOT NULL PRIMARY KEY,
                  product_id BIGINT NOT NULL,
                  comment_time VARCHAR(40) NULL,
                  rank_score DECIMAL(5,2) NULL,
                  rank_product DECIMAL(5,2) NULL,
                  sku VARCHAR(500) NULL,
                  price DECIMAL(10,2) NULL,
                  user_name VARCHAR(120) NULL,
                  content TEXT NOT NULL,
                  likes INT NOT NULL DEFAULT 0,
                  source_page INT NULL,
                  source_type VARCHAR(40) NOT NULL DEFAULT 'api',
                  created_by_user_id BIGINT NULL,
                  source_upload_id BIGINT NULL,
                  review_status VARCHAR(20) NOT NULL DEFAULT 'approved',
                  content_hash CHAR(64) NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  UNIQUE KEY uniq_product_comment_hash (product_id, content_hash),
                  INDEX idx_douyin_comments_product (product_id),
                  INDEX idx_douyin_comments_creator (created_by_user_id),
                  INDEX idx_douyin_comments_source_upload (source_upload_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            for ddl in [
                "ALTER TABLE douyin_comments ADD COLUMN source_type VARCHAR(40) NOT NULL DEFAULT 'api' AFTER source_page",
                "ALTER TABLE douyin_comments ADD COLUMN created_by_user_id BIGINT NULL AFTER source_type",
                "ALTER TABLE douyin_comments ADD COLUMN source_upload_id BIGINT NULL AFTER created_by_user_id",
                "ALTER TABLE douyin_comments ADD COLUMN review_status VARCHAR(20) NOT NULL DEFAULT 'approved' AFTER source_upload_id",
                "ALTER TABLE douyin_comments ADD COLUMN content_hash CHAR(64) NULL AFTER created_by_user_id",
                "ALTER TABLE douyin_comments ADD INDEX idx_douyin_comments_review (review_status)",
                "ALTER TABLE douyin_comments ADD UNIQUE KEY uniq_product_comment_hash (product_id, content_hash)",
                "ALTER TABLE douyin_comments ADD INDEX idx_douyin_comments_creator (created_by_user_id)",
                "ALTER TABLE douyin_comments ADD INDEX idx_douyin_comments_source_upload (source_upload_id)",
            ]:
                try:
                    cur.execute(ddl)
                except Exception:
                    pass
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS comment_screenshot_uploads (
                  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                  product_id BIGINT NOT NULL,
                  uploaded_by_user_id BIGINT NOT NULL,
                  file_path VARCHAR(500) NOT NULL,
                  file_url VARCHAR(500) NOT NULL,
                  note VARCHAR(500) NULL,
                  status VARCHAR(30) NOT NULL DEFAULT 'pending',
                  recognized_by_user_id BIGINT NULL,
                  recognized_count INT NOT NULL DEFAULT 0,
                  duplicate_count INT NOT NULL DEFAULT 0,
                  contribution_points INT NOT NULL DEFAULT 0,
                  ocr_status VARCHAR(30) NOT NULL DEFAULT 'pending',
                  ocr_engine VARCHAR(50) NULL,
                  ocr_text MEDIUMTEXT NULL,
                  ocr_error VARCHAR(1000) NULL,
                  ocr_at TIMESTAMP NULL,
                  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  recognized_at TIMESTAMP NULL,
                  INDEX idx_comment_upload_product (product_id),
                  INDEX idx_comment_upload_user (uploaded_by_user_id),
                  INDEX idx_comment_upload_status (status),
                  INDEX idx_comment_upload_ocr_status (ocr_status)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            for ddl in [
                "ALTER TABLE comment_screenshot_uploads ADD COLUMN ocr_status VARCHAR(30) NOT NULL DEFAULT 'pending' AFTER contribution_points",
                "ALTER TABLE comment_screenshot_uploads ADD COLUMN ocr_engine VARCHAR(50) NULL AFTER ocr_status",
                "ALTER TABLE comment_screenshot_uploads ADD COLUMN ocr_text MEDIUMTEXT NULL AFTER ocr_engine",
                "ALTER TABLE comment_screenshot_uploads ADD COLUMN ocr_error VARCHAR(1000) NULL AFTER ocr_text",
                "ALTER TABLE comment_screenshot_uploads ADD COLUMN ocr_at TIMESTAMP NULL AFTER ocr_error",
                "ALTER TABLE comment_screenshot_uploads ADD INDEX idx_comment_upload_ocr_status (ocr_status)",
            ]:
                try:
                    cur.execute(ddl)
                except Exception:
                    pass
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS comment_import_progress (
                  product_id BIGINT NOT NULL PRIMARY KEY,
                  next_page INT NOT NULL DEFAULT 1,
                  total_api_calls INT NOT NULL DEFAULT 0,
                  total_scanned INT NOT NULL DEFAULT 0,
                  total_inserted INT NOT NULL DEFAULT 0,
                  total_duplicates INT NOT NULL DEFAULT 0,
                  last_started_by_user_id BIGINT NULL,
                  last_started_at TIMESTAMP NULL,
                  last_finished_at TIMESTAMP NULL,
                  last_status VARCHAR(30) NOT NULL DEFAULT 'idle',
                  last_message VARCHAR(500) NULL,
                  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            seed_admin_users(cur)


def stringify_ids(row):
    for key in ("product_id", "comment_id", "source_upload_id"):
        if key in row and row[key] is not None:
            row[key] = str(row[key])
    return row


def screenshot_preview_url_from_file_url(file_url):
    if not file_url:
        return ""
    filename = Path(str(file_url).split("?", 1)[0]).name
    if not filename:
        return ""
    return f"/api/comment-screenshot-preview?file={urllib.parse.quote(filename)}"


def seed_invite_code(cur):
    code = os.environ.get("DEFAULT_INVITE_CODE", "KANZHONG2026").strip()
    if not code:
        return
    cur.execute(
        """
        INSERT INTO member_invite_codes (code, max_uses, note)
        VALUES (%s, %s, %s)
        ON DUPLICATE KEY UPDATE code = code
        """,
        (code, int(os.environ.get("DEFAULT_INVITE_MAX_USES", "1000")), "初始邀请码"),
    )


def seed_admin_users(cur):
    admins = [name.strip() for name in os.environ.get("ADMIN_USERNAMES", "xwillow").split(",") if name.strip()]
    for username in admins:
        cur.execute("UPDATE member_users SET role = 'admin' WHERE username = %s", (username,))


def public_user(row):
    if not row:
        return None
    member_no = row.get("member_no") or fallback_member_no(row)
    nickname = row.get("nickname") or f"用户昵称{member_no}"
    return {
        "id": str(row["id"]),
        "member_no": member_no,
        "username": row["username"],
        "nickname": nickname,
        "display_name": nickname,
        "avatar_url": row.get("avatar_url") or "",
        "role": row.get("role") or "user",
        "level_name": row.get("level_name") or "普通会员",
        "points": row.get("points") or 0,
        "contribution_value": row.get("contribution_value") or 0,
        "total_purchase_amount": str(row.get("total_purchase_amount") or "0.00"),
        "status": row.get("status") or "active",
        "douyin_id": row.get("douyin_id") or "",
        "wechat_id": row.get("wechat_id") or "",
        "mobile": row.get("mobile") or "",
        "city": row.get("city") or "",
        "district": row.get("district") or "",
        "shipping_address": row.get("shipping_address") or "",
        "created_at": row.get("created_at"),
        "last_login_at": row.get("last_login_at"),
    }


def current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, member_no, username, nickname, avatar_url, role, level_name, points, contribution_value,
                       total_purchase_amount, status, douyin_id, wechat_id, mobile, city, district, shipping_address,
                       created_at, last_login_at
                FROM member_users WHERE id = %s
                """,
                (user_id,),
            )
            return cur.fetchone()


def require_user():
    user = current_user()
    if not user:
        return None, (jsonify({"ok": False, "message": "请先登录会员。"}), 401)
    return user, None


def require_admin():
    user, error = require_user()
    if error:
        return None, error
    if (user.get("role") or "user") != "admin":
        return None, (jsonify({"ok": False, "message": "只有管理员可以操作。"}), 403)
    return user, None


def month_range(month_text=None):
    raw = str(month_text or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}", raw):
        start = datetime.strptime(raw, "%Y-%m")
    else:
        today = date.today()
        start = datetime(today.year, today.month, 1)
    if start.month == 12:
        end = datetime(start.year + 1, 1, 1)
    else:
        end = datetime(start.year, start.month + 1, 1)
    return start, end, start.strftime("%Y-%m")


MONTHLY_REWARD_CAP = Decimal("50000.00")


def monthly_reward_cap_stats(cur, month_text=None):
    start, end, month_key = month_range(month_text)
    cur.execute(
        """
        SELECT COALESCE(SUM(purchase_amount * 0.05), 0) AS pool
        FROM member_orders
        WHERE status = 'certified'
          AND created_at >= %s AND created_at < %s
        """,
        (start, end),
    )
    global_pool = Decimal(str(cur.fetchone()["pool"] or "0"))
    cur.execute(
        """
        SELECT COALESCE(SUM(purchase_amount * 0.05), 0) AS pool
        FROM member_orders
        WHERE COALESCE(status, '') NOT IN ('failed', 'rejected')
          AND created_at >= %s AND created_at < %s
        """,
        (start, end),
    )
    true_share_pool = Decimal(str(cur.fetchone()["pool"] or "0"))
    raw_total = global_pool + true_share_pool
    scale = Decimal("1")
    if raw_total > MONTHLY_REWARD_CAP and raw_total > 0:
        scale = MONTHLY_REWARD_CAP / raw_total
    return {
        "month": month_key,
        "global_pool": global_pool,
        "true_share_pool": true_share_pool,
        "raw_total": raw_total,
        "cap": MONTHLY_REWARD_CAP,
        "scale": scale,
    }


def capped_reward_amount(amount, cap_stats):
    value = Decimal(str(amount or "0"))
    return (value * cap_stats["scale"]).quantize(Decimal("0.01"))


def bonus_month_stats(cur, month_text=None, user_id=None, limit=1000):
    start, end, month_key = month_range(month_text)
    cur.execute(
        """
        SELECT COALESCE(SUM(purchase_amount * 0.05), 0) AS pool
        FROM member_orders
        WHERE status = 'certified'
          AND created_at >= %s AND created_at < %s
        """,
        (start, end),
    )
    raw_pool = Decimal(str(cur.fetchone()["pool"] or "0"))
    cap_stats = monthly_reward_cap_stats(cur, month_text)
    pool = capped_reward_amount(raw_pool, cap_stats)
    cur.execute(
        """
        SELECT u.id,
               COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no)) AS display_name,
               u.username, u.member_no, u.avatar_url, u.level_name, u.total_purchase_amount,
               COALESCE(SUM(l.points_delta), 0) AS contribution_value
        FROM member_users u
        LEFT JOIN member_contribution_logs l
          ON l.user_id = u.id
         AND l.created_at >= %s AND l.created_at < %s
        WHERE u.status = 'active'
        GROUP BY u.id, u.nickname, u.username, u.member_no, u.avatar_url, u.level_name, u.total_purchase_amount, u.created_at
        HAVING contribution_value > 0
        ORDER BY contribution_value DESC, u.total_purchase_amount DESC, u.created_at ASC
        LIMIT %s
        """,
        (start, end, int(limit)),
    )
    rows = cur.fetchall()
    total_contribution = sum(max(int(row.get("contribution_value") or 0), 0) for row in rows)
    pool_decimal = Decimal(str(pool or "0"))
    current_user_stats = {
        "rank_no": None,
        "contribution_value": 0,
        "estimated_bonus": "0.00",
        "ai_share_ratio": "0.00",
    }
    for index, row in enumerate(rows, start=1):
        contribution = max(int(row.get("contribution_value") or 0), 0)
        if total_contribution > 0 and contribution > 0:
            share_ratio = (Decimal(contribution) / Decimal(total_contribution)) * Decimal("100")
            estimated_bonus = pool_decimal * Decimal(contribution) / Decimal(total_contribution)
        else:
            share_ratio = Decimal("0")
            estimated_bonus = Decimal("0")
        row["id"] = str(row["id"])
        row["rank"] = index
        row["contribution_value"] = contribution
        row["total_purchase_amount"] = str(row.get("total_purchase_amount") or "0.00")
        row["ai_share_ratio"] = f"{share_ratio.quantize(Decimal('0.01'))}"
        row["estimated_bonus"] = f"{estimated_bonus.quantize(Decimal('0.01'))}"
        if user_id is not None and str(row["id"]) == str(user_id):
            current_user_stats = {
                "rank_no": index,
                "contribution_value": contribution,
                "estimated_bonus": row["estimated_bonus"],
                "ai_share_ratio": row["ai_share_ratio"],
            }
    if user_id is not None and current_user_stats["rank_no"] is None:
        cur.execute(
            """
            SELECT COALESCE(SUM(points_delta), 0) AS contribution_value
            FROM member_contribution_logs
            WHERE user_id = %s AND created_at >= %s AND created_at < %s
            """,
            (user_id, start, end),
        )
        current_user_stats["contribution_value"] = max(int(cur.fetchone()["contribution_value"] or 0), 0)
    return {
        "month": month_key,
        "bonus_pool": str(pool or "0.00"),
        "raw_bonus_pool": str(raw_pool.quantize(Decimal("0.01"))),
        "monthly_reward_cap": str(cap_stats["cap"].quantize(Decimal("0.01"))),
        "monthly_reward_raw_total": str(cap_stats["raw_total"].quantize(Decimal("0.01"))),
        "monthly_reward_scale": str(cap_stats["scale"].quantize(Decimal("0.0001"))),
        "ranking_limit": int(limit),
        "total_contribution": total_contribution,
        "ranking": rows,
        "current_user": current_user_stats,
    }


def member_reward_records(cur, user_id, current_month=None):
    _, _, active_month = month_range(current_month)
    cur.execute(
        """
        SELECT DISTINCT DATE_FORMAT(created_at, '%%Y-%%m') AS reward_month
        FROM member_contribution_logs
        WHERE user_id = %s
        UNION
        SELECT DISTINCT reward_month
        FROM member_reward_claims
        WHERE user_id = %s
        """,
        (user_id, user_id),
    )
    months = {row["reward_month"] for row in cur.fetchall() if row.get("reward_month")}
    months.add(active_month)
    cur.execute(
        """
        SELECT reward_month, amount, source_type, status, requested_at, paid_at, claimed_at, reject_reason
        FROM member_reward_claims
        WHERE user_id = %s
        """,
        (user_id,),
    )
    claims = {row["reward_month"]: row for row in cur.fetchall()}
    records = []
    total_claimed = Decimal("0")
    for month in sorted(months, reverse=True):
        stats = bonus_month_stats(cur, month, user_id=user_id, limit=1000)
        user_stats = stats["current_user"]
        claim = claims.get(month)
        amount = Decimal(str(claim.get("amount") if claim else user_stats["estimated_bonus"] or "0"))
        status = claim.get("status") if claim else "unclaimed"
        is_paid = status in {"paid", "claimed"}
        requested_at = claim.get("requested_at") if claim else None
        paid_at = (claim.get("paid_at") or claim.get("claimed_at")) if claim else None
        if requested_at and hasattr(requested_at, "strftime"):
            requested_at = requested_at.strftime("%Y-%m-%d %H:%M:%S")
        if paid_at and hasattr(paid_at, "strftime"):
            paid_at = paid_at.strftime("%Y-%m-%d %H:%M:%S")
        if is_paid:
            total_claimed += amount
        records.append(
            {
                "month": month,
                "month_label": f"{int(month[:4])}年{int(month[5:7])}月",
                "amount": f"{amount.quantize(Decimal('0.01'))}",
                "estimated_bonus": user_stats["estimated_bonus"],
                "contribution_value": user_stats["contribution_value"],
                "rank_no": user_stats["rank_no"],
                "ai_share_ratio": user_stats["ai_share_ratio"],
                "bonus_pool": stats["bonus_pool"],
                "source_type": claim.get("source_type") if claim else "ranking",
                "status": "paid" if is_paid else status,
                "requested_at": requested_at,
                "paid_at": paid_at,
                "claimed_at": paid_at,
                "reject_reason": claim.get("reject_reason") if claim else None,
            }
        )
    return records, f"{total_claimed.quantize(Decimal('0.01'))}"


def stringify_many(rows):
    return [stringify_ids(row) for row in rows]


def stringify_row(row):
    return stringify_ids(row) if row else None


JUSTONEAPI_BASE_URL = os.environ.get("JUSTONEAPI_BASE_URL", "https://api.justoneapi.com").rstrip("/")
JUSTONEAPI_COMMENT_ENDPOINT = "/api/douyin-ec/get-item-comments/v1"
JUSTONEAPI_COMMENT_COST = Decimal(os.environ.get("JUSTONEAPI_COMMENT_COST", "0.10"))
PRODUCT_SURVEY_VERSION = int(os.environ.get("PRODUCT_SURVEY_VERSION", "1"))
UPLOAD_ROOT = Path(os.environ.get("UPLOAD_ROOT", "/var/www/kanzhong-douyin/uploads/comment-screenshots"))
ORDER_PROOF_ROOT = Path(os.environ.get("ORDER_PROOF_ROOT", "/var/www/kanzhong-douyin/uploads/order-proofs"))
AVATAR_UPLOAD_ROOT = Path(os.environ.get("AVATAR_UPLOAD_ROOT", "/var/www/kanzhong-douyin/uploads/member-avatars"))
PRODUCT_IMAGE_ROOT = Path(os.environ.get("PRODUCT_IMAGE_ROOT", "/var/www/kanzhong-douyin/uploads/product-images"))


def justoneapi_token():
    return (os.environ.get("JUSTONEAPI_TOKEN") or os.environ.get("JUSTONE_API_TOKEN") or "").strip()


def justoneapi_get(path, params=None):
    token = justoneapi_token()
    if not token:
        return {"ok": False, "message": "Just One API token 未配置。"}
    query = dict(params or {})
    query["token"] = token
    try:
        resp = requests.get(
            f"{JUSTONEAPI_BASE_URL}{path}",
            params=query,
            timeout=int(os.environ.get("JUSTONEAPI_TIMEOUT", "60")),
        )
        resp.raise_for_status()
        data = resp.json()
        return {"ok": True, "response": data}
    except Exception as exc:
        return {"ok": False, "message": str(exc)}


def first_number(value):
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"-?\d+(?:\.\d+)?", stripped):
            return stripped
    return None


def find_value_by_keys(value, key_words):
    if isinstance(value, dict):
        for key, item in value.items():
            key_lower = str(key).lower()
            if any(word in key_lower for word in key_words):
                number = first_number(item)
                if number is not None:
                    return number
        for item in value.values():
            found = find_value_by_keys(item, key_words)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = find_value_by_keys(item, key_words)
            if found is not None:
                return found
    return None


def collect_justoneapi_usage_items(value, items=None, inherited_date=""):
    if items is None:
        items = []
    if isinstance(value, dict):
        date_text = inherited_date
        count_value = None
        endpoint_text = ""
        for key, item in value.items():
            key_lower = str(key).lower()
            if any(word in key_lower for word in ("date", "day", "time", "record")) and isinstance(item, str):
                date_text = item
            if any(word in key_lower for word in ("count", "times", "request", "call", "num", "usage")):
                number = first_number(item)
                if number is not None:
                    count_value = int(float(number))
            if any(word in key_lower for word in ("endpoint", "api", "path", "url", "name")) and isinstance(item, str):
                endpoint_text = item
        if date_text or count_value is not None:
            items.append({"date": date_text, "count": count_value, "endpoint": endpoint_text})
        for item in value.values():
            collect_justoneapi_usage_items(item, items, date_text)
    elif isinstance(value, list):
        for item in value:
            collect_justoneapi_usage_items(item, items, inherited_date)
    return items


def summarize_justoneapi_record(record_response):
    today = date.today().isoformat()
    items = collect_justoneapi_usage_items(record_response)
    today_count = 0
    monthly_comment_count = 0
    matched_items = []
    for item in items:
        endpoint = item.get("endpoint") or ""
        if item.get("date") and today in item["date"]:
            count = item.get("count") or 0
            today_count += count
            matched_items.append(item)
        if item.get("date") and item.get("date").startswith(today[:7]) and JUSTONEAPI_COMMENT_ENDPOINT in endpoint:
            monthly_comment_count += item.get("count") or 0
            matched_items.append(item)
    return {"today_count": today_count, "monthly_comment_count": monthly_comment_count, "matched_items": matched_items[:20]}


def log_justoneapi_usage(endpoint, business_code, billed=False, cost=None):
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO justoneapi_usage_logs (endpoint, business_code, billed, cost)
                VALUES (%s, %s, %s, %s)
                """,
                (endpoint, str(business_code or ""), 1 if billed else 0, cost or 0),
            )


def comment_hash(product_id, content, user_name="", comment_time=""):
    raw = "|".join(
        [
            str(product_id),
            re.sub(r"\s+", " ", content or "").strip(),
            re.sub(r"\s+", " ", user_name or "").strip(),
            re.sub(r"\s+", " ", comment_time or "").strip(),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def comment_list_from_response(data):
    if data is None:
        return []
    if isinstance(data, dict):
        for key in ("Comments", "comments", "comment_list", "list", "items"):
            value = data.get(key)
            if isinstance(value, list):
                return value
    if isinstance(data, list):
        return data
    return []


def normalize_comment(raw, product_id, source_page=None, source_type="api", created_by_user_id=None):
    content = (raw.get("Content") or raw.get("content") or raw.get("OrigContent") or raw.get("text") or "").strip()
    if not content:
        return None
    comment_id = raw.get("Id") or raw.get("id") or raw.get("comment_id")
    if not comment_id:
        comment_id = int(hashlib.sha1(f"{product_id}|{content}|{time.time_ns()}".encode("utf-8")).hexdigest()[:15], 16)
    rank_score = raw.get("Rank") or raw.get("rank") or raw.get("score") or raw.get("rank_score")
    rank_product = raw.get("RankProduct") or raw.get("rankProduct") or raw.get("rank_product") or rank_score
    order_snapshot = raw.get("OrderSnapshot") if isinstance(raw.get("OrderSnapshot"), dict) else {}
    price = raw.get("price")
    if price in (None, ""):
        price = order_snapshot.get("order_sku_price")
    try:
        price = Decimal(str(price)) / Decimal("100") if price not in (None, "") and Decimal(str(price)) > 100 else price
    except Exception:
        price = None
    user_name = raw.get("UserName") or raw.get("userName") or raw.get("user_name") or ""
    comment_time = raw.get("CommentTime") or raw.get("commentTime") or raw.get("comment_time") or ""
    source_type_value = source_type
    hash_time = "" if source_type_value in ("screenshot", "screenshot_ocr") else comment_time
    return {
        "comment_id": int(comment_id),
        "product_id": int(product_id),
        "comment_time": comment_time,
        "rank_score": rank_score,
        "rank_product": rank_product,
        "sku": raw.get("Sku") or raw.get("sku") or "",
        "price": price,
        "user_name": user_name,
        "content": content[:5000],
        "likes": raw.get("Likes") or raw.get("likes") or 0,
        "source_page": source_page,
        "source_type": source_type_value,
        "created_by_user_id": created_by_user_id,
        "source_upload_id": raw.get("source_upload_id"),
        "review_status": raw.get("review_status") or "approved",
        "content_hash": comment_hash(product_id, content, user_name, hash_time),
    }


def insert_comments(cur, comments):
    inserted = 0
    duplicates = 0
    for row in comments:
        cur.execute(
            """
            INSERT IGNORE INTO douyin_comments
              (comment_id, product_id, comment_time, rank_score, rank_product, sku, price,
               user_name, content, likes, source_page, source_type, created_by_user_id, source_upload_id, review_status, content_hash)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                row["comment_id"],
                row["product_id"],
                row["comment_time"],
                row["rank_score"],
                row["rank_product"],
                row["sku"],
                row["price"],
                row["user_name"],
                row["content"],
                row["likes"],
                row["source_page"],
                row["source_type"],
                row["created_by_user_id"],
                row.get("source_upload_id"),
                row.get("review_status") or "approved",
                row["content_hash"],
            ),
        )
        if cur.rowcount:
            inserted += 1
        else:
            duplicates += 1
    return inserted, duplicates


def contribution_for_comments(inserted, duplicates):
    quality_bonus = min(20, inserted // 10)
    duplicate_penalty = min(10, duplicates // 10)
    return max(0, inserted + quality_bonus - duplicate_penalty)


def rapidocr_screenshot_text(path):
    global RAPID_OCR_ENGINE
    try:
        if RAPID_OCR_ENGINE is None:
            from rapidocr_onnxruntime import RapidOCR

            RAPID_OCR_ENGINE = RapidOCR()
        result, _ = RAPID_OCR_ENGINE(str(path))
    except Exception as exc:
        return "", "rapidocr_onnxruntime", str(exc)[:1000]
    rows = []
    for item in result or []:
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            continue
        box, text, score = item[0], str(item[1] or "").strip(), item[2]
        try:
            score = float(score)
        except Exception:
            score = 0
        if not text or score < float(os.environ.get("RAPIDOCR_MIN_SCORE", "0.55")):
            continue
        try:
            y = min(point[1] for point in box)
            x = min(point[0] for point in box)
        except Exception:
            y, x = 0, 0
        rows.append((y, x, text))
    rows.sort(key=lambda row: (round(row[0] / 14), row[1]))
    return "\n".join(text for _, _, text in rows).strip(), "rapidocr_onnxruntime", ""


def tesseract_screenshot_text(path):
    langs = os.environ.get("TESSERACT_LANGS", "chi_sim+eng")
    cmd = ["tesseract", str(path), "stdout", "-l", langs, "--psm", "6"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    except FileNotFoundError:
        return "", "tesseract", "OCR 引擎未安装。"
    except subprocess.TimeoutExpired:
        return "", "tesseract", "OCR 识别超时，请管理员手动处理。"
    text = (result.stdout or "").strip()
    error = (result.stderr or "").strip()
    if result.returncode != 0:
        return "", "tesseract", error[:1000] or "OCR 识别失败。"
    return text, "tesseract", ""


def ocr_screenshot_text(path):
    preferred = os.environ.get("OCR_ENGINE", "rapidocr").lower()
    if preferred != "tesseract":
        text, engine, error = rapidocr_screenshot_text(path)
        if text and not error:
            return text, engine, ""
        fallback_text, fallback_engine, fallback_error = tesseract_screenshot_text(path)
        if fallback_text and not fallback_error:
            return fallback_text, f"{fallback_engine}_fallback", ""
        return text or fallback_text, engine, error or fallback_error
    return tesseract_screenshot_text(path)


def extract_order_no_from_text(text):
    raw = re.sub(r"\s+", "", text or "")
    if not raw:
        return ""
    patterns = [
        r"(?:订单编号|订单号|订单号码|订单ID|订单Id|订单id|交易单号|交易订单号|京东订单号|淘宝订单号|抖音订单号)[:：#号]*([A-Za-z0-9-]{8,40})",
        r"(?:订单|交易)[:：#号]*([0-9]{10,30})",
    ]
    for pattern in patterns:
        match = re.search(pattern, raw, re.I)
        if match:
            candidate = match.group(1).strip("-")
            if candidate and not re.fullmatch(r"1[3-9]\d{9}", candidate):
                return candidate[:120]
    for candidate in re.findall(r"(?<!\d)([0-9]{12,30})(?!\d)", raw):
        if not re.fullmatch(r"1[3-9]\d{9}", candidate):
            return candidate[:120]
    return ""


def extract_paid_amount_from_text(text):
    compact = re.sub(r"\s+", "", text or "")
    if not compact:
        return None
    patterns = [
        r"(?:实付款|实际付款|实付|实际支付|支付金额|付款金额|需付款|订单金额|合计)[:：¥￥]*([0-9]+(?:\.[0-9]{1,2})?)",
        r"(?:¥|￥)([0-9]+(?:\.[0-9]{1,2})?)(?:实付款|实际付款|实付|已支付|支付成功)?",
    ]
    for pattern in patterns:
        match = re.search(pattern, compact)
        if match:
            try:
                amount = Decimal(match.group(1))
                if amount > 0:
                    return amount.quantize(Decimal("0.01"))
            except Exception:
                pass
    return None


def purchase_contribution_points(amount):
    try:
        value = Decimal(str(amount or "0"))
    except Exception:
        value = Decimal("0")
    return max(int(value / Decimal("10")), 0)


def referral_contribution_points(amount):
    try:
        value = Decimal(str(amount or "0"))
    except Exception:
        value = Decimal("0")
    return max(int(value * Decimal("0.10")), 0)


def add_contribution_log(cur, user_id, points_delta, source_type, description="", product_id=None, order_id=None):
    if not points_delta:
        return
    cur.execute(
        """
        INSERT INTO member_contribution_logs
          (user_id, product_id, order_id, points_delta, source_type, description)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            int(user_id),
            int(product_id) if product_id else None,
            int(order_id) if order_id else None,
            int(points_delta),
            source_type,
            (description or "")[:500],
        ),
    )


def resolve_referrer_user_id(cur, buyer_user_id, referrer_member_no):
    member_no = re.sub(r"\D+", "", str(referrer_member_no or ""))
    if not member_no:
        return None
    cur.execute("SELECT id FROM member_users WHERE member_no = %s", (member_no,))
    referrer = cur.fetchone()
    if not referrer or int(referrer["id"]) == int(buyer_user_id):
        return None
    cur.execute(
        """
        SELECT id FROM member_friendships
        WHERE user_id = %s AND friend_user_id = %s
        LIMIT 1
        """,
        (buyer_user_id, referrer["id"]),
    )
    if not cur.fetchone():
        return None
    return int(referrer["id"])


def product_match_from_text(text, product):
    compact_text = re.sub(r"\s+", "", text or "").lower()
    title = (product or {}).get("title") or ""
    brand = (product or {}).get("brand_name") or ""
    category = (product or {}).get("category") or ""
    matched = []
    for value in (brand, category):
        token = re.sub(r"\s+", "", value or "").lower()
        if len(token) >= 2 and token in compact_text:
            matched.append(value)
    title_tokens = [
        token for token in re.split(r"[^0-9A-Za-z\u4e00-\u9fa5]+", title)
        if len(token) >= 3 and token not in {"一次性", "加大", "加厚", "家庭装", "经典", "国货"}
    ]
    for token in title_tokens:
        if token.lower() in compact_text:
            matched.append(token)
    long_title = re.sub(r"\s+", "", title).lower()
    if len(long_title) >= 8:
        for size in (8, 6):
            for idx in range(0, max(len(long_title) - size + 1, 0), size):
                token = long_title[idx:idx + size]
                if token and token in compact_text:
                    matched.append(token)
                    break
            if matched:
                break
    unique = []
    for item in matched:
        if item and item not in unique:
            unique.append(item)
    return bool(unique), unique[:5]


def clean_ocr_line(line):
    return re.sub(r"\s+", " ", line or "").strip(" ·|:：-—_[]【】")


def is_ocr_noise_line(line):
    text = clean_ocr_line(line)
    if not text:
        return True
    exact_noise = {
        "微信", "评价", "（评价", "选款式", "回头客", "有用", "立即购买", "加入购物车",
        "抖音商城App专享", "正", "FIYG", "分享", "客服", "店铺", "购物车",
    }
    if text in exact_noise:
        return True
    noise_patterns = [
        r"^\d{1,2}:\d{2}$",
        r"^\d+\s*(年前|个月前|天前|小时前|分钟前)$",
        r"^(浏览|浏览量|阅读)\d*$",
        r"^¥?\d+(\.\d+)?$",
        r"^专享价¥?\d+(\.\d+)?$",
        r"^[A-Za-z0-9*·_]{2,8}$",
        r"^[\d\s.,:：/+-]+$",
    ]
    if any(re.search(pattern, text) for pattern in noise_patterns):
        return True
    ui_words = ("商品详情", "查看全部", "写评价", "综合", "有图", "查看更多", "展开", "上传", "截图")
    return any(word in text for word in ui_words) and len(text) < 20


def is_merchant_reply_line(line):
    text = clean_ocr_line(line)
    return text.startswith("商家回复") or text.startswith("卖家回复") or text.startswith("店家回复")


def looks_like_sku_or_rating_line(line):
    text = clean_ocr_line(line)
    if len(text) > 60:
        return False
    if len(text) >= 18 and re.search(r"[，。！？、；]", text):
        return False
    if "：" in text and len(text) >= 14:
        return False
    return bool(
        re.search(r"(非常差|差评|包装|规格|款式|颜色|尺寸|套餐|便携装|星|好评|中评|差)", text)
        and not is_merchant_reply_line(text)
    )


def looks_like_review_text(line):
    text = clean_ocr_line(line)
    if is_ocr_noise_line(text) or is_merchant_reply_line(text):
        return False
    if len(text) < 8 or len(text) > 260:
        return False
    if sum(ch.isdigit() for ch in text) >= max(6, len(text) * 0.55):
        return False
    review_words = (
        "味道", "难闻", "掉毛", "包装", "质量", "不好", "不推荐", "退货", "红疹",
        "过敏", "舒服", "柔软", "厚", "薄", "小", "大", "划算", "便宜", "贵",
        "物流", "快递", "破", "脏", "好用", "不好用", "满意", "失望", "回购",
        "用着", "擦", "洗脸", "纸", "巾", "脸", "客服", "收到",
    )
    punctuation_score = bool(re.search(r"[，。！？、；：]", text))
    return punctuation_score or any(word in text for word in review_words) or len(text) >= 18


def infer_ocr_review_rank(content):
    text = clean_ocr_line(content)
    if not text:
        return 3
    strong_negative = (
        "过敏", "红疹", "起疹", "烂脸", "刺痛", "难闻", "很臭", "臭味", "退货",
        "不推荐", "别买", "踩雷", "太差", "非常差", "垃圾", "破损", "发霉",
        "掉毛严重", "质量差", "欺骗", "假货",
    )
    negative = (
        "不好", "不舒服", "很不舒服", "不满意", "失望", "掉毛", "太薄", "太小", "粗糙",
        "不好用", "包装开了", "包装破", "包装已经全部开", "快递时包装", "漏", "脏", "有味", "不值", "一般般",
        "不划算", "不厚", "差评",
    )
    mild_negative = ("一般", "还行", "凑合", "普通", "没有想象", "勉强")
    strong_positive = (
        "非常好", "很好用", "特别好", "超好", "很满意", "非常满意", "强烈推荐",
        "还会回购", "无限回购", "复购", "性价比超高", "物美价廉",
    )
    positive = (
        "好用", "满意", "柔软", "舒服", "厚实", "划算", "便宜", "物流快",
        "吸水", "质量好", "不错", "推荐", "干净", "结实", "性价比高",
    )
    score = 3
    for word in strong_negative:
        if word in text:
            score -= 2
    for word in negative:
        if word in text:
            score -= 1
    for word in mild_negative:
        if word in text:
            score -= 0.5
    for word in strong_positive:
        if word in text:
            score += 2
    for word in positive:
        if word in text:
            score += 1
    if re.search(r"(差|坏|臭|难闻|退|红疹|过敏).{0,8}(差|坏|臭|难闻|退|红疹|过敏)", text):
        score -= 1
    if re.search(r"(好|满意|舒服|柔软|厚实).{0,8}(好|满意|舒服|柔软|厚实)", text):
        score += 1
    return max(1, min(5, int(round(score))))


def ocr_comment_user_name(uploader_name):
    name = re.sub(r"\s+", " ", uploader_name or "").strip()
    return f"{name} 截图自动识别" if name else "截图自动识别"


def member_username(cur, user_id):
    cur.execute(
        """
        SELECT id, member_no, nickname
        FROM member_users
        WHERE id = %s
        """,
        (user_id,),
    )
    row = cur.fetchone()
    if not row:
        return ""
    member_no = row.get("member_no") or fallback_member_no(row)
    return row.get("nickname") or f"用户昵称{member_no}"


def mask_order_no(order_no):
    text = re.sub(r"\s+", "", str(order_no or ""))
    if not text:
        return "-"
    if len(text) <= 8:
        return text[:2] + "****" + text[-2:]
    return text[:4] + "****" + text[-4:]


def comments_from_ocr_text(text, product_id, user_id, uploader_name="", upload_id=None):
    candidates = []
    current = []
    after_sku = False
    skipping_reply = False
    comment_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    comment_user_name = ocr_comment_user_name(uploader_name)

    def flush_current():
        nonlocal current
        content = clean_ocr_line("".join(current))
        current = []
        if not looks_like_review_text(content):
            return
        candidates.append(content[:500])

    for raw_line in text.splitlines():
        line = clean_ocr_line(raw_line)
        if not line:
            continue
        if is_merchant_reply_line(line):
            flush_current()
            skipping_reply = True
            after_sku = False
            continue
        if skipping_reply:
            if looks_like_sku_or_rating_line(line) or re.search(r"^[\u4e00-\u9fa5A-Za-z]\*\*", line):
                skipping_reply = False
            else:
                continue
        if is_ocr_noise_line(line):
            flush_current()
            continue
        if looks_like_sku_or_rating_line(line):
            flush_current()
            after_sku = True
            continue
        if looks_like_review_text(line):
            current.append(line)
            after_sku = False
            continue
        if after_sku and len(line) >= 8:
            current.append(line)
            after_sku = False
            continue
        flush_current()

    flush_current()

    seen = set()
    comments = []
    for content in candidates:
        key = re.sub(r"\s+", "", content)
        if key in seen:
            continue
        seen.add(key)
        rank = infer_ocr_review_rank(content)
        row = normalize_comment(
            {
                "Content": content,
                "UserName": comment_user_name,
                "Rank": rank,
                "CommentTime": comment_time,
                "source_upload_id": upload_id,
            },
            product_id,
            source_type="screenshot_ocr",
            created_by_user_id=user_id,
        )
        if row:
            comments.append(row)
    return comments


def public_ocr_comments(comments):
    return [
        {
            "content": row.get("content") or "",
            "rank_score": int(row.get("rank_score") or 0),
            "user_name": row.get("user_name") or "",
            "comment_time": row.get("comment_time") or "",
        }
        for row in comments
    ]


def preview_screenshot_ocr(cur, upload_id, product_id, user_id, path):
    text, engine, error = ocr_screenshot_text(path)
    if error or not text:
        cur.execute(
            """
            UPDATE comment_screenshot_uploads
            SET status = %s, ocr_status = %s, ocr_engine = %s, ocr_text = %s,
                ocr_error = %s, ocr_at = CURRENT_TIMESTAMP
            WHERE id = %s
            """,
            ("ocr_failed", "failed", engine, text[:20000] if text else None, (error or "未识别到有效文字。")[:1000], int(upload_id)),
        )
        return {"text": text, "comments": [], "engine": engine, "error": error, "status": "ocr_failed"}

    comments = comments_from_ocr_text(text, product_id, user_id, member_username(cur, user_id), upload_id)
    status = "ocr_done" if comments else "ocr_failed"
    cur.execute(
        """
        UPDATE comment_screenshot_uploads
        SET status = %s, ocr_status = %s, ocr_engine = %s, ocr_text = %s,
            ocr_error = NULL,
            recognized_count = 0,
            duplicate_count = 0,
            contribution_points = 0,
            ocr_at = CURRENT_TIMESTAMP
        WHERE id = %s
        """,
        (status, "done", engine, text[:20000], int(upload_id)),
    )
    return {"text": text, "comments": public_ocr_comments(comments), "engine": engine, "error": "", "status": status}


def confirm_screenshot_ocr(cur, upload_id, product_id, user_id):
    cur.execute(
        """
        SELECT id, product_id, uploaded_by_user_id, status, ocr_status, ocr_text
        FROM comment_screenshot_uploads
        WHERE id = %s
        """,
        (int(upload_id),),
    )
    upload = cur.fetchone()
    if not upload:
        raise ValueError("没有找到这次截图识别记录。")
    if int(upload["product_id"]) != int(product_id):
        raise ValueError("截图记录和当前商品不匹配。")
    if int(upload["uploaded_by_user_id"]) != int(user_id):
        raise ValueError("只能确认自己上传的截图。")
    if upload.get("status") == "recognized":
        raise ValueError("这次截图已经确认录入过了。")
    text = upload.get("ocr_text") or ""
    if not text:
        raise ValueError("没有可录入的识别结果，请重新上传截图。")
    comments = comments_from_ocr_text(text, int(product_id), int(user_id), member_username(cur, user_id), int(upload_id))
    for row in comments:
        row["review_status"] = "pending"
    if not comments:
        raise ValueError("没有识别出可录入的评价，请重新上传更清晰的截图。")
    inserted, duplicates = insert_comments(cur, comments)
    points = contribution_for_comments(inserted, duplicates)
    cur.execute(
        """
        UPDATE comment_screenshot_uploads
        SET status = %s,
            recognized_count = %s,
            duplicate_count = %s,
            contribution_points = %s,
            recognized_at = CURRENT_TIMESTAMP
        WHERE id = %s
        """,
        ("recognized", inserted, duplicates, points, int(upload_id)),
    )
    if points:
        cur.execute(
            """
            UPDATE member_users
            SET points = points + %s, contribution_value = contribution_value + %s
            WHERE id = %s
            """,
            (points, points, user_id),
        )
    return {"inserted": inserted, "duplicates": duplicates, "points": points, "comments": public_ocr_comments(comments)}


def ensure_import_progress(cur, product_id):
    cur.execute(
        """
        INSERT INTO comment_import_progress (product_id, next_page)
        VALUES (%s, 1)
        ON DUPLICATE KEY UPDATE product_id = product_id
        """,
        (int(product_id),),
    )
    cur.execute("SELECT * FROM comment_import_progress WHERE product_id = %s", (int(product_id),))
    return cur.fetchone()


def public_import_progress(row):
    if not row:
        return None
    return {
        "product_id": str(row["product_id"]),
        "next_page": int(row.get("next_page") or 1),
        "total_api_calls": int(row.get("total_api_calls") or 0),
        "total_scanned": int(row.get("total_scanned") or 0),
        "total_inserted": int(row.get("total_inserted") or 0),
        "total_duplicates": int(row.get("total_duplicates") or 0),
        "last_status": row.get("last_status") or "idle",
        "last_message": row.get("last_message") or "",
        "last_started_at": row.get("last_started_at"),
        "last_finished_at": row.get("last_finished_at"),
    }


def pick_link(text):
    match = re.search(r"https?://[^\s【】《》「」]+", text or "")
    if not match:
        return None
    return match.group(0).rstrip("，。,.；;！!）)】》」")


def detect_source(link):
    host = urllib.parse.urlparse(link).netloc.lower()
    if "douyin" in host or "jinritemai" in host:
        return "douyin"
    if "taobao" in host or "tmall" in host or "tb.cn" in host:
        return "taobao"
    if "jd.com" in host or "3.cn" in host:
        return "jd"
    return "unknown"


def clean_generic_title(source, title, resolved_url):
    title = (title or "").strip()
    if not title:
        return ""
    parsed = urllib.parse.urlparse(resolved_url or "")
    host = parsed.netloc.lower()
    path = (parsed.path or "").strip("/")
    if source == "jd" and (
        "京东(JD.COM)-正品低价" in title
        or ("jd.com" in host and not path)
    ):
        return ""
    if source == "taobao" and (
        title in ("淘宝网 - 淘！我喜欢", "淘宝网")
        or ("taobao.com" in host and not path)
    ):
        return ""
    return title


def normalize_brand(value):
    value = re.sub(r"\s+", " ", value or "").strip(" -_/|·")
    suffixes = [
        "官方旗舰店", "旗舰店", "官方店", "专卖店", "专营店",
        "自营旗舰店", "京东自营", "官方", "店铺"
    ]
    for suffix in suffixes:
        if value.endswith(suffix):
            value = value[: -len(suffix)].strip(" -_/|·")
    return value[:120]


def infer_brand(title, shop_name=""):
    text = re.sub(r"\s+", " ", title or "").strip()
    clean_title = re.sub(r"^(?:【[^】]{1,20}】|\[[^\]]{1,20}\])+", "", text).strip()
    known_brands = [
        "MINAIER/芈奈儿", "芈奈儿", "全棉时代", "洁丽雅", "维达", "清风", "心相印",
        "得宝", "京东京造", "小米", "罗马仕", "倍思", "绿联", "Anker", "南极人", "棉花鹿", "轻迎",
        "PRAMY/柏瑞美", "柏瑞美", "PRAMY",
        "名创优品", "美的"
    ]
    title_upper = text.upper()
    for brand in known_brands:
        if brand.upper() in title_upper:
            return brand

    slash_match = re.match(r"^([A-Za-z0-9][A-Za-z0-9 .&+-]{1,30}/[\u4e00-\u9fa5A-Za-z0-9]{2,16})", clean_title)
    if slash_match:
        return normalize_brand(slash_match.group(1))

    category_words = "洗脸巾|洁面巾|擦脸巾|柔巾|棉柔巾|垃圾袋|充电宝|移动电源|洞洞包|纸巾盒|纸巾|收纳盒|定妆喷雾|定妆|喷雾|沐浴露|沐浴乳|身体乳|素颜霜|懒人霜"
    prefix_match = re.match(rf"^([\u4e00-\u9fa5A-Za-z0-9]{{2,16}})(?:{category_words})", clean_title)
    if prefix_match:
        candidate = normalize_brand(prefix_match.group(1))
        if candidate and candidate not in ("加大加厚", "一次性", "悬挂式", "家庭装"):
            return candidate

    shop_brand = normalize_brand(shop_name)
    if shop_brand:
        return shop_brand
    return "未知品牌"


def backfill_product_brands(cur):
    try:
        cur.execute(
            """
            SELECT product_id, title, shop_name, brand_name
            FROM douyin_products
            WHERE brand_name IS NULL OR brand_name = ''
            LIMIT 500
            """
        )
        rows = cur.fetchall()
        for row in rows:
            brand = infer_brand(row.get("title"), row.get("shop_name"))
            cur.execute(
                "UPDATE douyin_products SET brand_name = %s WHERE product_id = %s",
                (brand, row["product_id"]),
            )
    except Exception:
        pass


def parse_generic_product(input_text):
    link = pick_link(input_text)
    if not link:
        raise ValueError("没有识别到商品链接")
    source = detect_source(link)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    title = ""
    resolved_url = link
    try:
        response = requests.get(link, headers=headers, allow_redirects=True, timeout=15)
        resolved_url = response.url or link
        match = re.search(r"<title[^>]*>(.*?)</title>", response.text or "", re.I | re.S)
        if match:
            title = re.sub(r"\s+", " ", match.group(1)).strip()
        title = clean_generic_title(source, title, resolved_url)
    except Exception:
        pass
    original_parsed = urllib.parse.urlparse(link)
    parsed = urllib.parse.urlparse(resolved_url)
    qs = urllib.parse.parse_qs(parsed.query)
    original_qs = urllib.parse.parse_qs(original_parsed.query)
    product_id = None
    if source in ("taobao", "tmall"):
        product_id = (
            original_qs.get("id", [None])[0]
            or original_qs.get("itemId", [None])[0]
            or qs.get("id", [None])[0]
            or qs.get("itemId", [None])[0]
        )
    elif source == "jd":
        match = re.search(r"/(\d{5,})\.html", original_parsed.path) or re.search(r"/(\d{5,})\.html", parsed.path)
        product_id = match.group(1) if match else (original_qs.get("sku", [None])[0] or qs.get("sku", [None])[0])
    if not product_id:
        product_id = str(abs(hash(resolved_url)) % 9000000000000000000 + 1000000000000000000)
    if not title:
        title = {"taobao": "淘宝商品", "jd": "京东商品"}.get(source, "未命名商品")
    title = clean_share_product_title(title)
    brand_name = infer_brand(title)
    category_name = infer_category(title)
    if not image_url:
        image_url = fallback_search_product_image(title, brand_name, source, category_name)
    return {
        "product_id": str(product_id),
        "product_url": link,
        "resolved_url": resolved_url,
        "title": title[:500],
        "brand_name": brand_name,
        "category": category_name,
        "shop_name": "",
        "min_price": None,
        "max_price": None,
        "sales_count": None,
        "image_url": "",
        "source": source,
        "parsed_at": int(time.time()),
    }


def decode_goods_detail(location):
    parsed = urllib.parse.urlparse(location)
    qs = urllib.parse.parse_qs(parsed.query)
    raw = qs.get("goods_detail", [None])[0]
    if not raw:
        return {}, qs
    try:
        return json.loads(raw), qs
    except json.JSONDecodeError:
        return json.loads(urllib.parse.unquote(raw)), qs


def cents_to_yuan(value):
    if value is None or value == "":
        return None
    try:
        return float(Decimal(str(value)) / Decimal("100"))
    except Exception:
        return None


def infer_category(title):
    text = title or ""
    rules = [
        ("洗脸巾", ["洗脸巾", "洁面巾", "擦脸巾", "柔巾", "棉柔巾"]),
        ("垃圾袋", ["垃圾袋", "抽绳袋", "背心袋", "清洁袋"]),
        ("充电宝", ["充电宝", "移动电源", "快充", "毫安"]),
        ("洞洞包", ["洞洞包", "沙滩包", "果冻包", "镂空包"]),
        ("纸巾盒", ["纸巾盒", "抽纸盒", "收纳盒", "纸抽盒"]),
        ("定妆喷雾", ["定妆喷雾", "定妆", "持妆喷雾", "控油喷雾", "补水喷雾"]),
        ("沐浴露", ["沐浴露", "沐浴乳", "沐浴啫喱", "香氛沐浴", "身体清洁"]),
        ("素颜霜", ["素颜霜", "懒人霜", "提亮霜", "裸妆霜", "隔离霜"]),
    ]
    for category, words in rules:
        if any(word in text for word in words):
            return category
    return "未分类"


def parse_douyin_product(input_text):
    link = pick_link(input_text)
    if not link:
        raise ValueError("没有识别到商品链接")

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://www.douyin.com/",
    }
    response = requests.get(link, headers=headers, allow_redirects=False, timeout=20)
    location = response.headers.get("Location") or response.headers.get("location")
    if not location and response.url != link:
        location = response.url
    if not location:
        raise ValueError("抖音短链没有返回可解析的跳转地址")

    decoded = urllib.parse.unquote(location)
    goods, qs = decode_goods_detail(decoded)

    product_id = (
        qs.get("id", [None])[0]
        or qs.get("promotion_id", [None])[0]
        or goods.get("promotion_id")
        or goods.get("id")
    )
    if not product_id:
        match = re.search(r"(?:promotion_id|id)=([0-9]{10,})", decoded)
        product_id = match.group(1) if match else None
    if not product_id:
        raise ValueError("没有解析到商品 ID")

    title = goods.get("title") or goods.get("name") or "未命名抖音商品"
    shop_name = goods.get("shop_name") or ""
    min_price = cents_to_yuan(goods.get("min_price"))
    max_price = cents_to_yuan(goods.get("max_price"))
    sales_count = goods.get("sales") or goods.get("sales_count")
    image = goods.get("cover") or goods.get("img") or goods.get("image")
    image_url = ""
    if isinstance(image, dict):
        urls = image.get("url_list") or []
        image_url = urls[0] if urls else image.get("url", "")
    elif isinstance(image, str):
        image_url = image

    return {
        "product_id": str(product_id),
        "product_url": link,
        "resolved_url": decoded,
        "title": title,
        "brand_name": goods.get("brand_name") or goods.get("brand") or infer_brand(title, shop_name),
        "category": infer_category(title),
        "shop_name": shop_name,
        "min_price": min_price,
        "max_price": max_price,
        "sales_count": int(sales_count) if str(sales_count or "").isdigit() else None,
        "image": image,
        "image_url": image_url,
        "raw_goods_detail": goods,
        "source": "douyin",
        "parsed_at": int(time.time()),
    }


def parse_product(input_text):
    link = pick_link(input_text)
    if not link:
        raise ValueError("没有识别到商品链接")
    source = detect_source(link)
    if source == "douyin":
        return parse_douyin_product(input_text)
    if source in ("taobao", "jd"):
        return parse_generic_product(input_text)
    raise ValueError("暂只支持抖音、淘宝、京东商品链接")


def pick_link(text):
    match = re.search(r"https?://[^\s<>'\"，。；;、【】\[\]（）()]+", text or "")
    if not match:
        return None
    return match.group(0).rstrip("，,。.;；、】]）)》>！？!?")


def detect_source(link):
    host = urllib.parse.urlparse(link).netloc.lower()
    if "douyin" in host or "jinritemai" in host:
        return "douyin"
    if (
        "taobao" in host
        or "tmall" in host
        or "tb.cn" in host
        or host.endswith("tb.cn")
        or "tburl" in host
        or "alibaba" in host
    ):
        return "taobao"
    if "jd.com" in host or "3.cn" in host:
        return "jd"
    return "unknown"


def extract_share_title(input_text, source):
    text = re.sub(r"https?://[^\s<>'\"，。；;、【】\[\]（）()]+", " ", input_text or "")
    text = re.sub(r"(复制|打开|手机|淘宝|天猫|京东|抖音|长按|查看|商品详情|口令|链接|￥[^￥]{1,40}￥)", " ", text)
    bracket_titles = re.findall(r"【([^】]{4,120})】", input_text or "")
    for item in bracket_titles:
        clean = re.sub(r"\s+", " ", item).strip()
        if clean and clean not in ("淘宝", "天猫", "京东", "抖音商城"):
            return clean[:500]
    text = re.sub(r"[【】\[\]（）()]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -_/|·")
    if len(text) >= 4:
        return text[:500]
    return ""


def clean_share_product_title(title):
    value = re.sub(r"\s+", " ", str(title or "")).strip()
    patterns = [
        r"[\s`]*n?\s*(点击|搜索)\s*(链接|直接|打开|淘宝|或者|搜索)*.*$",
        r"(点击链接直接打开|点击直接打开|直接打开|淘宝搜索直接打开|搜索直接打开|点击\s*直接|搜索\s*直接|打开淘宝|复制此条消息|长按复制).*$",
        r"\s+点击\s*直接\s*或者\s*搜索\s*直接.*$",
        r"\s+点击\s*链接\s*直接\s*打开\s*或者\s*淘宝\s*搜索\s*直接\s*打开.*$",
        r"(点击|搜索)\s*(链接)?\s*(直接)?\s*(打开)?\s*$",
        r"\s+(点击|搜索)\s*$",
    ]
    for pattern in patterns:
        value = re.sub(pattern, "", value, flags=re.I).strip(" -_/|·，,。")
    return value[:500]


def extract_taobao_item_id(*values):
    patterns = [
        r"(?:^|[?&#/])(?:id|itemId|item_id|itemid|auctionId|auction_id)=([0-9]{6,})",
        r"(?:itemId|item_id|itemid|auctionId|auction_id)[\"'=:\s]+([0-9]{6,})",
        r"(?:item|detail|i)([0-9]{6,})\.htm",
        r"/i([0-9]{6,})\.htm",
    ]
    for value in values:
        if not value:
            continue
        decoded = urllib.parse.unquote(str(value))
        parsed = urllib.parse.urlparse(decoded)
        qs = urllib.parse.parse_qs(parsed.query)
        for key in ("id", "itemId", "item_id", "itemid", "auctionId", "auction_id"):
            candidate = (qs.get(key) or [None])[0]
            if candidate and str(candidate).isdigit():
                return str(candidate)
        for pattern in patterns:
            match = re.search(pattern, decoded, re.I)
            if match:
                return match.group(1)
    return None


def extract_jd_sku_id(*values):
    patterns = [
        r"(?:item\.m\.jd\.com|item\.jd\.com)/(?:product/)?([0-9]{6,})\.html",
        r"(?:^|[?&#])(?:sku|skuId|wareId|ware_id|itemId)=([0-9]{6,})",
        r"(?:sku|skuId|wareId|ware_id|itemId)[\"'=:\s]+([0-9]{6,})",
        r"/product/([0-9]{6,})\.html",
        r"/([0-9]{6,})\.html",
    ]
    for value in values:
        if not value:
            continue
        decoded_values = [str(value)]
        try:
            decoded_values.append(urllib.parse.unquote(str(value)))
        except Exception:
            pass
        for decoded in decoded_values:
            parsed = urllib.parse.urlparse(decoded)
            qs = urllib.parse.parse_qs(parsed.query)
            for key in ("sku", "skuId", "wareId", "ware_id", "itemId"):
                candidate = (qs.get(key) or [None])[0]
                if candidate and str(candidate).isdigit():
                    return str(candidate)
            for key in ("referer", "url", "to", "returnurl"):
                for nested in qs.get(key) or []:
                    found = extract_jd_sku_id(nested)
                    if found:
                        return found
            for pattern in patterns:
                match = re.search(pattern, decoded, re.I)
                if match:
                    return match.group(1)
    return None


def extract_share_title(input_text, source):
    text = html.unescape(str(input_text or "")).replace("\\n", " ").replace("`n", " ")
    quoted = re.findall(r"[\u300c\u300e\u201c\"]([^\"\u300d\u300f\u201d]{4,220})[\"\u300d\u300f\u201d]", text)
    for item in quoted:
        clean = clean_share_product_title(item)
        if clean and clean not in ("\u6dd8\u5b9d", "\u5929\u732b", "\u4eac\u4e1c", "\u6296\u97f3\u5546\u57ce"):
            return clean[:500]
    bracket_titles = re.findall(r"[\u3010\[]([^\u3011\]]{4,160})[\u3011\]]", text)
    for item in bracket_titles:
        clean = clean_share_product_title(item)
        if clean and clean not in ("\u6dd8\u5b9d", "\u5929\u732b", "\u4eac\u4e1c", "\u6296\u97f3\u5546\u57ce"):
            return clean[:500]
    text = re.sub(r"https?://[^\s<>'\"\u3002\uff0c\uff1b;]+", " ", text)
    text = re.sub(r"(\u590d\u5236|\u6253\u5f00|\u624b\u673a|\u6dd8\u5b9d|\u5929\u732b|\u4eac\u4e1c|\u6296\u97f3|\u957f\u6309|\u67e5\u770b|\u5546\u54c1\u8be6\u60c5|\u53e3\u4ee4|\u94fe\u63a5)", " ", text)
    text = re.sub(r"[\u3010\u3011\u300c\u300d\[\]\uff08\uff09()]+", " ", text)
    text = clean_share_product_title(text)
    return text[:500] if len(text) >= 4 else ""


def extract_meta_content(html_text, *names):
    for name in names:
        pattern = rf'<meta[^>]+(?:property|name)=["\']{re.escape(name)}["\'][^>]+content=["\']([^"\']+)["\']'
        match = re.search(pattern, html_text or "", re.I | re.S)
        if match:
            return html.unescape(re.sub(r"\s+", " ", match.group(1))).strip()
        pattern = rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(name)}["\']'
        match = re.search(pattern, html_text or "", re.I | re.S)
        if match:
            return html.unescape(re.sub(r"\s+", " ", match.group(1))).strip()
    return ""


def normalize_product_image_url(value):
    value = html.unescape(str(value or "")).replace("\\/", "/").strip()
    if not value:
        return ""
    if "," in value or "，" in value:
        return ""
    if value.startswith("//"):
        value = "https:" + value
    if value.startswith("http://"):
        value = "https://" + value[7:]
    if not value.startswith("https://"):
        return ""
    return value


def image_url_candidates(value):
    text = html.unescape(str(value or "")).replace("\\/", "/")
    candidates = []
    for part in re.split(r"[,，\s]+", text):
        url = normalize_product_image_url(part)
        if url:
            candidates.append(url)
    for match in re.finditer(r"(?:https?:)?//[^\"'\s,，<>]+\.(?:jpg|jpeg|png|webp)(?:_[^\"'\s,，<>]*)?", text, re.I):
        url = normalize_product_image_url(match.group(0))
        if url:
            candidates.append(url)
    return candidates


def score_product_image_url(url):
    low = (url or "").lower()
    if not low.startswith("https://"):
        return -100
    bad_words = (
        "sprite", "icon", "logo", "avatar", "head", "loading", "blank", "favicon", "qrcode", "qr",
        "gtms", "/tps/", "tps/i", "share", "guide", "download", "openapp", "assets.alicdn.com", "tbvideo"
    )
    if any(word in low for word in bad_words):
        return -80
    score = 0
    if "img.alicdn.com" in low:
        score += 20
    if "cbu01.alicdn.com" in low or "1688.com" in low:
        score += 18
    if "360buyimg.com" in low:
        score += 18
    if "pddpic.com" in low or "pinduoduo" in low or "yangkeduo" in low:
        score += 18
    if "douyinpic.com" in low or "ecombdimg.com" in low or "byteimg.com" in low:
        score += 16
    if "baidu.com" in low or "bdstatic.com" in low or "bcebos.com" in low:
        score += 10
    if "imgextra" in low:
        score += 30
    if "bao/uploaded" in low or "uploaded/i" in low:
        score += 28
    if "o1cn" in low:
        score += 22
    if re.search(r"/i[0-9]/", low):
        score += 8
    if re.search(r"\.(jpg|jpeg|png|webp)", low):
        score += 8
    if len(low) > 70:
        score += 4
    if re.search(r"_(?:[0-9]{2,4}x[0-9]{2,4}|sum|!!)", low):
        score += 3
    return score


def extract_product_image(html_text, *preferred):
    text = html.unescape(str(html_text or "")).replace("\\/", "/")
    candidates = []
    for value in preferred:
        candidates.extend(image_url_candidates(value))
    field_patterns = [
        r'"(?:picUrl|pic_url|pictUrl|mainPic|itemPic|image|img|cover)"\s*:\s*"([^"]+)"',
        r'"(?:auctionImages|images|imageUrls)"\s*:\s*\[\s*"([^"]+)"',
    ]
    for pattern in field_patterns:
        for match in re.finditer(pattern, text, re.I):
            raw = match.group(1)
            candidates.extend(image_url_candidates(raw))
    for match in re.finditer(r"(?:https?:)?//[^\"'\s<>]*(?:alicdn|taobao|tbcdn)[^\"'\s<>]*\.(?:jpg|jpeg|png|webp)(?:_[^\"'\s<>]*)?", text, re.I):
        url = normalize_product_image_url(match.group(0))
        if url:
            candidates.append(url)
    seen = []
    for url in candidates:
        if url not in seen:
            seen.append(url)
    if not seen:
        return ""
    seen.sort(key=score_product_image_url, reverse=True)
    best = seen[0]
    return best if score_product_image_url(best) > 0 else ""


def parse_price_value(value):
    value = re.sub(r"[^\d.]", "", str(value or ""))
    if not value:
        return None
    try:
        number = Decimal(value)
        if number <= 0 or number > Decimal("999999"):
            return None
        return float(number)
    except Exception:
        return None


def extract_product_price(html_text):
    text = html.unescape(str(html_text or "")).replace("\\/", "/")
    values = []
    keys = (
        "price", "priceText", "price_text", "reservePrice", "salePrice", "promotionPrice",
        "actualPrice", "discountPrice", "finalPrice", "minPrice", "maxPrice", "originalPrice"
    )
    for key in keys:
        patterns = [
            '"' + key + r'"\s*:\s*"￥?([0-9]+(?:\.[0-9]{1,2})?)"',
            "'" + key + r"'\s*:\s*'￥?([0-9]+(?:\.[0-9]{1,2})?)'",
            '"' + key + r'"\s*:\s*￥?([0-9]+(?:\.[0-9]{1,2})?)',
        ]
        for pattern in patterns:
            for match in re.finditer(pattern, text, re.I):
                price = parse_price_value(match.group(1))
                if price is not None:
                    values.append(price)
        for match in re.finditer(key + r'.{0,80}?([0-9]+(?:\.[0-9]{1,2})?)', text, re.I | re.S):
            price = parse_price_value(match.group(1))
            if price is not None:
                values.append(price)
    for match in re.finditer(r"(?:¥|￥)\s*([0-9]+(?:\.[0-9]{1,2})?)", text):
        price = parse_price_value(match.group(1))
        if price is not None:
            values.append(price)
    if not values:
        return None, None
    values = sorted(set(values))
    return values[0], values[-1]


def fetch_jd_mobile_detail(sku_id, headers):
    if not sku_id:
        return "", "", None, None, ""
    url = f"https://item.m.jd.com/product/{sku_id}.html"
    try:
        response = requests.get(url, headers=headers, allow_redirects=True, timeout=15)
        page_text = response.text or ""
    except Exception:
        return "", "", None, None, ""
    title = ""
    meta_title = extract_meta_content(page_text, "og:title", "twitter:title")
    if meta_title:
        title = clean_generic_title("jd", meta_title, url) or ""
    if not title:
        match = re.search(r"<title[^>]*>(.*?)</title>", page_text, re.I | re.S)
        if match:
            raw_title = html.unescape(re.sub(r"\s+", " ", match.group(1))).strip()
            title = clean_generic_title("jd", raw_title, url) or ""
    image_url = extract_product_image(page_text, extract_meta_content(page_text, "og:image", "twitter:image"))
    min_price, max_price = extract_product_price(page_text)
    return title, image_url, min_price, max_price, page_text


def is_generic_jd_title(value):
    text = clean_share_product_title(value)
    low = text.lower()
    if not text:
        return True
    generic_words = (
        "\u4eac\u4e1c\u5546\u54c1",
        "\u4eac\u4e1c(jd.com)",
        "\u591a\u5feb\u597d\u7701",
        "\u9875\u9762\u4e0d\u5b58\u5728",
        "\u8bbf\u95ee\u53d7\u9650",
        "\u767b\u5f55",
        "\u9a8c\u8bc1",
        "limit",
        "captcha",
        "\u00e4\u00ba\u00ac\u00e4\u00b8\u0153",
        "\u00e5\u00a4\u0161\u00e5\u00bf\u00ab\u00e5\u00a5\u00bd",
    )
    if any(word in low or word in text for word in generic_words):
        return True
    if len(text) <= 6 and not re.search(r"\u5145\u7535\u5b9d|\u79fb\u52a8\u7535\u6e90|\u6d17\u8138\u5dfe|\u62bd\u7eb8\u76d2|\u7eb8\u5dfe\u76d2", text):
        return True
    return False


UNKNOWN_BRAND = "\u672a\u77e5\u54c1\u724c"


def clean_share_product_title(title):
    value = html.unescape(str(title or "")).replace("\\n", " ").replace("`n", " ")
    value = re.sub(r"https?://[^\s<>'\"]+", " ", value)
    value = re.sub(r"[\u3010\[]\s*(?:\u6dd8\u5b9d|\u5929\u732b|\u4eac\u4e1c|\u6296\u97f3\u5546\u57ce)\s*[\u3011\]]", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    quoted = re.findall(r"[\u300c\u300e\u201c\"]([^\"\u300d\u300f\u201d]{4,180})[\"\u300d\u300f\u201d]", value)
    category_hint = (
        "\u6d17\u8138\u5dfe|\u6d01\u9762\u5dfe|\u62bd\u7eb8\u76d2|\u7eb8\u5dfe\u76d2|\u8f66\u8f7d\u7eb8\u5dfe\u76d2|\u7eb8\u5dfe|"
        "\u5783\u573e\u888b|\u5145\u7535\u5b9d|\u6d1e\u6d1e\u5305|\u5b9a\u5986\u55b7\u96fe|\u6c90\u6d74\u9732|\u7d20\u989c\u971c"
    )
    for item in quoted:
        clean = re.sub(r"\s+", " ", item).strip(" -_/|\u00b7")
        if re.search(category_hint, clean, re.I):
            return clean[:500]
    value = re.sub(r"(?:\u957f\u6309\u590d\u5236|\u590d\u5236\u6b64\u6761\u6d88\u606f|\u6253\u5f00\u6dd8\u5b9d|\u6253\u5f00\u4eac\u4e1c|\u6253\u5f00\u6296\u97f3).*?$", "", value, flags=re.I)
    value = re.sub(r"\s*(?:\u70b9\u51fb|\u641c\u7d22)\s*(?:\u94fe\u63a5|\u76f4\u63a5|\u6253\u5f00|\u6dd8\u5b9d|\u6216\u8005|\u641c\u7d22)*.*$", "", value, flags=re.I)
    value = re.sub(r"\s+", " ", value).strip(" -_/|\u00b7")
    return value[:500]


def normalize_brand(value):
    value = re.sub(r"\s+", " ", value or "").strip(" -_/|\u00b7")
    suffixes = [
        "\u5b98\u65b9\u65d7\u8230\u5e97", "\u65d7\u8230\u5e97", "\u5b98\u65b9\u5e97", "\u4e13\u5356\u5e97",
        "\u4e13\u8425\u5e97", "\u81ea\u8425\u65d7\u8230\u5e97", "\u4eac\u4e1c\u81ea\u8425", "\u5b98\u65b9", "\u5e97\u94fa"
    ]
    for suffix in suffixes:
        if value.endswith(suffix):
            value = value[: -len(suffix)].strip(" -_/|\u00b7")
    return value[:120]


def infer_brand(title, shop_name=""):
    text = clean_share_product_title(title)
    text = re.sub(r"^(?:\u5047\u4e00\u8d54[\u4e00\u4e8c\u4e09\u56db\u4e94\u516d\u4e03\u516b\u4e5d\u5341\d]+|[A-Z]{1,8}\d{1,8})\s+", "", text, flags=re.I)
    known_brands = [
        "MINAIER/\u8288\u5948\u513f", "\u8288\u5948\u513f", "\u5168\u68c9\u65f6\u4ee3", "\u6d01\u4e3d\u96c5",
        "\u7ef4\u8fbe", "\u6e05\u98ce", "\u5fc3\u76f8\u5370", "\u5f97\u5b9d", "\u5c0f\u7c73", "\u7f57\u9a6c\u4ed5",
        "\u500d\u601d", "\u7eff\u8054", "Anker", "\u5357\u6781\u4eba", "\u68c9\u82b1\u9e7f", "\u8f7b\u8fce",
        "PRAMY/\u67cf\u745e\u7f8e", "\u67cf\u745e\u7f8e", "PRAMY", "\u5341\u516b\u7eb8", "\u540d\u521b\u4f18\u54c1",
        "\u7f8e\u7684"
    ]
    upper_text = text.upper()
    for brand in known_brands:
        if brand.upper() in upper_text:
            return brand
    slash_match = re.match(r"^([A-Za-z0-9][A-Za-z0-9 .&+-]{1,30}/[\u4e00-\u9fa5A-Za-z0-9]{2,16})", text)
    if slash_match:
        return normalize_brand(slash_match.group(1))
    category_words = (
        "\u6d17\u8138\u5dfe|\u6d01\u9762\u5dfe|\u62bd\u7eb8\u76d2|\u7eb8\u5dfe\u76d2|\u8f66\u8f7d\u7eb8\u5dfe\u76d2|"
        "\u68c9\u67d4\u5dfe|\u5783\u573e\u888b|\u5145\u7535\u5b9d|\u79fb\u52a8\u7535\u6e90|\u6d1e\u6d1e\u5305|"
        "\u5b9a\u5986\u55b7\u96fe|\u6c90\u6d74\u9732|\u7d20\u989c\u971c"
    )
    prefix_match = re.match(rf"^([\u4e00-\u9fa5A-Za-z0-9]{{2,16}})(?:{category_words})", text)
    if prefix_match:
        candidate = normalize_brand(prefix_match.group(1))
        if candidate and candidate not in ("\u52a0\u5927\u52a0\u539a", "\u4e00\u6b21\u6027", "\u5bb6\u7528", "\u5bb6\u5ead\u88c5"):
            return candidate
    shop_brand = normalize_brand(shop_name)
    return shop_brand or UNKNOWN_BRAND


def fallback_search_product_image(title, brand_name="", source="", category=""):
    clean_title = clean_share_product_title(title)
    if not clean_title or len(clean_title) < 4:
        return ""
    clean_title = re.sub(r"(?:\u53ef\u8bbe\u8ba1\s*)?logo|\u53ef\u5b9a\u5236|\u5b9a\u5236", " ", clean_title, flags=re.I)
    clean_title = re.sub(r"\s+", " ", clean_title).strip()
    if not clean_title or len(clean_title) < 4:
        return ""
    product_host_hint = (
        "img.alicdn.com", "cbu01.alicdn.com", "360buyimg.com", "jdimg.com",
        "pddpic.com", "pinduoduo", "yangkeduo", "douyinpic.com", "ecombdimg.com", "byteimg.com",
        "baidu.com", "bdstatic.com", "bcebos.com"
    )
    query_title = clean_title[:80]
    if brand_name and brand_name != UNKNOWN_BRAND and brand_name not in query_title:
        query_title = f"{brand_name} {query_title}"
    category_name = str(category or infer_category(clean_title) or "").strip()
    compact_title = clean_title
    for word in ("\u8f66\u8f7d\u7eb8\u5dfe\u76d2", "\u62bd\u7eb8\u76d2", "\u7eb8\u5dfe\u76d2", "\u6d17\u8138\u5dfe", "\u5b9a\u5986\u55b7\u96fe", "\u6c90\u6d74\u9732", "\u7d20\u989c\u971c"):
        if word in clean_title:
            compact_title = f"{brand_name if brand_name != UNKNOWN_BRAND else ''} {word}".strip()
            break
    brand_query = "" if not brand_name or brand_name == UNKNOWN_BRAND else brand_name
    strict_query = " ".join(part for part in (brand_query, category_name, compact_title) if part).strip()
    queries = [
        f"{strict_query} \u5546\u54c1\u4e3b\u56fe" if strict_query else "",
        f"\"{brand_query}\" \"{category_name}\" \u5546\u54c1\u56fe" if brand_query and category_name else "",
        f"{query_title} \u5546\u54c1\u4e3b\u56fe",
        f"{query_title} \u4eac\u4e1c \u6dd8\u5b9d \u4e3b\u56fe",
        f"{compact_title} \u5546\u54c1\u4e3b\u56fe",
        f"{compact_title} 1688 \u4eac\u4e1c \u6dd8\u5b9d",
        f"{query_title} \u6296\u97f3\u5546\u57ce \u5546\u54c1\u56fe",
        f"{query_title} \u62fc\u591a\u591a \u5546\u54c1\u56fe",
        f"{compact_title} \u6296\u97f3\u5546\u57ce \u62fc\u591a\u591a",
        f"{compact_title} \u591a\u591a \u767e\u4ebf\u8865\u8d34 \u4e3b\u56fe",
    ]
    queries = [query for query in dict.fromkeys(queries) if query]
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    }
    candidates = []
    strict_candidates = []
    for query in queries:
        search_urls = [
            "https://www.bing.com/images/search?" + urllib.parse.urlencode({"q": query, "first": "1"}),
            "https://m.baidu.com/s?" + urllib.parse.urlencode({"word": query}),
        ]
        for url in search_urls:
            try:
                response = requests.get(url, headers=headers, timeout=6)
            except Exception:
                continue
            text = html.unescape(response.text or "").replace("\\/", "/")
            if "\u767e\u5ea6\u5b89\u5168\u9a8c\u8bc1" in text or "captcha" in text.lower():
                continue
            category_tokens = [token for token in (category_name, "\u62bd\u7eb8\u76d2", "\u7eb8\u5dfe\u76d2", "\u8f66\u8f7d\u7eb8\u5dfe\u76d2") if token]
            for match in re.finditer(r"https?://[^\"'\s<>]+(?:jpg|jpeg|png|webp)[^\"'\s<>)]*", text, re.I):
                raw_url = match.group(0)
                start = max(0, match.start() - 1800)
                end = min(len(text), match.end() + 1800)
                context = re.sub(r"<[^>]+>", " ", text[start:end])
                if brand_name and brand_name != UNKNOWN_BRAND and brand_name not in context:
                    continue
                if category_tokens and not any(token in context for token in category_tokens):
                    continue
                strict_candidates.extend(image_url_candidates(raw_url))
            for match in re.finditer(r'm=\\"({.*?})\\"', text):
                raw = match.group(1).replace("&quot;", '"')
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                context = " ".join(str(obj.get(key, "")) for key in ("t", "desc", "purl", "murl"))
                if brand_name and brand_name != UNKNOWN_BRAND and brand_name not in context:
                    continue
                if category_name and category_name not in context and compact_title not in context:
                    continue
                strict_candidates.extend(image_url_candidates(obj.get("murl", "")))
            for pattern in (
                r'"(?:murl|contentUrl|objURL|thumbUrl|thumbURL|pic_url|ori_pic_url|largeImageUrl|img)"\s*[:=]\s*"([^"]+)"',
                r'"(?:thumb|thumb_bak|image_url)"\s*[:=]\s*"([^"]+)"',
            ):
                for match in re.finditer(pattern, text, re.I):
                    raw = match.group(1)
                    try:
                        raw = raw.encode("utf-8").decode("unicode_escape")
                    except Exception:
                        pass
                    candidates.extend(image_url_candidates(raw))
            for match in re.finditer(r"(?:https?:)?//[^\"'\s<>]*(?:alicdn|360buyimg|jdimg|1688|pddpic|pinduoduo|yangkeduo|douyinpic|ecombdimg|byteimg)[^\"'\s<>]*\.(?:jpg|jpeg|png|webp)(?:_[^\"'\s<>]*)?", text, re.I):
                candidates.extend(image_url_candidates(match.group(0)))
    seen = []
    source_candidates = strict_candidates if brand_name and brand_name != UNKNOWN_BRAND else candidates
    for url in source_candidates:
        if url not in seen:
            seen.append(url)
    if not seen:
        return ""
    seen = [url for url in seen if any(hint in url.lower() for hint in product_host_hint)]
    if not seen:
        return ""
    seen.sort(key=score_product_image_url, reverse=True)
    best = seen[0]
    if score_product_image_url(best) < 12:
        return ""
    return localize_remote_product_image(best) or best


def localize_remote_product_image(url):
    value = str(url or "").strip()
    if not value or value.startswith("/uploads/product-images/"):
        return value
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    }
    try:
        response = requests.get(value, headers=headers, timeout=8)
        content = response.content or b""
    except Exception:
        return ""
    if len(content) < 4000 or len(content) > 4 * 1024 * 1024:
        return ""
    try:
        image = Image.open(BytesIO(content))
        width, height = image.size
        if width < 180 or height < 180:
            return ""
        ratio = width / max(height, 1)
        if ratio > 1.35 or ratio < 0.65:
            return ""
    except Exception:
        return ""
    ext = ".jpg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        ext = ".png"
    elif content.startswith(b"RIFF") and b"WEBP" in content[:16]:
        ext = ".webp"
    elif content.startswith(b"\xff\xd8"):
        ext = ".jpg"
    else:
        return ""
    digest = hashlib.md5(value.encode("utf-8")).hexdigest()
    filename = f"auto_{digest}{ext}"
    PRODUCT_IMAGE_ROOT.mkdir(parents=True, exist_ok=True)
    path = PRODUCT_IMAGE_ROOT / filename
    if not path.exists():
        path.write_bytes(content)
    return f"/uploads/product-images/{filename}"


def collect_product_image_candidates(title, brand_name="", category="", limit=6):
    clean_title = clean_share_product_title(title)
    if not clean_title:
        return []
    clean_title = re.sub(r"(?:\u53ef\u8bbe\u8ba1\s*)?logo|\u53ef\u5b9a\u5236|\u5b9a\u5236", " ", clean_title, flags=re.I)
    clean_title = re.sub(r"\s+", " ", clean_title).strip()
    brand_query = "" if not brand_name or brand_name == UNKNOWN_BRAND else str(brand_name).strip()
    category_name = str(category or infer_category(clean_title) or "").strip()
    compact_title = clean_title[:80]
    for word in ("\u8f66\u8f7d\u7eb8\u5dfe\u76d2", "\u62bd\u7eb8\u76d2", "\u7eb8\u5dfe\u76d2", "\u6d17\u8138\u5dfe", "\u5b9a\u5986\u55b7\u96fe", "\u6c90\u6d74\u9732", "\u7d20\u989c\u971c"):
        if word in clean_title:
            compact_title = word
            break
    query_core = " ".join(part for part in (brand_query, category_name, compact_title) if part).strip() or clean_title[:80]
    queries = [
        query_core,
        f"{brand_query} {category_name} \u5546\u54c1\u56fe".strip(),
        f"{brand_query} {compact_title} \u767e\u5ea6".strip(),
        f"{brand_query} {compact_title} \u62fc\u591a\u591a \u6296\u97f3".strip(),
    ]
    queries = [query for query in dict.fromkeys(queries) if len(query) >= 3]
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    }
    category_tokens = [token for token in (category_name, "\u62bd\u7eb8\u76d2", "\u7eb8\u5dfe\u76d2", "\u8f66\u8f7d\u7eb8\u5dfe\u76d2") if token]
    raw_candidates = []
    for query in queries:
        search_urls = [
            ("baidu", "https://m.baidu.com/s?" + urllib.parse.urlencode({"word": query})),
            ("bing", "https://www.bing.com/images/search?" + urllib.parse.urlencode({"q": query, "first": "1"})),
            ("sogou", "https://pic.sogou.com/pics?" + urllib.parse.urlencode({"query": query})),
            ("so", "https://image.so.com/i?" + urllib.parse.urlencode({"q": query, "src": "srp"})),
        ]
        for provider, url in search_urls:
            try:
                response = requests.get(url, headers=headers, timeout=6)
            except Exception:
                continue
            text = html.unescape(response.text or "").replace("\\/", "/")
            if "\u767e\u5ea6\u5b89\u5168\u9a8c\u8bc1" in text or "captcha" in text.lower():
                continue
            for pattern in (
                r'"(?:murl|contentUrl|objURL|thumbUrl|thumbURL|pic_url|ori_pic_url|largeImageUrl|img)"\s*[:=]\s*"([^"]+)"',
                r'"(?:thumb|thumb_bak|image_url)"\s*[:=]\s*"([^"]+)"',
                r"https?://[^\"'\s<>]+(?:jpg|jpeg|png|webp)[^\"'\s<>)]*",
                r"(?:https?:)?//[^\"'\s<>]*(?:sogoucdn|qhimg|image\.so|alicdn|360buyimg|pddpic|douyinpic|ecombdimg|byteimg)[^\"'\s<>]*",
            ):
                for match in re.finditer(pattern, text, re.I):
                    raw = match.group(1) if match.lastindex else match.group(0)
                    try:
                        raw = raw.encode("utf-8").decode("unicode_escape")
                    except Exception:
                        pass
                    context_start = max(0, match.start() - 1600)
                    context_end = min(len(text), match.end() + 1600)
                    context = re.sub(r"<[^>]+>", " ", text[context_start:context_end])
                    context_score = 0
                    if brand_query and brand_query not in context:
                        continue
                    if category_tokens and not any(token in context for token in category_tokens):
                        continue
                    if brand_query and brand_query in context:
                        context_score += 30
                    if category_tokens and any(token in context for token in category_tokens):
                        context_score += 18
                    if compact_title and compact_title in context:
                        context_score += 10
                    for candidate in image_url_candidates(raw):
                        raw_candidates.append({
                            "url": candidate,
                            "provider": provider,
                            "score": context_score + max(score_product_image_url(candidate), 0),
                        })
    seen = set()
    results = []
    for item in sorted(raw_candidates, key=lambda row: row["score"], reverse=True):
        url = item["url"]
        low = url.lower()
        if url in seen or score_product_image_url(url) < -20:
            continue
        if any(word in low for word in ("logo", "qrcode", "favicon", "sprite", "loading", "blank", "tbvideo")):
            continue
        local_url = localize_remote_product_image(url)
        if not local_url or local_url in seen:
            continue
        seen.add(url)
        seen.add(local_url)
        results.append({
            "image_url": local_url,
            "source": item["provider"],
            "score": item["score"],
        })
        if len(results) >= limit:
            break
    return results


def sanitize_product_image_for_save(url):
    value = str(url or "").strip()
    if not value:
        return ""
    if value.startswith("/uploads/product-images/"):
        return value
    if value.startswith("http://") or value.startswith("https://"):
        return value if score_product_image_url(value) > 0 else ""
    return ""


def parse_generic_product(input_text):
    link = pick_link(input_text)
    if not link:
        raise ValueError("没有识别到商品链接")
    source = detect_source(link)
    headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    }
    title = extract_share_title(input_text, source)
    image_url = ""
    min_price = None
    max_price = None
    resolved_url = link
    page_text = ""
    try:
        response = requests.get(link, headers=headers, allow_redirects=True, timeout=15)
        resolved_url = response.url or link
        page_text = response.text or ""
        meta_title = extract_meta_content(page_text, "og:title", "twitter:title")
        if meta_title:
            page_title = clean_generic_title(source, meta_title, resolved_url) or ""
            if page_title and not (source == "jd" and is_generic_jd_title(page_title)):
                title = page_title
        if not title:
            match = re.search(r"<title[^>]*>(.*?)</title>", page_text, re.I | re.S)
            if match:
                page_title = clean_generic_title(source, html.unescape(re.sub(r"\s+", " ", match.group(1))).strip(), resolved_url)
                if page_title and not (source == "jd" and is_generic_jd_title(page_title)):
                    title = page_title
        image_url = extract_product_image(page_text, extract_meta_content(page_text, "og:image", "twitter:image"))
        min_price, max_price = extract_product_price(page_text)
    except Exception:
        pass
    original_parsed = urllib.parse.urlparse(link)
    parsed = urllib.parse.urlparse(resolved_url)
    original_qs = urllib.parse.parse_qs(original_parsed.query)
    qs = urllib.parse.parse_qs(parsed.query)
    product_id = None
    if source == "taobao":
        product_id = extract_taobao_item_id(link, resolved_url, page_text)
    elif source == "jd":
        product_id = extract_jd_sku_id(link, resolved_url, page_text)
    if not product_id:
        product_id = str(abs(hash(resolved_url or link)) % 9000000000000000000 + 1000000000000000000)
    if source == "jd" and product_id and str(product_id).isdigit():
        jd_title, jd_image_url, jd_min_price, jd_max_price, jd_page_text = fetch_jd_mobile_detail(product_id, headers)
        if jd_title and not is_generic_jd_title(jd_title) and re.search(r"\u5145\u7535\u5b9d|\u79fb\u52a8\u7535\u6e90|\u5145\u7535\u5668|\u4e09\u5408\u4e00", jd_title):
            title = jd_title
        if jd_image_url and not image_url:
            image_url = jd_image_url
        if jd_min_price is not None:
            min_price = jd_min_price
            max_price = jd_max_price
        if jd_page_text and len(jd_page_text) > len(page_text or ""):
            page_text = jd_page_text
        if resolved_url == link or "limit" in resolved_url.lower():
            resolved_url = f"https://item.m.jd.com/product/{product_id}.html"
    if not title:
        title = {"taobao": "淘宝商品", "jd": "京东商品"}.get(source, "未命名商品")
    title = clean_share_product_title(title)
    brand_name = infer_brand(title)
    return {
        "product_id": str(product_id),
        "product_url": link,
        "resolved_url": resolved_url,
        "title": title[:500],
        "brand_name": brand_name,
        "category": infer_category(title),
        "shop_name": "",
        "min_price": min_price,
        "max_price": max_price,
        "sales_count": None,
        "image_url": image_url,
        "source": source,
        "parsed_at": int(time.time()),
    }


@app.get("/api/health")
def health():
    return jsonify({"ok": True})


@app.get("/api/auth/me")
def auth_me():
    return jsonify({"ok": True, "user": public_user(current_user())})


@app.post("/api/auth/register")
def auth_register():
    body = request.get_json(silent=True) or {}
    username = re.sub(r"\s+", "", body.get("username") or "")
    password = body.get("password") or ""
    invite_code = (body.get("invite_code") or "").strip()
    if not re.match(r"^[A-Za-z0-9_\u4e00-\u9fa5.-]{2,40}$", username):
        return jsonify({"ok": False, "message": "用户名需为2-40位，可用中文、字母、数字、下划线。"}), 400
    if len(password) < 6:
        return jsonify({"ok": False, "message": "密码至少6位。"}), 400
    if not invite_code:
        return jsonify({"ok": False, "message": "请输入邀请码。"}), 400

    ensure_schema()
    with db() as conn:
        try:
            conn.begin()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT code, max_uses, used_count, is_active
                    FROM member_invite_codes
                    WHERE code = %s
                    FOR UPDATE
                    """,
                    (invite_code,),
                )
                invite = cur.fetchone()
                if not invite or not invite["is_active"] or invite["used_count"] >= invite["max_uses"]:
                    conn.rollback()
                    return jsonify({"ok": False, "message": "邀请码无效或已用完。"}), 400
                cur.execute("SELECT id FROM member_users WHERE username = %s", (username,))
                if cur.fetchone():
                    conn.rollback()
                    return jsonify({"ok": False, "message": "用户名已存在。"}), 400
                cur.execute(
                    """
                    INSERT INTO member_users (username, password_hash, invite_code, last_login_at)
                    VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                    """,
                    (username, generate_password_hash(password), invite_code),
                )
                user_id = cur.lastrowid
                member_no = generate_member_no(cur, 5)
                cur.execute(
                    "UPDATE member_users SET member_no = %s, nickname = %s WHERE id = %s",
                    (member_no, f"用户昵称{member_no}", user_id),
                )
                cur.execute(
                    "UPDATE member_invite_codes SET used_count = used_count + 1 WHERE code = %s",
                    (invite_code,),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    session["user_id"] = user_id
    return jsonify({"ok": True, "user": {"id": str(user_id), "member_no": member_no, "username": username, "nickname": f"用户昵称{member_no}", "display_name": f"用户昵称{member_no}", "role": "user"}})


@app.post("/api/auth/login")
def auth_login():
    body = request.get_json(silent=True) or {}
    username = re.sub(r"\s+", "", body.get("username") or "")
    password = body.get("password") or ""
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, member_no, username, nickname, avatar_url, role, level_name, points, contribution_value,
                       total_purchase_amount, status, douyin_id, wechat_id, mobile, city, district, shipping_address,
                       password_hash, created_at, last_login_at
                FROM member_users WHERE username = %s
                """,
                (username,),
            )
            user = cur.fetchone()
            if not user or not check_password_hash(user["password_hash"], password):
                return jsonify({"ok": False, "message": "用户名或密码错误。"}), 400
            cur.execute("UPDATE member_users SET last_login_at = CURRENT_TIMESTAMP WHERE id = %s", (user["id"],))
    session["user_id"] = user["id"]
    return jsonify({"ok": True, "user": public_user(user)})


@app.post("/api/auth/logout")
def auth_logout():
    session.pop("user_id", None)
    return jsonify({"ok": True})


@app.post("/api/member/profile")
def update_member_profile():
    user, error = require_user()
    if error:
        return error
    nickname = re.sub(r"\s+", " ", request.form.get("nickname") or "").strip()
    mobile = re.sub(r"\s+", "", request.form.get("mobile") or "").strip()
    city = re.sub(r"\s+", " ", request.form.get("city") or "").strip()
    district = re.sub(r"\s+", " ", request.form.get("district") or "").strip()
    shipping_address = re.sub(r"\s+", " ", request.form.get("shipping_address") or "").strip()
    if not nickname:
        nickname = user.get("nickname") or f"用户昵称{user.get('member_no') or fallback_member_no(user)}"
    if len(nickname) < 2 or len(nickname) > 40:
        return jsonify({"ok": False, "message": "昵称需要 2-40 个字。"}), 400
    if mobile and not re.match(r"^[0-9+\- ]{6,30}$", mobile):
        return jsonify({"ok": False, "message": "手机号格式不正确。"}), 400
    if len(city) > 80 or len(district) > 80:
        return jsonify({"ok": False, "message": "城市或地区名称过长。"}), 400
    if len(shipping_address) > 255:
        return jsonify({"ok": False, "message": "收货地址最多 255 个字。"}), 400
    avatar_url = None
    avatar = request.files.get("avatar")
    if avatar and avatar.filename:
        ext = Path(secure_filename(avatar.filename)).suffix.lower()
        if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
            return jsonify({"ok": False, "message": "头像只支持 JPG、PNG 或 WEBP。"}), 400
        AVATAR_UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
        filename = f"{user['id']}_{uuid.uuid4().hex}{ext}"
        avatar.save(AVATAR_UPLOAD_ROOT / filename)
        avatar_url = f"/uploads/member-avatars/{filename}"

    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id FROM member_users
                WHERE nickname = %s AND id <> %s
                LIMIT 1
                """,
                (nickname, user["id"]),
            )
            if cur.fetchone():
                return jsonify({"ok": False, "message": "这个昵称已经被使用，请换一个昵称。"}), 400
            updates = []
            params = []
            updates.append("nickname = %s")
            params.append(nickname)
            for field, value in [
                ("mobile", mobile),
                ("city", city),
                ("district", district),
                ("shipping_address", shipping_address),
            ]:
                updates.append(f"{field} = %s")
                params.append(value)
            if avatar_url:
                updates.append("avatar_url = %s")
                params.append(avatar_url)
            if updates:
                params.append(user["id"])
                try:
                    cur.execute(f"UPDATE member_users SET {', '.join(updates)} WHERE id = %s", params)
                except pymysql.err.IntegrityError:
                    return jsonify({"ok": False, "message": "这个昵称已经被使用，请换一个昵称。"}), 400
            cur.execute(
                """
                SELECT id, member_no, username, nickname, avatar_url, role, level_name, points, contribution_value,
                       total_purchase_amount, status, douyin_id, wechat_id, mobile, city, district, shipping_address,
                       created_at, last_login_at
                FROM member_users WHERE id = %s
                """,
                (user["id"],),
            )
            fresh_user = cur.fetchone()
    return jsonify({"ok": True, "user": public_user(fresh_user)})


def address_payload():
    body = request.get_json(silent=True) or {}
    receiver_name = re.sub(r"\s+", " ", body.get("receiver_name") or "").strip()
    mobile = re.sub(r"\D+", "", body.get("mobile") or "")
    province = re.sub(r"\s+", " ", body.get("province") or "").strip()
    city = re.sub(r"\s+", " ", body.get("city") or "").strip()
    district = re.sub(r"\s+", " ", body.get("district") or "").strip()
    street = re.sub(r"\s+", " ", body.get("street") or "").strip()
    detail_address = re.sub(r"\s+", " ", body.get("detail_address") or "").strip()
    address_label = re.sub(r"\s+", " ", body.get("address_label") or "").strip()[:40]
    latitude = body.get("latitude")
    longitude = body.get("longitude")
    is_default = 1 if body.get("is_default") else 0
    if not receiver_name or len(receiver_name) > 80:
        return None, "请填写收货人姓名。"
    if not re.match(r"^1[3-9]\d{9}$", mobile):
        return None, "请填写正确的 11 位中国手机号。"
    if not city or not district:
        return None, "请选择城市和地区。"
    if not detail_address or len(detail_address) > 255:
        return None, "请填写详细地址，最多 255 个字。"
    try:
        latitude = Decimal(str(latitude)) if latitude not in (None, "") else None
        longitude = Decimal(str(longitude)) if longitude not in (None, "") else None
    except Exception:
        latitude = None
        longitude = None
    return {
        "receiver_name": receiver_name,
        "mobile": mobile,
        "province": province,
        "city": city,
        "district": district,
        "street": street,
        "detail_address": detail_address,
        "address_label": address_label,
        "latitude": latitude,
        "longitude": longitude,
        "is_default": is_default,
    }, None


@app.get("/api/member/addresses")
def member_addresses():
    user, error = require_user()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, receiver_name, mobile, province, city, district, street,
                       detail_address, address_label, latitude, longitude, is_default, created_at, updated_at
                FROM member_addresses
                WHERE user_id = %s
                ORDER BY is_default DESC, updated_at DESC, id DESC
                """,
                (user["id"],),
            )
            rows = cur.fetchall()
    for row in rows:
        row["id"] = str(row["id"])
        row["is_default"] = bool(row.get("is_default"))
    return jsonify({"ok": True, "addresses": stringify_many(rows)})


@app.post("/api/member/addresses")
def save_member_address():
    user, error = require_user()
    if error:
        return error
    payload, message = address_payload()
    if message:
        return jsonify({"ok": False, "message": message}), 400
    body = request.get_json(silent=True) or {}
    address_id = body.get("id")
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS total FROM member_addresses WHERE user_id = %s", (user["id"],))
            has_addresses = int((cur.fetchone() or {}).get("total") or 0) > 0
            if not has_addresses:
                payload["is_default"] = 1
            if payload["is_default"]:
                cur.execute("UPDATE member_addresses SET is_default = 0 WHERE user_id = %s", (user["id"],))
            if address_id:
                cur.execute(
                    """
                    UPDATE member_addresses
                    SET receiver_name=%s, mobile=%s, province=%s, city=%s, district=%s,
                        street=%s, detail_address=%s, address_label=%s, latitude=%s, longitude=%s, is_default=%s
                    WHERE id=%s AND user_id=%s
                    """,
                    (
                        payload["receiver_name"], payload["mobile"], payload["province"],
                        payload["city"], payload["district"], payload["street"],
                        payload["detail_address"], payload["address_label"], payload["latitude"], payload["longitude"], payload["is_default"],
                        int(address_id), user["id"],
                    ),
                )
                if cur.rowcount == 0:
                    return jsonify({"ok": False, "message": "地址不存在或无权修改。"}), 404
            else:
                cur.execute(
                    """
                    INSERT INTO member_addresses
                      (user_id, receiver_name, mobile, province, city, district, street,
                       detail_address, address_label, latitude, longitude, is_default)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    (
                        user["id"], payload["receiver_name"], payload["mobile"], payload["province"],
                        payload["city"], payload["district"], payload["street"],
                        payload["detail_address"], payload["address_label"], payload["latitude"], payload["longitude"], payload["is_default"],
                    ),
                )
                address_id = cur.lastrowid
            if not payload["is_default"]:
                cur.execute(
                    "SELECT id FROM member_addresses WHERE user_id=%s AND is_default=1 LIMIT 1",
                    (user["id"],),
                )
                if not cur.fetchone():
                    cur.execute(
                        "UPDATE member_addresses SET is_default=1 WHERE user_id=%s ORDER BY updated_at DESC, id DESC LIMIT 1",
                        (user["id"],),
                    )
    return jsonify({"ok": True, "id": str(address_id)})


@app.delete("/api/member/addresses/<address_id>")
def delete_member_address(address_id):
    user, error = require_user()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT is_default FROM member_addresses WHERE id=%s AND user_id=%s",
                (int(address_id), user["id"]),
            )
            row = cur.fetchone()
            if not row:
                return jsonify({"ok": False, "message": "地址不存在。"}), 404
            was_default = bool(row.get("is_default"))
            cur.execute("DELETE FROM member_addresses WHERE id=%s AND user_id=%s", (int(address_id), user["id"]))
            if was_default:
                cur.execute(
                    "UPDATE member_addresses SET is_default=1 WHERE user_id=%s ORDER BY updated_at DESC, id DESC LIMIT 1",
                    (user["id"],),
                )
    return jsonify({"ok": True})


@app.post("/api/member/orders")
def submit_member_order():
    user, error = require_user()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    order_no = (body.get("order_no") or "").strip()
    proof_link = (body.get("proof_link") or "").strip()
    platform = (body.get("purchase_platform") or "douyin").strip()[:50]
    referrer_member_no = body.get("referrer_member_no") or body.get("share_member_no")
    purchase_time = (body.get("purchase_time") or "").strip() or None
    product_id = body.get("product_id")
    referrer_member_no = body.get("referrer_member_no") or body.get("share_member_no")
    try:
        amount = Decimal(str(body.get("purchase_amount") or "0"))
    except Exception:
        amount = Decimal("0")
    if not order_no and not proof_link:
        return jsonify({"ok": False, "message": "订单编号或购物链接至少填写一个。"}), 400
    if amount <= 0:
        return jsonify({"ok": False, "message": "购买金额必须大于0。"}), 400
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            referrer_user_id = resolve_referrer_user_id(cur, user["id"], referrer_member_no)
            try:
                cur.execute(
                    """
                    INSERT INTO member_orders
                      (user_id, product_id, order_no, purchase_amount, purchase_platform, purchase_time, proof_link, referrer_user_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        user["id"],
                        int(product_id) if product_id else None,
                        order_no or None,
                        amount,
                        platform,
                        purchase_time,
                        proof_link,
                        referrer_user_id,
                    ),
                )
            except pymysql.err.IntegrityError:
                return jsonify({"ok": False, "message": "这个订单编号已经提交过。"}), 400
    return jsonify({"ok": True, "message": "订单已提交，等待管理员审核。"})


@app.post("/api/products/<product_id>/purchase-proof")
def upload_purchase_proof(product_id):
    user, error = require_user()
    if error:
        return error
    file = request.files.get("proof")
    if not file or not file.filename:
        return jsonify({"ok": False, "message": "请先上传购买凭证截图。"}), 400
    ext = Path(secure_filename(file.filename)).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        return jsonify({"ok": False, "message": "只支持 JPG、PNG、WebP 购买凭证截图。"}), 400

    ORDER_PROOF_ROOT.mkdir(parents=True, exist_ok=True)
    filename = f"{product_id}_{uuid.uuid4().hex}{ext}"
    path = ORDER_PROOF_ROOT / filename
    file.save(path)
    proof_link = f"/uploads/order-proofs/{filename}"

    text, engine, ocr_error = ocr_screenshot_text(path)
    order_no = extract_order_no_from_text(text)
    paid_amount = extract_paid_amount_from_text(text)

    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT product_id, title, brand_name, category, source FROM douyin_products WHERE product_id = %s",
                (int(product_id),),
            )
            product = cur.fetchone()
    if not product:
        return jsonify({"ok": False, "message": "商品不存在。"}), 404
    product_matched, matched_keywords = product_match_from_text(text, product)

    if not order_no:
        return jsonify({
            "ok": False,
            "message": "没有识别到订单编号，请上传带有订单编号的购买截图。",
            "ocr_engine": engine,
            "ocr_error": ocr_error,
            "proof_link": proof_link,
        }), 400
    if not paid_amount:
        return jsonify({
            "ok": False,
            "message": "没有识别到实付款金额，请上传能看到实付款金额的购买截图。",
            "order_no": order_no,
            "ocr_engine": engine,
            "proof_link": proof_link,
        }), 400
    if not product_matched:
        return jsonify({
            "ok": False,
            "message": "这张购买截图没有识别到当前商品信息，请上传这个产品对应的购买截图。",
            "order_no": order_no,
            "purchase_amount": str(paid_amount),
            "ocr_engine": engine,
            "proof_link": proof_link,
        }), 400

    return jsonify({
        "ok": True,
        "message": "已识别购买凭证，请确认订单编号、实付款和商品信息是否正确。",
        "order_no": order_no,
        "purchase_amount": str(paid_amount),
        "proof_link": proof_link,
        "ocr_engine": engine,
        "product_matched": product_matched,
        "matched_keywords": matched_keywords,
    })


@app.post("/api/products/<product_id>/purchase-proof/confirm")
def confirm_purchase_proof(product_id):
    user, error = require_user()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    order_no = (body.get("order_no") or "").strip()
    proof_link = (body.get("proof_link") or "").strip()
    platform = (body.get("purchase_platform") or "douyin").strip()[:50]
    if not order_no or not proof_link:
        return jsonify({"ok": False, "message": "请先上传截图并完成 OCR 识别。"}), 400
    if not proof_link.startswith("/uploads/order-proofs/"):
        return jsonify({"ok": False, "message": "购买凭证地址不正确，请重新上传截图。"}), 400
    try:
        amount = Decimal(str(body.get("purchase_amount") or "0"))
    except Exception:
        amount = Decimal("0")
    if amount <= 0:
        return jsonify({"ok": False, "message": "实付款金额识别异常，请重新上传能看到实付款的截图。"}), 400

    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            referrer_user_id = resolve_referrer_user_id(cur, user["id"], referrer_member_no)
            try:
                cur.execute(
                    """
                    INSERT INTO member_orders
                      (user_id, product_id, order_no, purchase_amount, purchase_platform, proof_link, referrer_user_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (user["id"], int(product_id), order_no, amount, platform, proof_link, referrer_user_id),
                )
            except pymysql.err.IntegrityError:
                return jsonify({"ok": False, "message": "这个订单编号已经提交过，系统已按订单编号判断为重复购买凭证。", "order_no": order_no}), 400
            cur.execute(
                """
                SELECT COUNT(*) AS purchase_count,
                       COALESCE(SUM(purchase_amount), 0) AS total_amount,
                       SUM(CASE WHEN status = 'certified' THEN 1 ELSE 0 END) AS certified_count,
                       SUM(CASE WHEN status IN ('pending', 'ai_passed') THEN 1 ELSE 0 END) AS pending_count
                FROM member_orders
                WHERE user_id = %s AND product_id = %s
                """,
                (user["id"], int(product_id)),
            )
            summary = cur.fetchone()
    summary["total_amount"] = str(summary.get("total_amount") or "0.00")
    summary["total_contribution_points"] = purchase_contribution_points(summary.get("total_amount"))
    return jsonify({"ok": True, "message": "购买凭证已提交，等待管理员审核。", "summary": stringify_row(summary)})


@app.get("/api/products/<product_id>/my-orders")
def product_my_orders(product_id):
    user, error = require_user()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT o.id, o.product_id, o.order_no, o.purchase_amount, o.purchase_platform,
                       o.purchase_time, o.proof_link, o.status, o.review_note, o.created_at,
                       p.title, p.brand_name, p.image_url, p.category, p.source
                FROM member_orders o
                LEFT JOIN douyin_products p ON p.product_id = o.product_id
                WHERE o.user_id = %s AND o.product_id = %s
                ORDER BY o.created_at DESC
                LIMIT 50
                """,
                (user["id"], int(product_id)),
            )
            rows = cur.fetchall()
            cur.execute(
                """
                SELECT COUNT(*) AS purchase_count,
                       COALESCE(SUM(purchase_amount), 0) AS total_amount,
                       SUM(CASE WHEN status = 'certified' THEN 1 ELSE 0 END) AS certified_count,
                       SUM(CASE WHEN status IN ('pending', 'ai_passed') THEN 1 ELSE 0 END) AS pending_count
                FROM member_orders
                WHERE user_id = %s AND product_id = %s
                """,
                (user["id"], int(product_id)),
            )
            summary = cur.fetchone()
    for row in rows:
        row["id"] = str(row["id"])
        row["product_id"] = str(row["product_id"]) if row.get("product_id") else ""
        row["purchase_amount"] = str(row.get("purchase_amount") or "0.00")
        row["contribution_points"] = purchase_contribution_points(row.get("purchase_amount"))
    summary["total_amount"] = str(summary.get("total_amount") or "0.00")
    summary["total_contribution_points"] = purchase_contribution_points(summary.get("total_amount"))
    return jsonify({"ok": True, "orders": rows, "summary": stringify_row(summary)})


@app.get("/api/products/<product_id>/orders")
def product_public_orders(product_id):
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT o.id, o.product_id, o.order_no, o.purchase_amount, o.purchase_platform,
                       o.purchase_time, o.proof_link, o.status, o.review_note, o.created_at,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no)) AS display_name,
                       p.title, p.brand_name, p.image_url, p.category, p.source
                FROM member_orders o
                LEFT JOIN member_users u ON u.id = o.user_id
                LEFT JOIN douyin_products p ON p.product_id = o.product_id
                WHERE o.product_id = %s
                ORDER BY o.created_at DESC
                LIMIT 100
                """,
                (int(product_id),),
            )
            rows = cur.fetchall()
            cur.execute(
                """
                SELECT COUNT(*) AS purchase_count,
                       COALESCE(SUM(purchase_amount), 0) AS total_amount,
                       SUM(CASE WHEN status = 'certified' THEN 1 ELSE 0 END) AS certified_count,
                       SUM(CASE WHEN status IN ('pending', 'ai_passed') THEN 1 ELSE 0 END) AS pending_count
                FROM member_orders
                WHERE product_id = %s
                """,
                (int(product_id),),
            )
            summary = cur.fetchone()
    for row in rows:
        row["id"] = str(row["id"])
        row["product_id"] = str(row["product_id"]) if row.get("product_id") else ""
        row["purchase_amount"] = str(row.get("purchase_amount") or "0.00")
        row["order_no_masked"] = mask_order_no(row.get("order_no"))
        row.pop("order_no", None)
        row["contribution_points"] = purchase_contribution_points(row.get("purchase_amount"))
    summary["total_amount"] = str(summary.get("total_amount") or "0.00")
    summary["total_contribution_points"] = purchase_contribution_points(summary.get("total_amount"))
    return jsonify({"ok": True, "orders": stringify_many(rows), "summary": stringify_row(summary)})


@app.get("/api/products/<product_id>/survey")
def product_my_survey(product_id):
    user, error = require_user()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.*, p.title, p.brand_name, p.image_url, p.category, p.source,
                       CASE
                         WHEN EXISTS (
                           SELECT 1 FROM member_product_likes l
                           WHERE l.user_id = s.user_id AND l.product_id = s.product_id
                         )
                         THEN 1 ELSE 0
                       END AS has_product_like,
                       CASE
                         WHEN EXISTS (
                           SELECT 1 FROM member_orders o
                           WHERE o.user_id = s.user_id AND o.product_id = s.product_id
                         )
                         THEN 1 ELSE 0
                       END AS has_purchase_proof,
                       CASE
                         WHEN s.liked = 'like'
                          AND EXISTS (
                            SELECT 1 FROM member_product_likes l
                            WHERE l.user_id = s.user_id AND l.product_id = s.product_id
                          )
                          AND EXISTS (
                            SELECT 1 FROM member_orders o
                            WHERE o.user_id = s.user_id AND o.product_id = s.product_id
                          )
                         THEN 1 ELSE 0
                       END AS certificate_eligible
                FROM product_surveys s
                LEFT JOIN douyin_products p ON p.product_id = s.product_id
                WHERE s.user_id = %s AND s.product_id = %s
                LIMIT 1
                """,
                (user["id"], int(product_id)),
            )
            survey = cur.fetchone()
    return jsonify({"ok": True, "survey": stringify_row(survey) if survey else None})


@app.get("/api/products/<product_id>/survey-progress")
def product_survey_progress(product_id):
    user, error = require_user()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT progress_json, updated_at
                FROM product_survey_progress
                WHERE user_id = %s AND product_id = %s
                LIMIT 1
                """,
                (user["id"], int(product_id)),
            )
            row = cur.fetchone()
    if not row:
        return jsonify({"ok": True, "progress": None})
    try:
        progress = json.loads(row.get("progress_json") or "{}")
    except Exception:
        progress = {}
    progress["server_updated_at"] = row.get("updated_at")
    return jsonify({"ok": True, "progress": stringify_row(progress)})


@app.post("/api/products/<product_id>/survey-progress")
def save_product_survey_progress(product_id):
    user, error = require_user()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    progress = body.get("progress")
    if not isinstance(progress, dict):
        return jsonify({"ok": False, "message": "调查进度格式不正确。"}), 400
    state = progress.get("state") if isinstance(progress.get("state"), dict) else {}
    liked = (state.get("liked") or "").strip() or None
    purchased_current = (state.get("purchased_current") or "").strip() or None
    purchase_proof_choice = (state.get("purchase_proof_choice") or "").strip() or None
    experience = (progress.get("experience") or "").strip() or None
    preferred_product = (progress.get("preferred_product") or "").strip() or None
    competitor_purchased = (state.get("competitor_purchased") or "").strip() or None
    competitor_proof = progress.get("competitor_proof") if isinstance(progress.get("competitor_proof"), dict) else {}
    competitor_proof_link = (competitor_proof.get("proof_link") or "").strip() or None
    competitor_order_no = (competitor_proof.get("order_no") or "").strip() or None
    would_watch_live = (state.get("would_watch_live") or "").strip() or None
    try:
        competitor_amount = Decimal(str(competitor_proof.get("purchase_amount") or "0")) if competitor_proof.get("purchase_amount") else None
    except Exception:
        competitor_amount = None
    progress_json = json.dumps(progress, ensure_ascii=False)
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO product_survey_progress
                  (user_id, product_id, liked, purchased_current, purchase_proof_choice,
                   experience, preferred_product, competitor_purchased, competitor_proof_link,
                   competitor_order_no, competitor_purchase_amount, would_watch_live, progress_json)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                  liked = VALUES(liked),
                  purchased_current = VALUES(purchased_current),
                  purchase_proof_choice = VALUES(purchase_proof_choice),
                  experience = VALUES(experience),
                  preferred_product = VALUES(preferred_product),
                  competitor_purchased = VALUES(competitor_purchased),
                  competitor_proof_link = VALUES(competitor_proof_link),
                  competitor_order_no = VALUES(competitor_order_no),
                  competitor_purchase_amount = VALUES(competitor_purchase_amount),
                  would_watch_live = VALUES(would_watch_live),
                  progress_json = VALUES(progress_json)
                """,
                (
                    user["id"],
                    int(product_id),
                    liked,
                    purchased_current,
                    purchase_proof_choice,
                    experience,
                    preferred_product,
                    competitor_purchased,
                    competitor_proof_link,
                    competitor_order_no,
                    competitor_amount,
                    would_watch_live,
                    progress_json,
                ),
            )
        conn.commit()
    return jsonify({"ok": True})


@app.post("/api/products/<product_id>/survey/competitor-proof")
def upload_survey_competitor_proof(product_id):
    user, error = require_user()
    if error:
        return error
    file = request.files.get("proof")
    if not file or not file.filename:
        return jsonify({"ok": False, "message": "请先上传其他同类产品的购物凭证截图。"}), 400
    ext = Path(secure_filename(file.filename)).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        return jsonify({"ok": False, "message": "只支持 JPG、PNG、WebP 购物凭证截图。"}), 400

    ORDER_PROOF_ROOT.mkdir(parents=True, exist_ok=True)
    filename = f"competitor_{product_id}_{uuid.uuid4().hex}{ext}"
    path = ORDER_PROOF_ROOT / filename
    file.save(path)
    proof_link = f"/uploads/order-proofs/{filename}"

    text, engine, ocr_error = ocr_screenshot_text(path)
    order_no = extract_order_no_from_text(text)
    paid_amount = extract_paid_amount_from_text(text)
    return jsonify({
        "ok": True,
        "message": "竞争品牌购物凭证已上传，可继续完成调查反馈。",
        "proof_link": proof_link,
        "order_no": order_no or "",
        "purchase_amount": str(paid_amount) if paid_amount else "",
        "purchase_platform": "竞争品牌购物凭证",
        "ocr_engine": engine,
        "ocr_error": ocr_error,
    })


@app.post("/api/products/<product_id>/survey")
def submit_product_survey(product_id):
    user, error = require_user()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    try:
        survey_version = max(int(body.get("survey_version") or PRODUCT_SURVEY_VERSION), PRODUCT_SURVEY_VERSION)
    except Exception:
        survey_version = PRODUCT_SURVEY_VERSION
    liked = (body.get("liked") or "").strip()
    purchased_current = (body.get("purchased_current") or "").strip() or None
    experience = (body.get("experience") or "").strip()
    preferred_product = (body.get("preferred_product") or "").strip()
    competitor_purchased = (body.get("competitor_purchased") or "").strip() or None
    competitor_proof_link = (body.get("competitor_proof_link") or "").strip() or None
    competitor_order_no = (body.get("competitor_order_no") or "").strip() or None
    would_watch_live = (body.get("would_watch_live") or "").strip()
    try:
        competitor_amount = Decimal(str(body.get("competitor_purchase_amount") or "0")) if body.get("competitor_purchase_amount") else None
    except Exception:
        competitor_amount = None

    if liked not in {"like", "dislike"}:
        return jsonify({"ok": False, "message": "请选择你是否喜欢这个产品。"}), 400
    if liked == "like":
        if purchased_current not in {"yes", "no", "skip"}:
            return jsonify({"ok": False, "message": "请选择是否购买过这个产品。"}), 400
        if not experience:
            return jsonify({"ok": False, "message": "请分享一下你使用或看待这个产品的感受。"}), 400
    if liked == "dislike":
        if not preferred_product:
            return jsonify({"ok": False, "message": "请填写你喜欢的同类型产品。"}), 400
        if competitor_purchased not in {"yes", "no"}:
            return jsonify({"ok": False, "message": "请选择是否有其他同类产品的购物凭证。"}), 400
    if would_watch_live not in {"yes", "maybe", "no"}:
        return jsonify({"ok": False, "message": "请选择如果我们直播卖这个产品，你是否会关注。"}), 400

    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT product_id, title, category FROM douyin_products WHERE product_id = %s",
                (int(product_id),),
            )
            product = cur.fetchone()
            if not product:
                return jsonify({"ok": False, "message": "商品不存在。"}), 404
            cur.execute(
                "SELECT id, certificate_no, survey_version, completed_count FROM product_surveys WHERE user_id = %s AND product_id = %s",
                (user["id"], int(product_id)),
            )
            existing = cur.fetchone()
            certificate_no = existing["certificate_no"] if existing else f"XF-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8].upper()}"
            previous_version = int(existing.get("survey_version") or 0) if existing else 0
            previous_count = int(existing.get("completed_count") or 0) if existing else 0
            completed_count = previous_count + 1 if not existing or previous_version < survey_version else max(previous_count, 1)
            cur.execute(
                """
                INSERT INTO product_surveys
                  (user_id, product_id, liked, purchased_current, experience, preferred_product,
                   competitor_purchased, competitor_proof_link, competitor_order_no,
                   competitor_purchase_amount, competitor_purchase_platform, would_watch_live,
                   certificate_no, survey_version, completed_count, product_category)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                  liked = VALUES(liked),
                  purchased_current = VALUES(purchased_current),
                  experience = VALUES(experience),
                  preferred_product = VALUES(preferred_product),
                  competitor_purchased = VALUES(competitor_purchased),
                  competitor_proof_link = VALUES(competitor_proof_link),
                  competitor_order_no = VALUES(competitor_order_no),
                  competitor_purchase_amount = VALUES(competitor_purchase_amount),
                  competitor_purchase_platform = VALUES(competitor_purchase_platform),
                  would_watch_live = VALUES(would_watch_live),
                  survey_version = VALUES(survey_version),
                  completed_count = VALUES(completed_count),
                  product_category = VALUES(product_category)
                """,
                (
                    user["id"],
                    int(product_id),
                    liked,
                    purchased_current,
                    experience or None,
                    preferred_product or None,
                    competitor_purchased,
                    competitor_proof_link,
                    competitor_order_no,
                    competitor_amount,
                    "竞争品牌购物凭证",
                    would_watch_live,
                    certificate_no,
                    survey_version,
                    completed_count,
                    product.get("category"),
                ),
            )
            cur.execute(
                """
                SELECT s.*, p.title, p.brand_name, p.image_url, p.category, p.source,
                       CASE
                         WHEN EXISTS (
                           SELECT 1 FROM member_product_likes l
                           WHERE l.user_id = s.user_id AND l.product_id = s.product_id
                         )
                         THEN 1 ELSE 0
                       END AS has_product_like,
                       CASE
                         WHEN EXISTS (
                           SELECT 1 FROM member_orders o
                           WHERE o.user_id = s.user_id AND o.product_id = s.product_id
                         )
                         THEN 1 ELSE 0
                       END AS has_purchase_proof,
                       CASE
                         WHEN s.liked = 'like'
                          AND EXISTS (
                            SELECT 1 FROM member_product_likes l
                            WHERE l.user_id = s.user_id AND l.product_id = s.product_id
                          )
                          AND EXISTS (
                            SELECT 1 FROM member_orders o
                            WHERE o.user_id = s.user_id AND o.product_id = s.product_id
                          )
                         THEN 1 ELSE 0
                       END AS certificate_eligible
                FROM product_surveys s
                LEFT JOIN douyin_products p ON p.product_id = s.product_id
                WHERE s.user_id = %s AND s.product_id = %s
                LIMIT 1
                """,
                (user["id"], int(product_id)),
            )
            survey = cur.fetchone()
            cur.execute(
                "DELETE FROM product_survey_progress WHERE user_id = %s AND product_id = %s",
                (user["id"], int(product_id)),
            )
        conn.commit()
    return jsonify({"ok": True, "message": "调查反馈已提交，感谢你支持产品开发。", "survey": stringify_row(survey)})


@app.get("/api/certificates/<certificate_no>")
def certificate_lookup(certificate_no):
    cert_no = (certificate_no or "").strip()
    if not cert_no:
        return jsonify({"ok": False, "message": "请填写证书编号。"}), 400
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.certificate_no, s.certificate_title, s.product_category,
                       s.survey_version, s.completed_count,
                       s.created_at, s.updated_at,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no)) AS display_name,
                       p.product_id, p.title, p.brand_name, p.category, p.source
                FROM product_surveys s
                JOIN member_users u ON u.id = s.user_id
                LEFT JOIN douyin_products p ON p.product_id = s.product_id
                WHERE s.certificate_no = %s
                  AND s.liked = 'like'
                  AND EXISTS (
                    SELECT 1 FROM member_product_likes l
                    WHERE l.user_id = s.user_id AND l.product_id = s.product_id
                  )
                  AND EXISTS (
                    SELECT 1 FROM member_orders o
                    WHERE o.user_id = s.user_id AND o.product_id = s.product_id
                  )
                LIMIT 1
                """,
                (cert_no,),
            )
            row = cur.fetchone()
    if not row:
        return jsonify({"ok": False, "message": "没有查询到这个证书编号。"}), 404
    return jsonify({"ok": True, "certificate": stringify_row(row)})


@app.post("/api/member/checkin")
def member_checkin():
    user, error = require_user()
    if error:
        return error
    note = ((request.get_json(silent=True) or {}).get("note") or "").strip()[:300]
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    """
                    INSERT INTO member_checkins (user_id, checkin_date, note, points)
                    VALUES (%s, CURRENT_DATE(), %s, 1)
                    """,
                    (user["id"], note),
                )
                cur.execute(
                    "UPDATE member_users SET points = points + 1, contribution_value = contribution_value + 1 WHERE id = %s",
                    (user["id"],),
                )
            except pymysql.err.IntegrityError:
                return jsonify({"ok": False, "message": "今天已经打卡过了。"}), 400
    return jsonify({"ok": True})


@app.get("/api/bonus/ranking")
def bonus_ranking():
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            stats = bonus_month_stats(cur, request.args.get("month"), limit=1000)
    return jsonify({"ok": True, **stats})


@app.get("/api/products")
def products():
    ensure_schema()
    user_id = session.get("user_id")
    scope = (request.args.get("scope") or "public").strip()
    channel = (request.args.get("channel") or "").strip()
    if channel == "home":
        public_filter = "p.recommend_home = 1"
    elif channel == "list":
        public_filter = "p.recommend_list = 1"
    else:
        public_filter = "(p.recommend_home = 1 OR p.recommend_list = 1)"
    filters = [public_filter]
    values = [user_id or 0]
    if scope == "accessible" and user_id:
        filters = [
            f"""
            (
              {public_filter}
              OR p.created_by_user_id = %s
              OR EXISTS (
                SELECT 1 FROM member_friendships f
                WHERE f.user_id = %s AND f.friend_user_id = p.created_by_user_id
              )
            )
            """
        ]
        values.extend([user_id, user_id])
    where_sql = "WHERE " + " AND ".join(filters)
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT p.product_id, p.product_url, p.title, p.brand_name, p.shop_name, p.min_price, p.max_price,
                       p.sales_count, p.image_url, p.resolved_url, p.category, p.source, p.created_by_user_id,
                       p.is_recommended, p.recommend_home, p.recommend_list, p.recommended_by_user_id, p.recommended_at,
                       COALESCE(NULLIF(creator.nickname, ''), CONCAT('用户昵称', creator.member_no), creator.username) AS creator_name,
                       creator.member_no AS creator_member_no,
                       COALESCE(NULLIF(recommender.nickname, ''), CONCAT('用户昵称', recommender.member_no), recommender.username) AS recommender_name,
                       recommender.member_no AS recommender_member_no,
                       (SELECT COUNT(*) FROM member_product_likes pl WHERE pl.product_id = p.product_id) AS liked_count,
                       (SELECT COUNT(DISTINCT mo.user_id) FROM member_orders mo WHERE mo.product_id = p.product_id) AS purchase_user_count,
                       (SELECT COUNT(*) FROM member_orders mo WHERE mo.product_id = p.product_id) AS purchase_proof_count,
                       p.created_at, p.updated_at,
                       CASE WHEN l.id IS NULL THEN 0 ELSE 1 END AS liked_by_me
                FROM douyin_products p
                LEFT JOIN member_product_likes l
                  ON l.product_id = p.product_id AND l.user_id = %s
                LEFT JOIN member_users creator ON creator.id = p.created_by_user_id
                LEFT JOIN member_users recommender ON recommender.id = p.recommended_by_user_id
                {where_sql}
                ORDER BY updated_at DESC
                LIMIT 200
                """,
                values,
            )
            rows = cur.fetchall()
    rows = stringify_many(rows)
    return jsonify({"ok": True, "products": rows})


@app.delete("/api/admin/products/<product_id>")
def admin_delete_product(product_id):
    admin, error = require_admin()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT product_id, title FROM douyin_products WHERE product_id = %s", (int(product_id),))
            product = cur.fetchone()
            if not product:
                return jsonify({"ok": False, "message": "商品不存在或已删除。"}), 404
            cur.execute("DELETE FROM douyin_comments WHERE product_id = %s", (int(product_id),))
            cur.execute("DELETE FROM member_product_likes WHERE product_id = %s", (int(product_id),))
            cur.execute("DELETE FROM member_purchase_feedback WHERE product_id = %s", (int(product_id),))
            cur.execute("DELETE FROM comment_screenshot_uploads WHERE product_id = %s", (int(product_id),))
            cur.execute("DELETE FROM comment_import_progress WHERE product_id = %s", (int(product_id),))
            cur.execute("DELETE c FROM product_true_share_comments c JOIN product_true_shares s ON s.id = c.share_id WHERE s.product_id = %s", (int(product_id),))
            cur.execute("DELETE l FROM product_true_share_likes l JOIN product_true_shares s ON s.id = l.share_id WHERE s.product_id = %s", (int(product_id),))
            cur.execute("DELETE FROM product_true_shares WHERE product_id = %s", (int(product_id),))
            cur.execute("UPDATE member_orders SET product_id = NULL WHERE product_id = %s", (int(product_id),))
            cur.execute("UPDATE member_contribution_logs SET product_id = NULL WHERE product_id = %s", (int(product_id),))
            cur.execute("DELETE FROM douyin_products WHERE product_id = %s", (int(product_id),))
    return jsonify({"ok": True, "message": "商品已删除。", "product_id": str(product_id)})


@app.get("/api/admin/products")
def admin_products():
    admin, error = require_admin()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.product_id, p.product_url, p.title, p.brand_name, p.shop_name, p.min_price, p.max_price,
                       p.sales_count, p.image_url, p.category, p.source, p.created_by_user_id, p.is_recommended,
                       p.recommend_home, p.recommend_list,
                       p.recommended_by_user_id, p.recommended_at,
                       p.created_at, p.updated_at,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no), u.username) AS creator_name,
                       u.member_no AS creator_member_no,
                       COALESCE(NULLIF(r.nickname, ''), CONCAT('用户昵称', r.member_no), r.username) AS recommender_name,
                       r.member_no AS recommender_member_no
                FROM douyin_products p
                LEFT JOIN member_users u ON u.id = p.created_by_user_id
                LEFT JOIN member_users r ON r.id = p.recommended_by_user_id
                ORDER BY (p.recommend_home + p.recommend_list + p.is_recommended) DESC, p.updated_at DESC
                LIMIT 500
                """
            )
            rows = stringify_many(cur.fetchall())
    return jsonify({"ok": True, "products": rows})


@app.post("/api/admin/products/<product_id>/recommend")
def admin_recommend_product(product_id):
    admin, error = require_admin()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    if "home" in body or "list" in body:
        recommend_home = 1 if body.get("home") else 0
        recommend_list = 1 if body.get("list") else 0
    else:
        legacy_recommended = 1 if body.get("recommended") else 0
        recommend_home = legacy_recommended
        recommend_list = legacy_recommended
    recommended = 1 if (recommend_home or recommend_list) else 0
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE douyin_products
                SET is_recommended = %s,
                    recommend_home = %s,
                    recommend_list = %s,
                    recommended_by_user_id = %s,
                    recommended_at = CASE WHEN %s = 1 THEN CURRENT_TIMESTAMP ELSE NULL END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE product_id = %s
                """,
                (recommended, recommend_home, recommend_list, admin["id"] if recommended else None, recommended, int(product_id)),
            )
            if cur.rowcount == 0:
                return jsonify({"ok": False, "message": "商品不存在。"}), 404
    return jsonify({"ok": True, "recommended": bool(recommended), "home": bool(recommend_home), "list": bool(recommend_list)})


@app.post("/api/products/preview")
def preview_product():
    body = request.get_json(silent=True) or {}
    try:
        product = parse_product(body.get("url", ""))
        if not product.get("image_url"):
            product["image_candidates"] = collect_product_image_candidates(
                product.get("title", ""),
                product.get("brand_name", ""),
                product.get("category", ""),
            )
        return jsonify({"ok": True, "product": product})
    except Exception as exc:
        return jsonify({"ok": False, "message": str(exc)}), 400


@app.post("/api/products/image-upload")
def upload_product_image():
    user, error = require_user()
    if error:
        return error
    file = request.files.get("image")
    if not file or not file.filename:
        return jsonify({"ok": False, "message": "请先选择商品图片"}), 400
    ext = Path(secure_filename(file.filename)).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        return jsonify({"ok": False, "message": "只支持 JPG、PNG、WEBP 图片"}), 400
    PRODUCT_IMAGE_ROOT.mkdir(parents=True, exist_ok=True)
    filename = f"{user['id']}_{uuid.uuid4().hex}{ext}"
    path = PRODUCT_IMAGE_ROOT / filename
    file.save(path)
    return jsonify({"ok": True, "image_url": f"/uploads/product-images/{filename}"})


@app.post("/api/products")
def create_product():
    user, error = require_user()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    product = body.get("product")
    if not product:
        try:
            product = parse_product(body.get("url", ""))
        except Exception as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400

    category = product.get("category") or infer_category(product.get("title", ""))
    brand_name = product.get("brand_name") or infer_brand(product.get("title", ""), product.get("shop_name", ""))
    image_url = sanitize_product_image_for_save(product.get("image_url") or "")
    product["category"] = category
    product["brand_name"] = brand_name
    product["image_url"] = image_url
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO douyin_products
                    (product_id, product_url, resolved_url, title, brand_name, shop_name, min_price, max_price, sales_count, image_url, category, source, created_by_user_id)
                VALUES
                    (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    product_url = VALUES(product_url),
                    resolved_url = COALESCE(NULLIF(VALUES(resolved_url), ''), resolved_url),
                    title = VALUES(title),
                    brand_name = VALUES(brand_name),
                    shop_name = COALESCE(NULLIF(VALUES(shop_name), ''), shop_name),
                    min_price = VALUES(min_price),
                    max_price = VALUES(max_price),
                    sales_count = VALUES(sales_count),
                    image_url = COALESCE(NULLIF(VALUES(image_url), ''), image_url),
                    category = VALUES(category),
                    created_by_user_id = COALESCE(created_by_user_id, VALUES(created_by_user_id)),
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    int(product["product_id"]),
                    product.get("product_url") or "",
                    product.get("resolved_url") or "",
                    product.get("title") or "",
                    brand_name,
                    product.get("shop_name") or "",
                    product.get("min_price"),
                    product.get("max_price"),
                    product.get("sales_count"),
                    image_url,
                    category,
                    product.get("source") or detect_source(product.get("product_url") or ""),
                    session.get("user_id"),
                ),
            )
    return jsonify({"ok": True, "product": product})


@app.post("/api/products/<product_id>/like")
def like_product(product_id):
    user, error = require_user()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    liked = bool(body.get("liked", True))
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            if liked:
                cur.execute(
                    """
                    INSERT IGNORE INTO member_product_likes (user_id, product_id)
                    VALUES (%s, %s)
                    """,
                    (user["id"], int(product_id)),
                )
            else:
                cur.execute(
                    "DELETE FROM member_product_likes WHERE user_id = %s AND product_id = %s",
                    (user["id"], int(product_id)),
                )
    return jsonify({"ok": True, "liked": liked})


@app.get("/api/products/<product_id>/engagement")
def product_engagement(product_id):
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                  (SELECT COUNT(*) FROM member_product_likes WHERE product_id = %s) AS liked_count,
                  (SELECT COUNT(DISTINCT user_id) FROM member_orders WHERE product_id = %s) AS purchase_user_count,
                  (SELECT COUNT(*) FROM member_orders WHERE product_id = %s) AS purchase_proof_count
                """,
                (int(product_id), int(product_id), int(product_id)),
            )
            stats = cur.fetchone() or {}
            cur.execute(
                """
                SELECT o.user_id,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no), u.username) AS display_name,
                       u.member_no,
                       u.avatar_url,
                       COUNT(*) AS proof_count,
                       COALESCE(SUM(o.purchase_amount), 0) AS total_amount,
                       SUM(CASE WHEN o.status = 'certified' THEN 1 ELSE 0 END) AS certified_count,
                       MAX(o.created_at) AS latest_at
                FROM member_orders o
                JOIN member_users u ON u.id = o.user_id
                WHERE o.product_id = %s
                GROUP BY o.user_id, u.nickname, u.member_no, u.username, u.avatar_url
                ORDER BY proof_count DESC, certified_count DESC, total_amount DESC, latest_at ASC
                LIMIT 10
                """,
                (int(product_id),),
            )
            ranking = cur.fetchall()
    return jsonify({"ok": True, "stats": stringify_row(stats), "ranking": stringify_many(ranking)})


@app.get("/api/products/<product_id>/true-shares")
def product_true_shares(product_id):
    ensure_schema()
    user_id = session.get("user_id")
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT created_by_user_id
                FROM douyin_products
                WHERE product_id = %s
                """,
                (int(product_id),),
            )
            product = cur.fetchone()
            if not product:
                return jsonify({"ok": False, "message": "商品不存在。"}), 404
            creator_id = product.get("created_by_user_id")
            cur.execute(
                """
                SELECT s.id, s.user_id, s.product_id, s.order_id, s.feeling, s.reason, s.status,
                       s.created_at, s.updated_at,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no), u.username) AS display_name,
                       u.member_no, u.avatar_url,
                       o.order_no, o.purchase_amount, o.status AS order_status,
                       COUNT(l.id) AS like_count,
                       (SELECT COUNT(*) FROM product_true_share_comments c WHERE c.share_id = s.id AND c.status = 'published') AS comment_count,
                       MAX(CASE WHEN l.user_id = %s THEN 1 ELSE 0 END) AS liked_by_me
                FROM product_true_shares s
                JOIN member_users u ON u.id = s.user_id
                JOIN member_orders o ON o.id = s.order_id
                LEFT JOIN product_true_share_likes l ON l.share_id = s.id
                WHERE s.product_id = %s AND s.status = 'published'
                GROUP BY s.id, s.user_id, s.product_id, s.order_id, s.feeling, s.reason, s.status,
                         s.created_at, s.updated_at, u.nickname, u.member_no, u.username, u.avatar_url,
                         o.order_no, o.purchase_amount, o.status
                ORDER BY like_count DESC, s.created_at DESC
                LIMIT 200
                """,
                (user_id or 0, int(product_id)),
            )
            shares = stringify_many(cur.fetchall())
            creator_shares = [row for row in shares if creator_id and str(row.get("user_id")) == str(creator_id)]
            cur.execute(
                """
                SELECT s.id, s.user_id, s.product_id, s.order_id, s.feeling, s.reason, s.status,
                       s.created_at, s.updated_at,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no), u.username) AS display_name,
                       u.member_no, u.avatar_url,
                       o.order_no, o.purchase_amount, o.status AS order_status,
                       COUNT(l.id) AS like_count,
                       (SELECT COUNT(*) FROM product_true_share_comments c WHERE c.share_id = s.id AND c.status = 'published') AS comment_count,
                       MAX(CASE WHEN l.user_id = %s THEN 1 ELSE 0 END) AS liked_by_me
                FROM product_true_shares s
                JOIN member_users u ON u.id = s.user_id
                JOIN member_orders o ON o.id = s.order_id
                LEFT JOIN product_true_share_likes l ON l.share_id = s.id
                WHERE s.product_id = %s
                  AND s.status = 'published'
                  AND s.created_at >= DATE_FORMAT(CURRENT_DATE(), '%%Y-%%m-01')
                  AND s.created_at < DATE_ADD(DATE_FORMAT(CURRENT_DATE(), '%%Y-%%m-01'), INTERVAL 1 MONTH)
                GROUP BY s.id, s.user_id, s.product_id, s.order_id, s.feeling, s.reason, s.status,
                         s.created_at, s.updated_at, u.nickname, u.member_no, u.username, u.avatar_url,
                         o.order_no, o.purchase_amount, o.status
                ORDER BY like_count DESC, s.created_at DESC
                LIMIT 10
                """,
                (user_id or 0, int(product_id)),
            )
            monthly_ranking = stringify_many(cur.fetchall())
            cur.execute(
                """
                SELECT
                    DATE_FORMAT(CURRENT_DATE(), '%%Y-%%m-01') AS month_start,
                    DATE_ADD(DATE_FORMAT(CURRENT_DATE(), '%%Y-%%m-01'), INTERVAL 1 MONTH) AS next_month_start,
                    LAST_DAY(CURRENT_DATE()) AS month_end,
                    GREATEST(0, TIMESTAMPDIFF(SECOND, NOW(), DATE_ADD(DATE_ADD(DATE_FORMAT(CURRENT_DATE(), '%%Y-%%m-01'), INTERVAL 1 MONTH), INTERVAL -1 SECOND))) AS seconds_left,
                    COALESCE(SUM(CASE WHEN o.created_at >= DATE_FORMAT(CURRENT_DATE(), '%%Y-%%m-01')
                                      AND o.created_at < DATE_ADD(DATE_FORMAT(CURRENT_DATE(), '%%Y-%%m-01'), INTERVAL 1 MONTH)
                                      AND COALESCE(o.status, '') NOT IN ('failed', 'rejected')
                                 THEN o.purchase_amount ELSE 0 END), 0) AS monthly_purchase_amount,
                    COALESCE(SUM(CASE WHEN o.created_at >= DATE_FORMAT(CURRENT_DATE(), '%%Y-%%m-01')
                                      AND o.created_at < DATE_ADD(DATE_FORMAT(CURRENT_DATE(), '%%Y-%%m-01'), INTERVAL 1 MONTH)
                                      AND COALESCE(o.status, '') NOT IN ('failed', 'rejected')
                                 THEN o.purchase_amount ELSE 0 END), 0) * 0.05 AS reward_pool
                FROM member_orders o
                WHERE o.product_id = %s
                """,
                (int(product_id),),
            )
            reward = stringify_row(cur.fetchone())
            cap_stats = monthly_reward_cap_stats(cur)
            raw_reward_pool = Decimal(str(reward.get("reward_pool") or "0"))
            reward["raw_reward_pool"] = str(raw_reward_pool.quantize(Decimal("0.01")))
            reward["reward_pool"] = str(capped_reward_amount(raw_reward_pool, cap_stats))
            reward["monthly_reward_cap"] = str(cap_stats["cap"].quantize(Decimal("0.01")))
            reward["monthly_reward_raw_total"] = str(cap_stats["raw_total"].quantize(Decimal("0.01")))
            reward["monthly_reward_scale"] = str(cap_stats["scale"].quantize(Decimal("0.0001")))
            my_shares = []
            available_orders = []
            if user_id:
                my_shares = [row for row in shares if str(row.get("user_id")) == str(user_id)]
                cur.execute(
                    """
                    SELECT o.id, o.order_no, o.purchase_amount, o.status, o.created_at
                    FROM member_orders o
                    LEFT JOIN product_true_shares s ON s.order_id = o.id
                    WHERE o.user_id = %s AND o.product_id = %s AND s.id IS NULL
                    ORDER BY o.created_at DESC
                    LIMIT 50
                    """,
                    (user_id, int(product_id)),
                )
                available_orders = stringify_many(cur.fetchall())
    return jsonify({
        "ok": True,
        "shares": shares,
        "ranking": monthly_ranking,
        "monthly_ranking": monthly_ranking,
        "reward": reward,
        "creator_shares": creator_shares,
        "my_shares": my_shares,
        "available_orders": available_orders,
    })


@app.post("/api/products/<product_id>/true-shares")
def create_product_true_share(product_id):
    user, error = require_user()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    feeling = re.sub(r"\s+", " ", body.get("feeling") or "").strip()
    reason = re.sub(r"\s+", " ", body.get("reason") or "").strip()
    order_id = body.get("order_id")
    if not order_id:
        return jsonify({"ok": False, "message": "请先选择一条购买凭证。"}), 400
    if len(feeling) < 5:
        return jsonify({"ok": False, "message": "请填写真实使用感受，至少5个字。"}), 400
    if len(reason) < 5:
        return jsonify({"ok": False, "message": "请填写录入或分享原因，至少5个字。"}), 400
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, user_id, product_id
                FROM member_orders
                WHERE id = %s AND user_id = %s AND product_id = %s
                """,
                (int(order_id), user["id"], int(product_id)),
            )
            order = cur.fetchone()
            if not order:
                return jsonify({"ok": False, "message": "没有找到这条购买凭证，请先上传购买凭证。"}), 400
            try:
                cur.execute(
                    """
                    INSERT INTO product_true_shares (user_id, product_id, order_id, feeling, reason)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (user["id"], int(product_id), int(order_id), feeling[:2000], reason[:1000]),
                )
                share_id = cur.lastrowid
            except pymysql.err.IntegrityError:
                return jsonify({"ok": False, "message": "这条购买凭证已经提交过真实分享。"}), 400
    return jsonify({"ok": True, "share_id": str(share_id)})


@app.post("/api/true-shares/<share_id>/like")
def like_product_true_share(share_id):
    user, error = require_user()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM product_true_shares WHERE id = %s AND status = 'published'", (int(share_id),))
            if not cur.fetchone():
                return jsonify({"ok": False, "message": "真实分享不存在。"}), 404
            cur.execute(
                "INSERT IGNORE INTO product_true_share_likes (share_id, user_id) VALUES (%s, %s)",
                (int(share_id), user["id"]),
            )
            cur.execute("SELECT COUNT(*) AS total FROM product_true_share_likes WHERE share_id = %s", (int(share_id),))
            total = cur.fetchone()["total"]
    return jsonify({"ok": True, "liked": True, "like_count": total})


@app.get("/api/true-shares/<share_id>/comments")
def true_share_comments(share_id):
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM product_true_shares WHERE id = %s AND status = 'published'", (int(share_id),))
            if not cur.fetchone():
                return jsonify({"ok": False, "message": "真实分享不存在。"}), 404
            cur.execute(
                """
                SELECT c.id, c.share_id, c.user_id, c.content, c.status, c.created_at,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no), u.username) AS display_name,
                       u.member_no, u.avatar_url
                FROM product_true_share_comments c
                JOIN member_users u ON u.id = c.user_id
                WHERE c.share_id = %s AND c.status = 'published'
                ORDER BY c.created_at DESC
                LIMIT 100
                """,
                (int(share_id),),
            )
            rows = cur.fetchall()
    return jsonify({"ok": True, "comments": stringify_many(rows)})


@app.post("/api/true-shares/<share_id>/comments")
def create_true_share_comment(share_id):
    user, error = require_user()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    content = re.sub(r"\s+", " ", body.get("content") or "").strip()
    if len(content) < 2:
        return jsonify({"ok": False, "message": "请至少输入2个字。"}), 400
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM product_true_shares WHERE id = %s AND status = 'published'", (int(share_id),))
            if not cur.fetchone():
                return jsonify({"ok": False, "message": "真实分享不存在。"}), 404
            cur.execute(
                """
                INSERT INTO product_true_share_comments (share_id, user_id, content)
                VALUES (%s, %s, %s)
                """,
                (int(share_id), user["id"], content[:1000]),
            )
            comment_id = cur.lastrowid
            cur.execute(
                """
                SELECT c.id, c.share_id, c.user_id, c.content, c.status, c.created_at,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no), u.username) AS display_name,
                       u.member_no, u.avatar_url
                FROM product_true_share_comments c
                JOIN member_users u ON u.id = c.user_id
                WHERE c.id = %s
                """,
                (comment_id,),
            )
            row = cur.fetchone()
    return jsonify({"ok": True, "comment": stringify_row(row)})


@app.post("/api/products/<product_id>/feedback")
def create_purchase_feedback(product_id):
    user, error = require_user()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    content = (body.get("content") or "").strip()
    rating = body.get("rating")
    if not content:
        return jsonify({"ok": False, "message": "请输入对产品的感受或建议。"}), 400
    try:
        rating = int(rating) if rating not in (None, "") else None
    except Exception:
        rating = None
    if rating is not None and (rating < 1 or rating > 5):
        return jsonify({"ok": False, "message": "评分需为1-5分。"}), 400
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO member_purchase_feedback (user_id, product_id, rating, content)
                VALUES (%s, %s, %s, %s)
                """,
                (user["id"], int(product_id), rating, content[:3000]),
            )
            feedback_id = cur.lastrowid
            cur.execute(
                """
                SELECT f.id, f.user_id, f.product_id, f.rating, f.content, f.created_at,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no)) AS display_name
                FROM member_purchase_feedback f
                LEFT JOIN member_users u ON u.id = f.user_id
                WHERE f.id = %s
                """,
                (feedback_id,),
            )
            row = cur.fetchone()
    if row:
        row["id"] = str(row["id"])
        row["user_id"] = str(row["user_id"])
        row["product_id"] = str(row["product_id"])
    return jsonify({"ok": True, "feedback": stringify_row(row)})


@app.get("/api/products/<product_id>/feedback")
def product_feedback(product_id):
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT f.id, f.user_id, f.product_id, f.rating, f.content, f.created_at,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no)) AS display_name
                FROM member_purchase_feedback f
                LEFT JOIN member_users u ON u.id = f.user_id
                WHERE f.product_id = %s
                ORDER BY f.created_at DESC
                LIMIT 200
                """,
                (int(product_id),),
            )
            rows = cur.fetchall()
    for row in rows:
        row["id"] = str(row["id"])
        row["user_id"] = str(row["user_id"])
        row["product_id"] = str(row["product_id"])
    return jsonify({"ok": True, "feedback": stringify_many(rows)})


@app.post("/api/products/<product_id>/comment-screenshots")
def upload_comment_screenshot(product_id):
    user, error = require_user()
    if error:
        return error
    ensure_schema()
    file = request.files.get("screenshot")
    if not file or not file.filename:
        return jsonify({"ok": False, "message": "请先选择评论截图。"}), 400
    ext = Path(secure_filename(file.filename)).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        return jsonify({"ok": False, "message": "只支持 JPG、PNG、WEBP 图片。"}), 400
    UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
    filename = f"{int(product_id)}_{uuid.uuid4().hex}{ext}"
    path = UPLOAD_ROOT / filename
    file.save(path)
    file_url = f"/uploads/comment-screenshots/{filename}"
    note = (request.form.get("note") or "").strip()[:500]
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO comment_screenshot_uploads
                  (product_id, uploaded_by_user_id, file_path, file_url, note)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (int(product_id), user["id"], str(path), file_url, note),
            )
            upload_id = cur.lastrowid
            ocr_result = preview_screenshot_ocr(cur, upload_id, int(product_id), user["id"], path)
    if ocr_result["status"] == "ocr_failed":
        message = "截图已上传，但自动识别失败，请换一张更清晰的评论截图。"
    elif ocr_result["comments"]:
        message = f"已识别出 {len(ocr_result['comments'])} 条可能的评价，请确认后再录入。"
    else:
        message = "截图已上传，但没有识别出可录入的评价，请换一张更清晰的评论截图。"
    return jsonify(
        {
            "ok": True,
            "message": message,
            "upload_id": str(upload_id),
            "ocr_status": ocr_result["status"],
            "recognized_count": len(ocr_result["comments"]),
            "duplicate_count": 0,
            "contribution_points": 0,
            "comments": ocr_result["comments"],
        }
    )


@app.post("/api/products/<product_id>/comment-screenshots/<upload_id>/confirm")
def confirm_comment_screenshot(product_id, upload_id):
    user, error = require_user()
    if error:
        return error
    ensure_schema()
    try:
        with db() as conn:
            with conn.cursor() as cur:
                result = confirm_screenshot_ocr(cur, int(upload_id), int(product_id), user["id"])
    except ValueError as exc:
        return jsonify({"ok": False, "message": str(exc)}), 400
    message = f"已提交管理员审核，待审核 {result['inserted']} 条评价"
    if result["duplicates"]:
        message += f"，剔除重复 {result['duplicates']} 条"
    if result["points"]:
        message += f"，贡献值 +{result['points']}"
    message += "。"
    return jsonify(
        {
            "ok": True,
            "message": message,
            "inserted": result["inserted"],
            "duplicate_count": result["duplicates"],
            "contribution_points": result["points"],
        }
    )


@app.get("/api/comment-screenshot-preview")
@app.get("/api/comment-screenshot-preview/<filename>")
@app.get("/uploads/comment-screenshots/<filename>")
def comment_screenshot_file(filename=None):
    filename = filename or request.args.get("file") or ""
    safe_name = secure_filename(filename)
    if request.args.get("raw") == "1":
        return send_from_directory(UPLOAD_ROOT, safe_name)
    image_url = f"/uploads/comment-screenshots/{urllib.parse.quote(safe_name)}?raw=1"
    title = html.escape(safe_name)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>评论截图预览</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{ margin: 0; width: 100%; min-height: 100%; background: #0b0f19; }}
    body {{ display: grid; place-items: center; padding: 14px; color: #fff; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", Arial, sans-serif; }}
    .viewer {{ width: 100%; min-height: calc(100vh - 28px); display: grid; place-items: center; }}
    .image-button {{ display: grid; place-items: center; width: 100%; min-height: calc(100vh - 28px); padding: 0; border: 0; background: transparent; cursor: zoom-out; }}
    img {{ max-width: 100%; max-height: calc(100vh - 28px); object-fit: contain; border-radius: 8px; box-shadow: 0 18px 70px rgba(0,0,0,.38); background: #111827; pointer-events: none; user-select: none; -webkit-user-drag: none; }}
    .hidden {{ display: none; }}
    .hint {{ position: fixed; left: 50%; bottom: 18px; transform: translateX(-50%); padding: 8px 12px; border-radius: 999px; background: rgba(17,24,39,.72); font-size: 13px; color: rgba(255,255,255,.86); }}
    .empty .hint {{ display: none; }}
    .empty::after {{ content: "图片已关闭"; color: rgba(255,255,255,.72); font-size: 15px; }}
  </style>
</head>
<body>
  <div class="viewer">
    <button class="image-button" id="closePreviewBtn" type="button" aria-label="关闭图片预览">
      <img id="previewImage" src="{image_url}" alt="{title}">
    </button>
  </div>
  <div class="hint">点击图片关闭预览</div>
  <script>
    const image = document.getElementById("previewImage");
    const closeBtn = document.getElementById("closePreviewBtn");
    function closePreview() {{
      closeBtn.classList.add("hidden");
      document.body.classList.add("empty");
      setTimeout(() => {{
        window.close();
        if (!window.closed && history.length > 1) history.back();
      }}, 80);
    }}
    closeBtn.addEventListener("click", closePreview);
    closeBtn.addEventListener("pointerdown", event => event.preventDefault());
  </script>
</body>
</html>"""


@app.get("/uploads/order-proofs/<filename>")
def order_proof_file(filename):
    safe_name = secure_filename(filename)
    return send_from_directory(ORDER_PROOF_ROOT, safe_name)


@app.get("/uploads/member-avatars/<filename>")
def member_avatar_file(filename):
    safe_name = secure_filename(filename)
    return send_from_directory(AVATAR_UPLOAD_ROOT, safe_name)


@app.get("/uploads/product-images/<filename>")
def product_image_file(filename):
    safe_name = secure_filename(filename)
    return send_from_directory(PRODUCT_IMAGE_ROOT, safe_name)


@app.get("/api/member/dashboard")
def member_dashboard():
    user, error = require_user()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT product_id, product_url, title, brand_name, shop_name, min_price, max_price,
                       sales_count, image_url, category, source, is_recommended, created_at, updated_at
                FROM douyin_products
                WHERE created_by_user_id = %s
                ORDER BY created_at DESC
                LIMIT 200
                """,
                (user["id"],),
            )
            my_products = cur.fetchall()
            cur.execute(
                """
                SELECT p.product_id, p.product_url, p.title, p.brand_name, p.shop_name, p.min_price, p.max_price,
                       p.sales_count, p.image_url, p.category, p.source, l.created_at AS liked_at
                FROM member_product_likes l
                JOIN douyin_products p ON p.product_id = l.product_id
                WHERE l.user_id = %s
                ORDER BY l.created_at DESC
                LIMIT 200
                """,
                (user["id"],),
            )
            liked_products = cur.fetchall()
            cur.execute(
                """
                SELECT f.id, f.product_id, f.rating, f.content, f.created_at, f.updated_at,
                       p.title, p.brand_name, p.image_url, p.category, p.source
                FROM member_purchase_feedback f
                JOIN douyin_products p ON p.product_id = f.product_id
                WHERE f.user_id = %s
                ORDER BY f.created_at DESC
                LIMIT 200
                """,
                (user["id"],),
            )
            feedback = cur.fetchall()
            cur.execute(
                """
                SELECT o.id, o.product_id, o.order_no, o.purchase_amount, o.purchase_platform,
                       o.purchase_time, o.proof_link, o.status, o.review_note, o.created_at,
                       p.title, p.brand_name, p.image_url, p.category, p.source
                FROM member_orders o
                LEFT JOIN douyin_products p ON p.product_id = o.product_id
                WHERE o.user_id = %s
                ORDER BY o.created_at DESC
                LIMIT 200
                """,
                (user["id"],),
            )
            orders = cur.fetchall()
            cur.execute(
                """
                SELECT l.id, l.user_id, l.product_id, l.order_id, l.points_delta,
                       l.source_type, l.description, l.created_at,
                       p.title, p.brand_name, p.category, p.source
                FROM member_contribution_logs l
                LEFT JOIN douyin_products p ON p.product_id = l.product_id
                WHERE l.user_id = %s
                ORDER BY l.created_at DESC
                LIMIT 200
                """,
                (user["id"],),
            )
            contribution_logs = cur.fetchall()
            cur.execute(
                """
                SELECT u.id, u.product_id, u.file_url, u.status, u.ocr_status, u.ocr_engine,
                       u.ocr_text, u.ocr_error, u.recognized_count, u.duplicate_count,
                       u.contribution_points, u.created_at, u.ocr_at, u.recognized_at,
                       p.title, p.brand_name, p.image_url, p.category, p.source
                FROM comment_screenshot_uploads u
                LEFT JOIN douyin_products p ON p.product_id = u.product_id
                WHERE u.uploaded_by_user_id = %s
                ORDER BY u.created_at DESC
                LIMIT 200
                """,
                (user["id"],),
            )
            comment_screenshots = cur.fetchall()
            cur.execute(
                """
                SELECT c.comment_id, c.product_id, c.comment_time, c.rank_score, c.sku,
                       c.user_name, c.content, c.created_at,
                       p.title, p.brand_name, p.image_url, p.category, p.source
                FROM douyin_comments c
                LEFT JOIN douyin_products p ON p.product_id = c.product_id
                WHERE c.created_by_user_id = %s
                  AND c.source_type IN ('screenshot', 'screenshot_ocr')
                ORDER BY c.created_at DESC
                LIMIT 500
                """,
                (user["id"],),
            )
            screenshot_comments = cur.fetchall()
            cur.execute(
                """
                SELECT s.id, s.product_id, s.liked, s.purchased_current, s.experience,
                       s.preferred_product, s.competitor_purchased, s.competitor_proof_link,
                       s.competitor_order_no, s.competitor_purchase_amount,
                       s.competitor_purchase_platform, s.would_watch_live,
                       s.certificate_no, s.certificate_title, s.product_category,
                       s.created_at, s.updated_at,
                       p.title, p.brand_name, p.image_url, p.category, p.source
                FROM product_surveys s
                LEFT JOIN douyin_products p ON p.product_id = s.product_id
                WHERE s.user_id = %s
                  AND s.liked = 'like'
                  AND EXISTS (
                    SELECT 1 FROM member_product_likes l
                    WHERE l.user_id = s.user_id AND l.product_id = s.product_id
                  )
                  AND EXISTS (
                    SELECT 1 FROM member_orders o
                    WHERE o.user_id = s.user_id AND o.product_id = s.product_id
                  )
                ORDER BY s.updated_at DESC
                LIMIT 200
                """,
                (user["id"],),
            )
            product_surveys = cur.fetchall()
            cur.execute(
                "SELECT COUNT(*) AS checked FROM member_checkins WHERE user_id = %s AND checkin_date = CURRENT_DATE()",
                (user["id"],),
            )
            checked_today = bool(cur.fetchone()["checked"])
            bonus_stats = bonus_month_stats(cur, request.args.get("month"), user_id=user["id"], limit=1000)
            current_user_bonus = bonus_stats["current_user"]
            rank_no = current_user_bonus["rank_no"]
            reward_records, total_claimed_rewards = member_reward_records(cur, user["id"], bonus_stats["month"])
    return jsonify(
        {
            "ok": True,
            "user": public_user(user),
            "bonus_month": bonus_stats["month"],
            "bonus_pool": bonus_stats["bonus_pool"],
            "current_month_contribution": current_user_bonus["contribution_value"],
            "current_month_bonus": current_user_bonus["estimated_bonus"],
            "current_month_share_ratio": current_user_bonus["ai_share_ratio"],
            "reward_records": stringify_many(reward_records),
            "total_claimed_rewards": total_claimed_rewards,
            "my_products": stringify_many(my_products),
            "liked_products": stringify_many(liked_products),
            "feedback": stringify_many(feedback),
            "orders": stringify_many(orders),
            "contribution_logs": stringify_many(contribution_logs),
            "comment_screenshots": stringify_many(comment_screenshots),
            "screenshot_comments": stringify_many(screenshot_comments),
            "product_surveys": stringify_many(product_surveys),
            "checked_today": checked_today,
            "rank_no": rank_no,
        }
    )


@app.get("/api/member/friends")
def member_friends():
    user, error = require_user()
    if error:
        return error
    ensure_schema()
    host = request.headers.get("X-Forwarded-Host") or request.host
    scheme = request.headers.get("X-Forwarded-Proto") or ("https" if "kanzhong.com" in host else request.scheme)
    base_url = f"{scheme}://{host}".rstrip("/")
    invite_link = f"{base_url}/member.html?tab=friends&friend={urllib.parse.quote(str(user.get('member_no') or fallback_member_no(user)))}"
    qr_url = "https://api.qrserver.com/v1/create-qr-code/?size=220x220&data=" + urllib.parse.quote(invite_link)
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT f.id, f.source, f.created_at,
                       u.id AS friend_id, u.member_no, u.username,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no)) AS display_name,
                       u.avatar_url, u.contribution_value, u.last_login_at,
                       (
                         SELECT GROUP_CONCAT(DISTINCT p.title ORDER BY l.created_at DESC SEPARATOR '|||')
                         FROM member_product_likes l
                         JOIN douyin_products p ON p.product_id = l.product_id
                         WHERE l.user_id = u.id
                         LIMIT 5
                       ) AS liked_titles,
                       (
                         SELECT GROUP_CONCAT(DISTINCT p.title ORDER BY v.created_at DESC SEPARATOR '|||')
                         FROM member_share_visits v
                         JOIN douyin_products p ON p.product_id = v.product_id
                         WHERE v.sharer_user_id = u.id
                         LIMIT 5
                       ) AS shared_titles
                FROM member_friendships f
                JOIN member_users u ON u.id = f.friend_user_id
                WHERE f.user_id = %s
                ORDER BY u.last_login_at DESC, f.created_at DESC
                LIMIT 200
                """,
                (user["id"],),
            )
            friends = cur.fetchall()
            cur.execute(
                """
                SELECT r.id, r.order_id, r.buyer_user_id, r.product_id, r.purchase_amount, r.points, r.status, r.created_at,
                       COALESCE(NULLIF(b.nickname, ''), CONCAT('用户昵称', b.member_no)) AS buyer_name,
                       p.title
                FROM member_referral_rewards r
                JOIN member_users b ON b.id = r.buyer_user_id
                LEFT JOIN douyin_products p ON p.product_id = r.product_id
                WHERE r.referrer_user_id = %s
                ORDER BY r.created_at DESC
                LIMIT 50
                """,
                (user["id"],),
            )
            rewards = cur.fetchall()
    for friend in friends:
        friend["friend_id"] = str(friend["friend_id"])
        friend["liked_products"] = [item for item in str(friend.get("liked_titles") or "").split("|||") if item][:5]
        friend["shared_products"] = [item for item in str(friend.get("shared_titles") or "").split("|||") if item][:5]
        friend.pop("liked_titles", None)
        friend.pop("shared_titles", None)
    return jsonify({
        "ok": True,
        "invite_link": invite_link,
        "qr_url": qr_url,
        "friends": stringify_many(friends),
        "referral_rewards": stringify_many(rewards),
    })


@app.post("/api/member/friends/add")
def add_member_friend():
    user, error = require_user()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    member_no = re.sub(r"\D+", "", str(body.get("member_no") or body.get("friend") or ""))
    if not member_no:
        return jsonify({"ok": False, "message": "没有识别到好友邀请ID。"}), 400
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, member_no, username, nickname FROM member_users WHERE member_no = %s", (member_no,))
            friend = cur.fetchone()
            if not friend:
                return jsonify({"ok": False, "message": "没有找到这个会员。"}), 404
            if int(friend["id"]) == int(user["id"]):
                return jsonify({"ok": False, "message": "不能添加自己为好友。"}), 400
            cur.execute(
                """
                INSERT INTO member_friendships (user_id, friend_user_id, source)
                VALUES (%s, %s, 'invite')
                ON DUPLICATE KEY UPDATE source = source
                """,
                (user["id"], friend["id"]),
            )
            cur.execute(
                """
                INSERT INTO member_friendships (user_id, friend_user_id, source)
                VALUES (%s, %s, 'invite')
                ON DUPLICATE KEY UPDATE source = source
                """,
                (friend["id"], user["id"]),
            )
    return jsonify({"ok": True, "message": "好友已添加。", "friend": public_user(friend)})


@app.post("/api/member/share/visit")
def record_member_share_visit():
    ensure_schema()
    body = request.get_json(silent=True) or {}
    member_no = re.sub(r"\D+", "", str(body.get("member_no") or body.get("share") or ""))
    product_id = body.get("product_id")
    source_url = (body.get("source_url") or "")[:500]
    if not member_no:
        return jsonify({"ok": False, "message": "没有分享人。"}), 400
    visitor = current_user()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM member_users WHERE member_no = %s", (member_no,))
            sharer = cur.fetchone()
            if not sharer:
                return jsonify({"ok": False, "message": "分享人不存在。"}), 404
            cur.execute(
                """
                INSERT INTO member_share_visits (sharer_user_id, visitor_user_id, product_id, source_url)
                VALUES (%s, %s, %s, %s)
                """,
                (
                    sharer["id"],
                    visitor["id"] if visitor else None,
                    int(product_id) if product_id else None,
                    source_url,
                ),
            )
    return jsonify({"ok": True})


@app.post("/api/member/rewards/claim")
def claim_member_reward():
    user, error = require_user()
    if error:
        return error
    ensure_schema()
    payload = request.get_json(silent=True) or {}
    month = payload.get("month") or request.args.get("month")
    with db() as conn:
        with conn.cursor() as cur:
            stats = bonus_month_stats(cur, month, user_id=user["id"], limit=1000)
            user_stats = stats["current_user"]
            amount = Decimal(str(user_stats["estimated_bonus"] or "0"))
            if amount <= 0:
                return jsonify({"ok": False, "message": "这个月份暂时没有可领取的红包。"}), 400
            cur.execute(
                """
                SELECT id, amount, status, requested_at, paid_at, claimed_at
                FROM member_reward_claims
                WHERE user_id = %s AND reward_month = %s
                """,
                (user["id"], stats["month"]),
            )
            existing = cur.fetchone()
            if existing:
                status = existing.get("status") or "pending"
                is_paid = status in {"paid", "claimed"}
                requested_at = existing.get("requested_at")
                paid_at = existing.get("paid_at") or existing.get("claimed_at")
                if requested_at and hasattr(requested_at, "strftime"):
                    requested_at = requested_at.strftime("%Y-%m-%d %H:%M:%S")
                if paid_at and hasattr(paid_at, "strftime"):
                    paid_at = paid_at.strftime("%Y-%m-%d %H:%M:%S")
                return jsonify(
                    {
                        "ok": True,
                        "already_requested": True,
                        "already_claimed": is_paid,
                        "month": stats["month"],
                        "amount": str(existing.get("amount") or "0.00"),
                        "status": "paid" if is_paid else status,
                        "requested_at": requested_at,
                        "paid_at": paid_at,
                        "claimed_at": paid_at,
                        "message": (
                            "这个月份的红包已经发放成功。"
                            if is_paid
                            else ("这个月份的红包审核为不发放。" if status == "rejected" else "这个月份的红包已提交申请，等待客服发放。")
                        ),
                    }
                )
            cur.execute(
                """
                INSERT INTO member_reward_claims (user_id, reward_month, amount, status)
                VALUES (%s, %s, %s, 'pending')
                """,
                (user["id"], stats["month"], amount.quantize(Decimal("0.01"))),
            )
            cur.execute(
                """
                SELECT amount, requested_at
                FROM member_reward_claims
                WHERE user_id = %s AND reward_month = %s
                """,
                (user["id"], stats["month"]),
            )
            claimed = cur.fetchone()
    requested_at = claimed.get("requested_at") if claimed else None
    if requested_at and hasattr(requested_at, "strftime"):
        requested_at = requested_at.strftime("%Y-%m-%d %H:%M:%S")
    return jsonify(
        {
            "ok": True,
            "already_claimed": False,
            "already_requested": False,
            "month": stats["month"],
            "amount": str(claimed.get("amount") or amount.quantize(Decimal("0.01"))),
            "status": "pending",
            "requested_at": requested_at,
            "message": "领取申请已提交，等待客服发放红包。",
        }
    )


@app.get("/api/admin/surveys")
def admin_surveys():
    user, error = require_admin()
    if error:
        return error
    args = request.args
    filters = []
    values = []
    filter_map = {
        "status": "survey_status",
        "liked": "liked",
        "purchased_current": "purchased_current",
        "purchase_proof_choice": "purchase_proof_choice",
        "competitor_purchased": "competitor_purchased",
        "would_watch_live": "would_watch_live",
        "category": "product_category",
        "brand": "brand_name",
        "user_id": "user_id",
        "product_id": "product_id",
    }
    for param, column in filter_map.items():
        value = (args.get(param) or "").strip()
        if not value:
            continue
        if param in {"user_id", "product_id"}:
            filters.append(f"{column} = %s")
            values.append(int(value))
        else:
            filters.append(f"{column} = %s")
            values.append(value)
    q = (args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        filters.append("(username LIKE %s OR display_name LIKE %s OR title LIKE %s OR brand_name LIKE %s OR experience LIKE %s OR preferred_product LIKE %s)")
        values.extend([like, like, like, like, like, like])
    where_sql = f"WHERE {' AND '.join(filters)}" if filters else ""
    try:
        limit = min(max(int(args.get("limit") or 200), 1), 1000)
    except Exception:
        limit = 200

    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT *
                FROM (
                  SELECT
                    'completed' AS survey_status,
                    s.id, s.user_id, u.username,
                    COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no)) AS display_name,
                    s.product_id,
                    p.title, p.brand_name, p.category AS product_category, p.source,
                    s.liked, s.purchased_current, NULL AS purchase_proof_choice,
                    s.experience, s.preferred_product, s.competitor_purchased,
                    s.competitor_proof_link, s.competitor_order_no,
                    s.competitor_purchase_amount, s.would_watch_live,
                    s.certificate_no, s.survey_version, s.completed_count, s.created_at, s.updated_at
                  FROM product_surveys s
                  JOIN member_users u ON u.id = s.user_id
                  LEFT JOIN douyin_products p ON p.product_id = s.product_id
                  UNION ALL
                  SELECT
                    'draft' AS survey_status,
                    sp.id, sp.user_id, u.username,
                    COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no)) AS display_name,
                    sp.product_id,
                    p.title, p.brand_name, p.category AS product_category, p.source,
                    sp.liked, sp.purchased_current, sp.purchase_proof_choice,
                    sp.experience, sp.preferred_product, sp.competitor_purchased,
                    sp.competitor_proof_link, sp.competitor_order_no,
                    sp.competitor_purchase_amount, sp.would_watch_live,
                    NULL AS certificate_no, NULL AS survey_version, 0 AS completed_count, sp.created_at, sp.updated_at
                  FROM product_survey_progress sp
                  JOIN member_users u ON u.id = sp.user_id
                  LEFT JOIN douyin_products p ON p.product_id = sp.product_id
                  WHERE NOT EXISTS (
                    SELECT 1 FROM product_surveys done
                    WHERE done.user_id = sp.user_id AND done.product_id = sp.product_id
                  )
                ) survey_rows
                {where_sql}
                ORDER BY updated_at DESC
                LIMIT %s
                """,
                (*values, limit),
            )
            rows = stringify_many(cur.fetchall())

    def count_field(field):
        result = {}
        for row in rows:
            key = row.get(field) or "未填写"
            result[key] = result.get(key, 0) + 1
        return result

    stats = {
        "total": len(rows),
        "status": count_field("survey_status"),
        "liked": count_field("liked"),
        "purchased_current": count_field("purchased_current"),
        "purchase_proof_choice": count_field("purchase_proof_choice"),
        "competitor_purchased": count_field("competitor_purchased"),
        "would_watch_live": count_field("would_watch_live"),
        "category": count_field("product_category"),
        "brand": count_field("brand_name"),
    }
    return jsonify({"ok": True, "surveys": rows, "stats": stats})


@app.get("/api/admin/members")
def admin_members():
    user, error = require_admin()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.member_no, u.username,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no)) AS display_name,
                       u.role, u.contribution_value, u.created_at, u.last_login_at,
                       COUNT(DISTINCT p.product_id) AS product_count,
                       COUNT(DISTINCT l.id) AS like_count,
                       COUNT(DISTINCT f.id) AS feedback_count,
                       COUNT(DISTINCT s.id) AS survey_count,
                       COUNT(DISTINCT sp.id) AS survey_draft_count
                FROM member_users u
                LEFT JOIN douyin_products p ON p.created_by_user_id = u.id
                LEFT JOIN member_product_likes l ON l.user_id = u.id
                LEFT JOIN member_purchase_feedback f ON f.user_id = u.id
                LEFT JOIN product_surveys s ON s.user_id = u.id
                LEFT JOIN product_survey_progress sp ON sp.user_id = u.id
                  AND NOT EXISTS (
                    SELECT 1 FROM product_surveys done
                    WHERE done.user_id = sp.user_id AND done.product_id = sp.product_id
                  )
                GROUP BY u.id, u.member_no, u.username, u.nickname, u.role, u.contribution_value, u.created_at, u.last_login_at
                ORDER BY u.created_at DESC
                LIMIT 500
                """
            )
            rows = cur.fetchall()
    for row in rows:
        row["id"] = str(row["id"])
    return jsonify({"ok": True, "members": rows})


@app.get("/api/admin/rewards")
def admin_rewards():
    admin, error = require_admin()
    if error:
        return error
    ensure_schema()
    status = (request.args.get("status") or "").strip()
    filters = []
    values = []
    if status:
        filters.append("r.status = %s")
        values.append(status)
    where_sql = f"WHERE {' AND '.join(filters)}" if filters else ""
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT r.id, r.user_id, r.reward_month, r.amount, r.source_type, r.status,
                       r.requested_at, r.paid_at, r.claimed_at, r.reviewed_at, r.reject_reason,
                       r.created_at, r.updated_at,
                       u.member_no, u.username,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no)) AS display_name,
                       payer.member_no AS paid_by_member_no,
                       COALESCE(NULLIF(payer.nickname, ''), payer.username) AS paid_by_name,
                       reviewer.member_no AS reviewed_by_member_no,
                       COALESCE(NULLIF(reviewer.nickname, ''), reviewer.username) AS reviewed_by_name,
                       (
                         SELECT COUNT(*) FROM member_reward_claims dup
                         WHERE dup.user_id = r.user_id
                           AND dup.reward_month = r.reward_month
                           AND dup.status IN ('paid', 'claimed')
                           AND dup.id <> r.id
                       ) AS duplicate_paid_count
                FROM member_reward_claims r
                JOIN member_users u ON u.id = r.user_id
                LEFT JOIN member_users payer ON payer.id = r.paid_by_user_id
                LEFT JOIN member_users reviewer ON reviewer.id = r.reviewed_by_user_id
                {where_sql}
                ORDER BY
                  CASE WHEN r.status = 'pending' THEN 0 WHEN r.status = 'rejected' THEN 1 WHEN r.status IN ('paid', 'claimed') THEN 2 ELSE 3 END,
                  r.updated_at DESC
                LIMIT 500
                """,
                values,
            )
            rows = cur.fetchall()
            for row in rows:
                stats = bonus_month_stats(cur, row["reward_month"], user_id=row["user_id"], limit=1000)
                current = stats["current_user"]
                expected_amount = Decimal(str(current.get("estimated_bonus") or "0")).quantize(Decimal("0.01"))
                actual_amount = Decimal(str(row.get("amount") or "0")).quantize(Decimal("0.01"))
                row["source_label"] = "排名奖励" if (row.get("source_type") or "ranking") == "ranking" else row.get("source_type")
                row["verify_rank_no"] = current.get("rank_no")
                row["verify_contribution_value"] = current.get("contribution_value")
                row["verify_expected_amount"] = f"{expected_amount}"
                row["verify_amount_matched"] = expected_amount == actual_amount
                row["verify_duplicate_paid"] = int(row.get("duplicate_paid_count") or 0) > 0
                row["verify_text"] = (
                    f"排名第 {current.get('rank_no')}，贡献值 {current.get('contribution_value')}，系统重算红包 ¥{expected_amount}"
                    if current.get("rank_no")
                    else "当前月份没有进入奖励排名"
                )
            rows = stringify_many(rows)
    return jsonify({"ok": True, "rewards": rows})


@app.post("/api/admin/rewards/<reward_id>/paid")
def admin_mark_reward_paid(reward_id):
    admin, error = require_admin()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, status FROM member_reward_claims WHERE id = %s",
                (reward_id,),
            )
            reward = cur.fetchone()
            if not reward:
                return jsonify({"ok": False, "message": "没有找到这条红包申请。"}), 404
            if reward.get("status") in {"paid", "claimed"}:
                return jsonify({"ok": True, "message": "这条红包已经发放成功。"})
            if reward.get("status") == "rejected":
                return jsonify({"ok": False, "message": "这条红包已标记为不发放。"}), 400
            cur.execute(
                """
                UPDATE member_reward_claims
                SET status = 'paid',
                    paid_at = COALESCE(paid_at, CURRENT_TIMESTAMP),
                    claimed_at = COALESCE(claimed_at, CURRENT_TIMESTAMP),
                    paid_by_user_id = %s,
                    reviewed_at = CURRENT_TIMESTAMP,
                    reviewed_by_user_id = %s,
                    reject_reason = NULL
                WHERE id = %s
                """,
                (admin["id"], admin["id"], reward_id),
            )
    return jsonify({"ok": True, "message": "红包已标记为发放成功。"})


@app.post("/api/admin/rewards/<reward_id>/reject")
def admin_reject_reward(reward_id):
    admin, error = require_admin()
    if error:
        return error
    ensure_schema()
    body = request.get_json(silent=True) or {}
    reason = (body.get("reason") or "").strip()
    if not reason:
        return jsonify({"ok": False, "message": "请填写不发放原因。"}), 400
    if len(reason) > 500:
        return jsonify({"ok": False, "message": "不发放原因不能超过500字。"}), 400
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, status FROM member_reward_claims WHERE id = %s",
                (reward_id,),
            )
            reward = cur.fetchone()
            if not reward:
                return jsonify({"ok": False, "message": "没有找到这条红包申请。"}), 404
            if reward.get("status") in {"paid", "claimed"}:
                return jsonify({"ok": False, "message": "已发放成功的红包不能改为不发放。"}), 400
            cur.execute(
                """
                UPDATE member_reward_claims
                SET status = 'rejected',
                    reviewed_at = CURRENT_TIMESTAMP,
                    reviewed_by_user_id = %s,
                    reject_reason = %s
                WHERE id = %s
                """,
                (admin["id"], reason, reward_id),
            )
    return jsonify({"ok": True, "message": "已记录不发放。"})


@app.post("/api/admin/members/<member_id>/role")
def admin_update_member_role(member_id):
    admin, error = require_admin()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    role = (body.get("role") or "").strip()
    if role not in ("admin", "user"):
        return jsonify({"ok": False, "message": "角色只能是 admin 或 user。"}), 400
    if str(admin["id"]) == str(member_id) and role != "admin":
        return jsonify({"ok": False, "message": "不能取消自己的管理员权限。"}), 400
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE member_users SET role = %s WHERE id = %s", (role, int(member_id)))
            if cur.rowcount == 0:
                return jsonify({"ok": False, "message": "会员不存在。"}), 404
    return jsonify({"ok": True})


@app.get("/api/admin/orders")
def admin_orders():
    admin, error = require_admin()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT o.id, o.user_id, u.username,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no)) AS display_name,
                       o.product_id, o.order_no, o.purchase_amount,
                       o.purchase_platform, o.purchase_time, o.proof_link, o.status, o.review_note,
                       o.created_at, o.updated_at, p.title AS product_title
                FROM member_orders o
                JOIN member_users u ON u.id = o.user_id
                LEFT JOIN douyin_products p ON p.product_id = o.product_id
                ORDER BY FIELD(o.status, 'pending', 'ai_passed', 'duplicate_suspected', 'certified', 'failed'), o.created_at DESC
                LIMIT 500
                """
            )
            rows = cur.fetchall()
    for row in rows:
        row["id"] = str(row["id"])
        row["user_id"] = str(row["user_id"])
        row["product_id"] = str(row["product_id"]) if row.get("product_id") else ""
        row["purchase_amount"] = str(row.get("purchase_amount") or "0.00")
    return jsonify({"ok": True, "orders": rows})


@app.get("/api/admin/orders/<order_id>")
def admin_order_detail(order_id):
    admin, error = require_admin()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT o.id, o.user_id, u.username,
                       COALESCE(NULLIF(u.nickname, ''), CONCAT('用户昵称', u.member_no)) AS display_name,
                       u.contribution_value AS user_total_contribution,
                       o.product_id, o.order_no, o.purchase_amount, o.purchase_platform,
                       o.purchase_time, o.proof_link, o.status, o.review_note,
                       o.created_at, o.updated_at, p.title AS product_title,
                       p.brand_name, p.category, p.source
                FROM member_orders o
                JOIN member_users u ON u.id = o.user_id
                LEFT JOIN douyin_products p ON p.product_id = o.product_id
                WHERE o.id = %s
                """,
                (int(order_id),),
            )
            order = cur.fetchone()
            if not order:
                return jsonify({"ok": False, "message": "订单不存在。"}), 404
            cur.execute(
                """
                SELECT
                  SUM(CASE WHEN status = 'certified' THEN 1 ELSE 0 END) AS passed_count,
                  SUM(CASE WHEN status IN ('failed', 'duplicate_suspected', 'cheat_suspected') THEN 1 ELSE 0 END) AS failed_count
                FROM member_orders
                WHERE user_id = %s
                """,
                (order["user_id"],),
            )
            user_stats = cur.fetchone() or {}
            cur.execute(
                """
                SELECT l.id, l.order_id, l.user_id, l.admin_user_id,
                       COALESCE(NULLIF(a.nickname, ''), CONCAT('用户昵称', a.member_no)) AS admin_display_name,
                       l.old_status, l.new_status, l.review_note, l.created_at
                FROM member_order_review_logs l
                LEFT JOIN member_users a ON a.id = l.admin_user_id
                WHERE l.order_id = %s
                ORDER BY l.created_at DESC
                LIMIT 100
                """,
                (int(order_id),),
            )
            logs = cur.fetchall()
    order["id"] = str(order["id"])
    order["user_id"] = str(order["user_id"])
    order["product_id"] = str(order["product_id"]) if order.get("product_id") else ""
    order["purchase_amount"] = str(order.get("purchase_amount") or "0.00")
    order["contribution_points"] = purchase_contribution_points(order.get("purchase_amount"))
    stats = {
        "passed_count": int(user_stats.get("passed_count") or 0),
        "failed_count": int(user_stats.get("failed_count") or 0),
        "total_contribution": int(order.get("user_total_contribution") or 0),
    }
    for log in logs:
        log["id"] = str(log["id"])
        log["order_id"] = str(log["order_id"])
        log["user_id"] = str(log["user_id"])
        log["admin_user_id"] = str(log["admin_user_id"])
    return jsonify({"ok": True, "order": order, "user_stats": stats, "review_logs": logs})


@app.post("/api/admin/orders/<order_id>/status")
def admin_update_order_status(order_id):
    admin, error = require_admin()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    status = (body.get("status") or "").strip()
    note = (body.get("review_note") or "").strip()[:500]
    allowed = {"pending", "ai_passed", "certified", "failed", "duplicate_suspected", "cheat_suspected"}
    if status not in allowed:
        return jsonify({"ok": False, "message": "订单状态不正确。"}), 400
    if status == "failed" and not note:
        return jsonify({"ok": False, "message": "审核不通过必须填写原因。"}), 400
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, user_id, product_id, order_no, purchase_amount, status, referrer_user_id FROM member_orders WHERE id = %s",
                (int(order_id),),
            )
            order = cur.fetchone()
            if not order:
                return jsonify({"ok": False, "message": "订单不存在。"}), 404
            old_status = order["status"]
            cur.execute(
                "UPDATE member_orders SET status = %s, review_note = %s WHERE id = %s",
                (status, note, int(order_id)),
            )
            cur.execute(
                """
                INSERT INTO member_order_review_logs
                  (order_id, user_id, admin_user_id, old_status, new_status, review_note)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (int(order_id), order["user_id"], admin["id"], old_status, status, note),
            )
            amount = Decimal(str(order["purchase_amount"] or "0"))
            contribution = purchase_contribution_points(amount)
            if old_status != "certified" and status == "certified":
                cur.execute(
                    """
                    UPDATE member_users
                    SET total_purchase_amount = total_purchase_amount + %s,
                        points = points + %s,
                        contribution_value = contribution_value + %s,
                        level_name = CASE
                          WHEN total_purchase_amount + %s >= 1000 THEN '核心会员'
                          WHEN total_purchase_amount + %s >= 300 THEN '进阶会员'
                          ELSE level_name
                        END
                    WHERE id = %s
                    """,
                    (amount, contribution, contribution, amount, amount, order["user_id"]),
                )
                add_contribution_log(
                    cur,
                    order["user_id"],
                    contribution,
                    "purchase_certified",
                    f"订单 {order.get('order_no') or order_id} 审核通过，实付款 ¥{amount}",
                    product_id=order.get("product_id"),
                    order_id=order["id"],
                )
                referrer_user_id = order.get("referrer_user_id")
                referral_points = referral_contribution_points(amount)
                if referrer_user_id and referral_points > 0 and int(referrer_user_id) != int(order["user_id"]):
                    try:
                        cur.execute(
                            """
                            INSERT INTO member_referral_rewards
                              (order_id, referrer_user_id, buyer_user_id, product_id, purchase_amount, points, status)
                            VALUES (%s, %s, %s, %s, %s, %s, 'granted')
                            """,
                            (
                                order["id"],
                                referrer_user_id,
                                order["user_id"],
                                order.get("product_id"),
                                amount,
                                referral_points,
                            ),
                        )
                        cur.execute(
                            """
                            UPDATE member_users
                            SET points = points + %s,
                                contribution_value = contribution_value + %s
                            WHERE id = %s
                            """,
                            (referral_points, referral_points, referrer_user_id),
                        )
                        add_contribution_log(
                            cur,
                            referrer_user_id,
                            referral_points,
                            "friend_purchase_reward",
                            f"好友购买订单 {order.get('order_no') or order_id} 审核通过，获得实付金额10%贡献值",
                            product_id=order.get("product_id"),
                            order_id=order["id"],
                        )
                    except pymysql.err.IntegrityError:
                        pass
            elif old_status == "certified" and status != "certified":
                cur.execute(
                    """
                    UPDATE member_users
                    SET total_purchase_amount = GREATEST(total_purchase_amount - %s, 0),
                        points = GREATEST(points - %s, 0),
                        contribution_value = GREATEST(contribution_value - %s, 0)
                    WHERE id = %s
                    """,
                    (amount, contribution, contribution, order["user_id"]),
                )
                add_contribution_log(
                    cur,
                    order["user_id"],
                    -contribution,
                    "purchase_reverted",
                    f"订单 {order.get('order_no') or order_id} 取消认证，扣回实付款贡献值",
                    product_id=order.get("product_id"),
                    order_id=order["id"],
                )
                cur.execute(
                    """
                    SELECT id, referrer_user_id, points
                    FROM member_referral_rewards
                    WHERE order_id = %s AND status = 'granted'
                    """,
                    (order["id"],),
                )
                referral_reward = cur.fetchone()
                if referral_reward:
                    cur.execute(
                        """
                        UPDATE member_users
                        SET points = GREATEST(points - %s, 0),
                            contribution_value = GREATEST(contribution_value - %s, 0)
                        WHERE id = %s
                        """,
                        (referral_reward["points"], referral_reward["points"], referral_reward["referrer_user_id"]),
                    )
                    cur.execute(
                        "UPDATE member_referral_rewards SET status = 'reverted' WHERE id = %s",
                        (referral_reward["id"],),
                    )
                    add_contribution_log(
                        cur,
                        referral_reward["referrer_user_id"],
                        -int(referral_reward["points"] or 0),
                        "friend_purchase_reverted",
                        f"好友购买订单 {order.get('order_no') or order_id} 取消认证，扣回分享奖励",
                        product_id=order.get("product_id"),
                        order_id=order["id"],
                    )
    return jsonify({"ok": True})


@app.get("/api/admin/justoneapi/stats")
def admin_justoneapi_stats():
    admin, error = require_admin()
    if error:
        return error
    ensure_schema()

    today = date.today()
    balance_result = justoneapi_get("/user/get-balance")
    record_result = justoneapi_get(
        "/user/get-record",
        {"orderYear": today.year, "orderMonth": today.month},
    )

    balance_response = balance_result.get("response") if balance_result.get("ok") else None
    record_response = record_result.get("response") if record_result.get("ok") else None
    balance_value = find_value_by_keys(balance_response, ("balance", "amount", "money", "remaining", "remain", "余额"))
    record_summary = summarize_justoneapi_record(record_response) if record_response else {"today_count": 0, "matched_items": []}

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                  COUNT(*) AS local_total,
                  SUM(CASE WHEN billed = 1 THEN 1 ELSE 0 END) AS local_billed,
                  COALESCE(SUM(cost), 0) AS local_cost
                FROM justoneapi_usage_logs
                WHERE DATE(created_at) = CURRENT_DATE()
                """
            )
            local = cur.fetchone() or {}

    today_count = int(record_summary.get("today_count") or 0)
    local_billed = int(local.get("local_billed") or 0)
    effective_count = today_count or local_billed
    estimated_cost = JUSTONEAPI_COMMENT_COST * Decimal(effective_count)

    return jsonify(
        {
            "ok": True,
            "configured": bool(justoneapi_token()),
            "base_url": JUSTONEAPI_BASE_URL,
            "comment_endpoint": JUSTONEAPI_COMMENT_ENDPOINT,
            "comment_unit_cost": str(JUSTONEAPI_COMMENT_COST),
            "balance": {
                "ok": bool(balance_result.get("ok")),
                "value": balance_value,
                "message": balance_result.get("message") or "",
                "raw": balance_response,
            },
            "usage": {
                "ok": bool(record_result.get("ok")),
                "message": record_result.get("message") or "",
                "date": today.isoformat(),
                "today_count": today_count,
                "monthly_comment_count": int(record_summary.get("monthly_comment_count") or 0),
                "local_total": int(local.get("local_total") or 0),
                "local_billed": local_billed,
                "local_cost": str(local.get("local_cost") or "0.00"),
                "effective_count": effective_count,
                "estimated_comment_cost": f"{estimated_cost:.2f}",
                "matched_items": record_summary.get("matched_items") or [],
                "raw": record_response,
            },
        }
    )


@app.get("/api/admin/comment-screenshots")
def admin_comment_screenshots():
    admin, error = require_admin()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.product_id, u.uploaded_by_user_id,
                       COALESCE(NULLIF(m.nickname, ''), CONCAT('用户昵称', m.member_no)) AS uploaded_by,
                       u.file_url, u.note, u.status, u.recognized_count, u.duplicate_count,
                       u.contribution_points, u.ocr_status, u.ocr_text, u.ocr_error,
                       u.created_at, u.ocr_at, u.recognized_at,
                       p.title AS product_title
                FROM comment_screenshot_uploads u
                JOIN member_users m ON m.id = u.uploaded_by_user_id
                LEFT JOIN douyin_products p ON p.product_id = u.product_id
                ORDER BY FIELD(u.status, 'pending', 'ocr_failed', 'ocr_done', 'recognized', 'rejected'), u.created_at DESC
                LIMIT 200
                """
            )
            rows = cur.fetchall()
    for row in rows:
        row["id"] = str(row["id"])
        row["product_id"] = str(row["product_id"])
        row["uploaded_by_user_id"] = str(row["uploaded_by_user_id"])
    return jsonify({"ok": True, "uploads": rows})


@app.post("/api/admin/comment-screenshots/<upload_id>/recognized-comments")
def admin_recognized_screenshot_comments(upload_id):
    admin, error = require_admin()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"ok": False, "message": "请填写识别后的评论文本。"}), 400
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, product_id, uploaded_by_user_id, status FROM comment_screenshot_uploads WHERE id = %s",
                (int(upload_id),),
            )
            upload = cur.fetchone()
            if not upload:
                return jsonify({"ok": False, "message": "截图记录不存在。"}), 404
            comments = []
            for line in text.splitlines():
                content = re.sub(r"\s+", " ", line).strip()
                if len(content) < 2:
                    continue
                comments.append(
                    normalize_comment(
                        {"Content": content, "UserName": "截图识别", "Rank": body.get("rank_score") or None},
                        upload["product_id"],
                        source_type="screenshot",
                        created_by_user_id=upload["uploaded_by_user_id"],
                    )
                )
            comments = [row for row in comments if row]
            inserted, duplicates = insert_comments(cur, comments)
            points = contribution_for_comments(inserted, duplicates)
            cur.execute(
                """
                UPDATE comment_screenshot_uploads
                SET status = %s, recognized_by_user_id = %s, recognized_count = %s,
                    duplicate_count = %s, contribution_points = %s, recognized_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                ("recognized", admin["id"], inserted, duplicates, points, int(upload_id)),
            )
            if points:
                cur.execute(
                    """
                    UPDATE member_users
                    SET points = points + %s, contribution_value = contribution_value + %s
                    WHERE id = %s
                    """,
                    (points, points, upload["uploaded_by_user_id"]),
                )
    return jsonify({"ok": True, "inserted": inserted, "duplicates": duplicates, "points": points})


@app.post("/api/admin/products/<product_id>/comments/import-justoneapi")
def admin_import_justoneapi_comments(product_id):
    admin, error = require_admin()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    limit = max(1, min(int(body.get("limit") or 100), 300))
    ensure_schema()
    lock_name = f"comment_import:{int(product_id)}"
    scanned = 0
    api_calls = 0
    inserted = 0
    duplicates = 0
    pages = []
    lock_acquired = False
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, 0) AS locked", (lock_name,))
            lock_acquired = bool(cur.fetchone().get("locked"))
            if not lock_acquired:
                return jsonify({"ok": False, "message": "该商品评论正在录入中，请稍后查看结果。"}), 409
            progress = ensure_import_progress(cur, product_id)
            start_page = max(1, int(body.get("start_page") or progress.get("next_page") or 1))
            page = start_page
            max_pages = start_page + 20
            cur.execute(
                """
                UPDATE comment_import_progress
                SET last_status = 'running', last_started_by_user_id = %s,
                    last_started_at = CURRENT_TIMESTAMP, last_message = %s
                WHERE product_id = %s
                """,
                (admin["id"], f"从第 {start_page} 页开始导入", int(product_id)),
            )
            while scanned < limit and page < max_pages:
                result = justoneapi_get(JUSTONEAPI_COMMENT_ENDPOINT, {"itemId": product_id, "page": page})
                response = result.get("response") or {}
                code = response.get("code")
                if result.get("ok") and code in (0, "0", 201, "201"):
                    api_calls += 1
                    log_justoneapi_usage(JUSTONEAPI_COMMENT_ENDPOINT, code, True, JUSTONEAPI_COMMENT_COST)
                if not result.get("ok") or code not in (0, "0", 201, "201"):
                    pages.append({"page": page, "code": code, "count": 0, "message": result.get("message") or response.get("message")})
                    break
                raw_comments = comment_list_from_response(response.get("data"))
                if not raw_comments:
                    pages.append({"page": page, "code": code, "count": 0, "message": "没有更多评论"})
                    break
                take = raw_comments[: max(0, limit - scanned)]
                scanned += len(take)
                rows = [
                    normalize_comment(raw, product_id, source_page=page, source_type="justoneapi", created_by_user_id=admin["id"])
                    for raw in take
                ]
                rows = [row for row in rows if row]
                page_inserted, page_duplicates = insert_comments(cur, rows)
                inserted += page_inserted
                duplicates += page_duplicates + (len(take) - len(rows))
                pages.append({"page": page, "code": code, "count": len(take), "inserted": page_inserted, "duplicates": page_duplicates})
                if len(raw_comments) == 0:
                    break
                page += 1
            points = contribution_for_comments(inserted, duplicates)
            if points:
                cur.execute(
                    """
                    UPDATE member_users
                    SET points = points + %s, contribution_value = contribution_value + %s
                    WHERE id = %s
                    """,
                    (points, points, admin["id"]),
                )
            status = "success" if api_calls else "failed"
            message = f"从第 {start_page} 页开始，扫描 {scanned} 条，新增 {inserted} 条，重复/空 {duplicates} 条"
            cur.execute(
                """
                UPDATE comment_import_progress
                SET next_page = GREATEST(%s, next_page),
                    total_api_calls = total_api_calls + %s,
                    total_scanned = total_scanned + %s,
                    total_inserted = total_inserted + %s,
                    total_duplicates = total_duplicates + %s,
                    last_status = %s,
                    last_message = %s,
                    last_finished_at = CURRENT_TIMESTAMP
                WHERE product_id = %s
                """,
                (page, api_calls, scanned, inserted, duplicates, status, message[:500], int(product_id)),
            )
            cur.execute("SELECT * FROM comment_import_progress WHERE product_id = %s", (int(product_id),))
            progress = public_import_progress(cur.fetchone())
            cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
            lock_acquired = False
    return jsonify(
        {
            "ok": True,
            "start_page": start_page,
            "scanned": scanned,
            "inserted": inserted,
            "duplicates": duplicates,
            "api_calls": api_calls,
            "points": points,
            "next_page": page,
            "progress": progress,
            "pages": pages,
        }
    )


@app.get("/api/admin/products/<product_id>/comments/import-progress")
def admin_comment_import_progress(product_id):
    admin, error = require_admin()
    if error:
        return error
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            progress = ensure_import_progress(cur, product_id)
    return jsonify({"ok": True, "progress": public_import_progress(progress)})


@app.post("/api/admin/comments/<comment_id>/review")
def admin_review_comment(comment_id):
    admin, error = require_admin()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    status = (body.get("status") or "").strip()
    if status not in {"approved", "rejected"}:
        return jsonify({"ok": False, "message": "审核状态不正确。"}), 400
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE douyin_comments SET review_status = %s WHERE comment_id = %s",
                (status, int(comment_id)),
            )
            if not cur.rowcount:
                return jsonify({"ok": False, "message": "没有找到这条评论。"}), 404
    return jsonify({"ok": True, "message": "评论审核状态已更新。", "status": status})


@app.get("/api/products/<product_id>/comments")
def product_comments(product_id):
    user = current_user()
    is_admin = bool(user and (user.get("role") or "user") == "admin")
    visibility_sql = "" if is_admin else "AND c.review_status = 'approved' AND (c.rank_score IS NULL OR c.rank_score = 0 OR c.rank_score > 3)"
    ensure_schema()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT c.comment_id, c.product_id, c.comment_time, c.rank_score, c.rank_product,
                       c.sku, c.price, c.user_name, c.content, c.likes, c.source_page,
                       c.source_type, c.source_upload_id, u.file_url AS screenshot_file_url,
                       c.review_status, c.created_at
                FROM douyin_comments c
                LEFT JOIN comment_screenshot_uploads u ON u.id = c.source_upload_id
                WHERE c.product_id = %s
                  {visibility_sql}
                ORDER BY c.comment_time DESC
                LIMIT 2000
                """,
                (int(product_id),),
            )
            comments = cur.fetchall()
    for row in comments:
        row["screenshot_preview_url"] = screenshot_preview_url_from_file_url(row.get("screenshot_file_url"))
    comments = [stringify_ids(row) for row in comments]
    return jsonify({"ok": True, "comments": comments})


if __name__ == "__main__":
    ensure_schema()
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "8099")))
