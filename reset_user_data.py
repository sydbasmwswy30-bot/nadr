#!/usr/bin/env python3
"""Explicitly reset VELTRA user/test data while preserving shop configuration.

Default mode is dry-run. No database is modified unless --apply is passed.
The script creates a timestamped SQLite backup before deleting anything.
"""
from __future__ import annotations
import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

SHOP_TABLES = {
    "users", "orders", "order_status_history", "wallet_transactions", "wallet_transfers",
    "wallet_topups", "wallet_topup_hidden", "wallet_topup_status_history", "wallet_receipts",
    "wallet_payment_claims", "wallet_payment_reports", "wallet_webhook_events", "veltra_ai_blupal_invoices",
    "support_tickets", "support_ticket_messages", "support_form_sessions", "support_active_tickets",
    "mediator_requests", "ton_purchase_requests", "gift_star_topups", "star_redemption_requests",
    "seyed_group_transfer_intents", "security_cases", "security_case_messages", "user_blocks",
    "user_menu_routes", "user_menu_state", "miniapp_checkout_sessions", "miniapp_google_accounts",
    "miniapp_google_oauth_states", "miniapp_notification_reads", "coupon_usage", "loyalty_redemptions",
    "referral_commissions", "referral_coupon_audit", "referral_kyc_reward_ledger", "referral_reward_ledger",
    "reward_mission_claims", "reward_stars_ledger", "earnings_operations", "admin_audit_log",
}
AI_TABLES = {
    "seyed_ai_conversation_media", "seyed_ai_conversation_messages", "seyed_ai_conversation_pin_notifications",
    "seyed_ai_conversation_pin_recovery_codes", "seyed_ai_conversation_pin_security_events",
    "seyed_ai_conversation_pin_sessions", "seyed_ai_conversation_pins", "seyed_ai_conversations",
    "seyed_ai_group_messages", "seyed_ai_preferences", "seyed_ai_processed_updates",
    "veltra_ai_business_audit", "veltra_ai_business_invitations", "veltra_ai_business_invoices",
    "veltra_ai_business_memberships", "veltra_ai_business_payments", "veltra_ai_businesses",
    "veltra_ai_conversation_projects", "veltra_ai_credit_invoices", "veltra_ai_credit_usage",
    "veltra_ai_idempotency", "veltra_ai_message_feedback", "veltra_ai_metering_events",
    "veltra_ai_projects", "veltra_ai_subscription_invoices", "veltra_ai_subscription_payments",
    "veltra_ai_subscriptions", "veltra_ai_usage_daily", "veltra_ai_user_memories", "veltra_ai_vault_items",
    "veltra_ai_wallet_transactions", "veltra_ai_wallets", "veltra_id_accounts", "veltra_id_oidc_transactions",
    "veltra_id_pin_reauth_replays", "veltra_id_rate_limits", "veltra_id_recovery_codes",
    "veltra_id_sessions", "veltra_id_telegram_links",
}


def existing_tables(con: sqlite3.Connection) -> set[str]:
    return {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def backup_database(path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(path.name + f".before-user-reset-{stamp}.bak")
    src = sqlite3.connect(str(path), timeout=30)
    dst = sqlite3.connect(str(backup), timeout=30)
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()
    return backup


def process_database(path: Path, label: str, table_allowlist: set[str], apply: bool) -> dict:
    if not path.exists():
        print(f"[{label}] فایل دیتابیس پیدا نشد؛ رد شد: {path}")
        return {"path": str(path), "missing": True, "deleted": {}}
    con = sqlite3.connect(str(path), timeout=30)
    try:
        con.execute("PRAGMA busy_timeout=30000")
        tables = existing_tables(con)
        selected = sorted(tables & table_allowlist)
        counts = {}
        for table in selected:
            # table names are taken only from the SQLite schema/allow-list.
            counts[table] = int(con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        print(f"\n[{label}] {path}")
        print("جداول دادهٔ کاربر:")
        if not counts:
            print("  جدول قابل پاک‌سازی پیدا نشد.")
        for table, count in counts.items():
            print(f"  {table}: {count}")
        if not apply:
            return {"path": str(path), "missing": False, "deleted": counts, "dry_run": True}
        backup = backup_database(path)
        con.execute("PRAGMA foreign_keys=OFF")
        con.execute("BEGIN IMMEDIATE")
        for table in selected:
            con.execute(f'DELETE FROM "{table}"')
        # Reward credits were wallet-dependent; preserve mission definitions but clear that old payout setting.
        if "reward_missions" in tables:
            cols = {str(r[1]) for r in con.execute('PRAGMA table_info("reward_missions")')}
            if "reward_credit_toman" in cols:
                con.execute("UPDATE reward_missions SET reward_credit_toman=0")
        # Remove generated referral coupons only; preserve manager-created discount configuration.
        if "discount_codes" in tables:
            cols = {str(r[1]) for r in con.execute('PRAGMA table_info("discount_codes")')}
            if "created_by" in cols:
                con.execute("DELETE FROM discount_codes WHERE UPPER(COALESCE(code,'')) LIKE 'SP-%'")
        if "sqlite_sequence" in tables:
            for table in selected:
                con.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
        con.commit()
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        print(f"نسخهٔ پشتیبان ساخته شد: {backup}")
        print("پاک‌سازی انجام شد.")
        return {"path": str(path), "missing": False, "deleted": counts, "backup": str(backup), "applied": True}
    except Exception:
        try: con.rollback()
        except sqlite3.Error: pass
        raise
    finally:
        con.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Reset VELTRA user/test data with automatic backups.")
    parser.add_argument("--apply", action="store_true", help="perform deletion; without this flag the script only reports counts")
    parser.add_argument("--shop-db", default=os.getenv("SEYED_DB_PATH") or os.getenv("DB_PATH") or "/data/shop.db")
    parser.add_argument("--ai-db", default=os.getenv("VELTRA_AI_DB_PATH") or "")
    args = parser.parse_args()
    shop = Path(args.shop_db).expanduser().resolve()
    ai_raw = str(args.ai_db or "").strip()
    ai = Path(ai_raw).expanduser().resolve() if ai_raw else shop.with_name("veltra_ai.db")
    if ai == shop:
        print("خطا: مسیر دیتابیس هوش مصنوعی نباید با دیتابیس فروشگاه یکی باشد.", file=sys.stderr)
        return 2
    mode = "اعمال تغییرات" if args.apply else "پیش‌نمایش (بدون حذف)"
    print(f"حالت اجرا: {mode}")
    if not args.apply:
        print("برای حذف واقعی، پس از توقف ربات دستور را با --apply اجرا کن.")
    process_database(shop, "SHOP", SHOP_TABLES, args.apply)
    process_database(ai, "VELTRA AI", AI_TABLES, args.apply)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
