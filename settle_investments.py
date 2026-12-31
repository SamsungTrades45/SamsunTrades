import json
import os
import time
from datetime import datetime, timezone
import requests

DATABASE_URL = os.getenv(
    "FIREBASE_DB_URL",
    "https://samsungtrades-16334-default-rtdb.firebaseio.com",
).rstrip("/")
DB_SECRET = os.getenv("FIREBASE_DB_SECRET", "")  # Optional (Database Secret / Auth token)
CHECK_INTERVAL_SEC = int(os.getenv("CHECK_INTERVAL_SEC", "60"))
DAY_MS = 24 * 60 * 60 * 1000


def auth_params():
    return {"auth": DB_SECRET} if DB_SECRET else {}


def rtdb_get(path: str):
    url = f"{DATABASE_URL}/{path.lstrip('/')}.json"
    r = requests.get(url, params=auth_params(), timeout=20)
    r.raise_for_status()
    return r.json()


def rtdb_patch(path: str, data: dict):
    url = f"{DATABASE_URL}/{path.lstrip('/')}.json"
    r = requests.patch(url, params=auth_params(), json=data, timeout=20)
    r.raise_for_status()
    return r.json()


def rtdb_put_if_absent(path: str, data: dict) -> bool:
    """Optimistic lock via ETag so double settlement does not happen."""
    url = f"{DATABASE_URL}/{path.lstrip('/')}.json"
    params = auth_params()
    headers = {"X-Firebase-ETag": "true"}

    g = requests.get(url, params=params, headers=headers, timeout=20)
    g.raise_for_status()
    etag = g.headers.get("ETag")
    current = g.json()

    if current is not None:
        return False

    put_headers = {"if-match": etag} if etag else {}
    p = requests.put(url, params=params, headers=put_headers, json=data, timeout=20)
    if p.status_code == 412:
        return False
    p.raise_for_status()
    return True


def round_money(val) -> float:
    return round(float(val or 0), 2)


def parse_iso_to_ms(iso_str: str):
    if not iso_str or not isinstance(iso_str, str):
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


def settle_investment_for_user(uid: str, inv_id: str, inv: dict, now_ms: int):
    if not isinstance(inv, dict):
        return
    if inv.get("status") in ("expired", "completed"):
        return

    start_ms = parse_iso_to_ms(inv.get("purchasedAt"))
    if start_ms is None:
        return

    total_days = max(1, int(inv.get("days", 1)))
    daily_earning = round_money(inv.get("dailyEarning", 0))
    if daily_earning <= 0:
        return

    elapsed_ms = now_ms - start_ms
    if elapsed_ms < DAY_MS:
        return

    eligible_days = min(total_days, elapsed_ms // DAY_MS)
    already_settled = int(inv.get("settledDays", 0))
    inv_path = f"users/{uid}/investments/{inv_id}"

    if eligible_days <= already_settled:
        if already_settled >= total_days and inv.get("status") != "expired":
            rtdb_patch(inv_path, {"status": "expired"})
        return

    now_iso = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).isoformat()
    claimed_days = 0

    for day_num in range(already_settled + 1, eligible_days + 1):
        lock_path = f"{inv_path}/settlements/day_{day_num}"
        payload = {"day": day_num, "amount": daily_earning, "settledAt": now_iso}
        if rtdb_put_if_absent(lock_path, payload):
            claimed_days += 1

    if claimed_days <= 0:
        return

    final_credit = round_money(claimed_days * daily_earning)
    bal_path = f"users/{uid}/balance"

    # Retry loop for optimistic balance update
    for _ in range(5):
        url = f"{DATABASE_URL}/{bal_path}.json"
        headers = {"X-Firebase-ETag": "true"}
        g = requests.get(url, params=auth_params(), headers=headers, timeout=20)
        g.raise_for_status()
        etag = g.headers.get("ETag")
        current_bal = round_money(g.json() or 0)
        new_bal = round_money(current_bal + final_credit)

        put_headers = {"if-match": etag} if etag else {}
        p = requests.put(url, params=auth_params(), headers=put_headers, json=new_bal, timeout=20)
        if p.status_code != 412:
            p.raise_for_status()
            break

    new_settled_total = already_settled + claimed_days
    updates = {
        "settledDays": new_settled_total,
        "totalEarnedSoFar": round_money(round_money(inv.get("totalEarnedSoFar", 0)) + final_credit),
        "lastSettledAt": now_iso,
    }
    if new_settled_total >= total_days:
        updates["status"] = "expired"

    rtdb_patch(inv_path, updates)
    print(f"[SETTLED] uid={uid} inv={inv_id} +₹{final_credit} ({claimed_days}d) -> {new_settled_total}/{total_days}")


def run_settlement_cycle():
    now_ms = int(time.time() * 1000)
    try:
        users = rtdb_get("users")
        if not isinstance(users, dict):
            return
        for uid, user_data in users.items():
            if not isinstance(user_data, dict):
                continue
            investments = user_data.get("investments")
            if not isinstance(investments, dict):
                continue
            for inv_id, inv in investments.items():
                try:
                    settle_investment_for_user(uid, inv_id, inv, now_ms)
                except Exception as err:
                    print(f"[ITEM ERROR] uid={uid} inv={inv_id}: {err}")
    except Exception as err:
        print(f"[CYCLE ERROR] {err}")


if __name__ == "__main__":
    print(f"REST investment auto-settlement started. Interval: {CHECK_INTERVAL_SEC}s")
    while True:
        run_settlement_cycle()
        time.sleep(CHECK_INTERVAL_SEC)
