import os
import re
from flask import Flask, request, jsonify
import pymysql

app = Flask(__name__)

ADMIN_PIN = os.environ.get("ADMIN_PIN", "1234")
MAX_QTY_PER_BREAD = 5  # 메뉴당 1인 최대 예약 가능 수량

def get_db():
    return pymysql.connect(
        host=os.environ.get("DB_HOST", "db"),
        user=os.environ.get("DB_USER", "root"),
        password=os.environ.get("DB_PASS", "rootpassword"),
        database=os.environ.get("DB_NAME", "sungsimdang"),
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False
    )

def check_pin():
    return request.headers.get("X-Admin-Pin") == ADMIN_PIN

@app.route("/api/health")
def health():
    return jsonify({"status": "ok"})

# 1. 빵 목록 및 남은 수량 조회
@app.route("/api/breads", methods=["GET"])
def get_breads():
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, price, image_url, remaining_qty FROM breads ORDER BY id")
            breads = cur.fetchall()
            for b in breads:
                b["is_sold_out"] = (b["remaining_qty"] <= 0)
                b["max_per_order"] = MAX_QTY_PER_BREAD
        return jsonify(breads)
    finally:
        conn.close()

# 2. 운영자: 회차 생산 수량 등록(+) 또는 품절 초기화(0)
@app.route("/api/admin/breads/<int:bread_id>/restock", methods=["POST"])
def restock_bread(bread_id):
    if not check_pin():
        return jsonify({"error": "관리자 PIN이 일치하지 않습니다."}), 401
    data = request.get_json() or {}
    mode = data.get("mode", "add")
    qty = int(data.get("qty", 0))

    conn = get_db()
    try:
        with conn.cursor() as cur:
            if mode == "reset":
                cur.execute("UPDATE breads SET remaining_qty = 0 WHERE id = %s", (bread_id,))
            else:
                if qty <= 0:
                    return jsonify({"error": "추가 수량은 1 이상이어야 합니다."}), 400
                cur.execute("UPDATE breads SET remaining_qty = remaining_qty + %s WHERE id = %s", (qty, bread_id))
        conn.commit()
        return jsonify({"message": "수량이 반영되었습니다."})
    finally:
        conn.close()

# 3. 모바일/현장 대기 등록 및 빵 예약 (데드락 방지 + 대기번호 중복 방지 + 1인 수량 제한)
@app.route("/api/waitings", methods=["POST"])
def create_waiting():
    data = request.get_json() or {}
    channel = data.get("channel", "MOBILE")
    customer_name = (data.get("customer_name") or "").strip()
    phone_last4 = (data.get("phone_last4") or "").strip()
    raw_items = data.get("items", [])

    if channel not in ("MOBILE", "ONSITE"):
        return jsonify({"error": "잘못된 접수 경로입니다."}), 400
    if channel == "ONSITE" and not check_pin():
        return jsonify({"error": "관리자 PIN이 필요합니다."}), 401
    if not customer_name:
        return jsonify({"error": "손님 이름을 입력해 주세요."}), 400

    # 동명이인 구분용 전화번호 뒷 4자리 검증 (모바일 필수, 현장 미입력 시 0000)
    if channel == "MOBILE":
        if not re.fullmatch(r"\d{4}", phone_last4):
            return jsonify({"error": "전화번호 뒷 4자리(숫자 4자리)를 입력해 주세요."}), 400
    else:
        if not phone_last4:
            phone_last4 = "0000"
        elif not re.fullmatch(r"\d{4}", phone_last4):
            return jsonify({"error": "전화번호 뒷 4자리는 숫자 4자리여야 합니다."}), 400

    # 동일 bread_id 합산 및 1인 구매 제한 검증
    merged = {}
    for i in raw_items:
        bid = int(i.get("bread_id", 0))
        qty = int(i.get("quantity", 0))
        if bid > 0 and qty > 0:
            merged[bid] = merged.get(bid, 0) + qty

    if not merged:
        return jsonify({"error": "최소 1개 이상의 빵을 선택해 주세요."}), 400

    for bid, qty in merged.items():
        if qty > MAX_QTY_PER_BREAD:
            return jsonify({"error": f"빵 종류당 최대 {MAX_QTY_PER_BREAD}개까지만 예약할 수 있습니다."}), 400

    # 데드락(교착 상태) 방지를 위해 항상 bread_id 오름차순으로 잠금 획득
    sorted_items = sorted(merged.items(), key=lambda x: x[0])

    conn = get_db()
    try:
        with conn.cursor() as cur:
            # 0) 진행 중(대기/호출) 중복 예약 차단 (같은 이름 + 전화번호 뒷 4자리)
            cur.execute(
                """SELECT waiting_number, status FROM waitings
                   WHERE service_date = CURDATE()
                     AND customer_name = %s
                     AND phone_last4 = %s
                     AND status IN ('WAITING', 'CALLED')
                   LIMIT 1 FOR UPDATE""",
                (customer_name, phone_last4)
            )
            existing = cur.fetchone()
            if existing:
                conn.rollback()
                return jsonify({
                    "error": f"이미 진행 중인 예약(대기번호 {existing['waiting_number']}번)이 있습니다. 수령 완료 또는 취소 후 다시 예약해 주세요."
                }), 409

            total_price = 0
            # 1) 정렬된 순서대로 재고 행 잠금(FOR UPDATE) 및 수량 확인
            for bid, qty in sorted_items:
                cur.execute("SELECT name, price, remaining_qty FROM breads WHERE id = %s FOR UPDATE", (bid,))
                bread = cur.fetchone()
                if not bread:
                    conn.rollback()
                    return jsonify({"error": "존재하지 않는 빵입니다."}), 404
                if bread["remaining_qty"] < qty:
                    conn.rollback()
                    return jsonify({"error": f"'{bread['name']}' 남은 수량이 부족합니다. (남은 수량: {bread['remaining_qty']}개)"}), 409
                total_price += bread["price"] * qty

            # 2) 재고 차감
            for bid, qty in sorted_items:
                cur.execute("UPDATE breads SET remaining_qty = remaining_qty - %s WHERE id = %s", (qty, bid))

            # 3) 당일 대기번호 원자적 발급 (중복 발급 원천 차단)
            cur.execute(
                "INSERT INTO daily_counters (service_date, last_number) VALUES (CURDATE(), 0) "
                "ON DUPLICATE KEY UPDATE last_number = last_number"
            )
            cur.execute("SELECT last_number FROM daily_counters WHERE service_date = CURDATE() FOR UPDATE")
            next_num = cur.fetchone()["last_number"] + 1
            cur.execute("UPDATE daily_counters SET last_number = %s WHERE service_date = CURDATE()", (next_num,))

            # 4) 대기열 및 예약 상세 저장
            cur.execute(
                """INSERT INTO waitings (service_date, waiting_number, channel, customer_name, phone_last4, total_price, payment_status, status)
                   VALUES (CURDATE(), %s, %s, %s, %s, %s, 'UNPAID_RESERVED', 'WAITING')""",
                (next_num, channel, customer_name, phone_last4, total_price)
            )
            waiting_id = cur.lastrowid

            for bid, qty in sorted_items:
                cur.execute(
                    "INSERT INTO reservation_items (waiting_id, bread_id, quantity) VALUES (%s, %s, %s)",
                    (waiting_id, bid, qty)
                )

        conn.commit()
        return jsonify({
            "waiting_id": waiting_id,
            "waiting_number": next_num,
            "total_price": total_price,
            "message": "대기 등록 및 빵 예약이 완료되었습니다."
        }), 201
    except Exception as e:
        conn.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

# 4. 손님: 대기번호 조회 (전화번호 뒷 4자리 일치 시에만 상세 내역 반환)
@app.route("/api/waitings/<int:waiting_number>", methods=["GET"])
def get_waiting_status(waiting_number):
    input_phone = (request.args.get("phone_last4") or "").strip()
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT * FROM waitings
                   WHERE service_date = CURDATE() AND waiting_number = %s
                   LIMIT 1""",
                (waiting_number,)
            )
            w = cur.fetchone()
            if not w:
                return jsonify({"error": "오늘 발급된 대기 번호가 아닙니다."}), 404

            ahead_count = 0
            if w["status"] == "WAITING":
                cur.execute(
                    """SELECT COUNT(*) AS cnt FROM waitings
                       WHERE service_date = CURDATE() AND status = 'WAITING' AND id < %s""",
                    (w["id"],)
                )
                ahead_count = cur.fetchone()["cnt"]

            is_verified = bool(input_phone and input_phone == w["phone_last4"])
            phone_mismatch = bool(input_phone and input_phone != w["phone_last4"])

            result = {
                "waiting_number": w["waiting_number"],
                "status": w["status"],
                "ahead_count": ahead_count,
                "is_verified": is_verified,
                "phone_mismatch": phone_mismatch
            }

            if is_verified:
                cur.execute(
                    """SELECT b.name, ri.quantity, b.price
                       FROM reservation_items ri JOIN breads b ON ri.bread_id = b.id
                       WHERE ri.waiting_id = %s""",
                    (w["id"],)
                )
                result.update({
                    "channel": w["channel"],
                    "customer_name": w["customer_name"],
                    "phone_last4": w["phone_last4"],
                    "payment_status": w["payment_status"],
                    "total_price": w["total_price"],
                    "items": cur.fetchall()
                })

        return jsonify(result)
    finally:
        conn.close()

# 5. 운영자: 통합 대기열 조회
@app.route("/api/admin/waitings", methods=["GET"])
def admin_get_waitings():
    if not check_pin():
        return jsonify({"error": "인증 실패"}), 401
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT * FROM waitings
                   WHERE service_date = CURDATE()
                   ORDER BY id ASC"""
            )
            waitings = cur.fetchall()
            for w in waitings:
                cur.execute(
                    """SELECT b.name, ri.quantity
                       FROM reservation_items ri JOIN breads b ON ri.bread_id = b.id
                       WHERE ri.waiting_id = %s""",
                    (w["id"],)
                )
                w["items"] = cur.fetchall()
                w["created_at"] = w["created_at"].strftime("%H:%M:%S")
                w["service_date"] = str(w["service_date"])
        return jsonify(waitings)
    finally:
        conn.close()

# 6. 운영자: 대기 상태 변경 (노쇼/취소 시 트랜잭션 재고 자동 복구)
@app.route("/api/admin/waitings/<int:waiting_id>/status", methods=["PATCH"])
def update_waiting_status(waiting_id):
    if not check_pin():
        return jsonify({"error": "인증 실패"}), 401
    new_status = (request.get_json() or {}).get("status")
    if new_status not in ("WAITING", "CALLED", "COMPLETED", "CANCELLED"):
        return jsonify({"error": "잘못된 상태값입니다."}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM waitings WHERE id = %s FOR UPDATE", (waiting_id,))
            w = cur.fetchone()
            if not w:
                conn.rollback()
                return jsonify({"error": "존재하지 않는 대기 내역입니다."}), 404

            # 이미 완료되거나 취소된 건은 중복 처리 방지
            if w["status"] in ("COMPLETED", "CANCELLED"):
                conn.rollback()
                return jsonify({"error": "이미 수령 완료 또는 취소 처리된 내역입니다."}), 409

            if new_status == "COMPLETED":
                cur.execute(
                    "UPDATE waitings SET status = 'COMPLETED', payment_status = 'PAID_ONSITE' WHERE id = %s",
                    (waiting_id,)
                )
            elif new_status == "CANCELLED":
                # 예약했던 빵 수량을 bread_id 오름차순으로 잠그고 재고 복구
                cur.execute(
                    "SELECT bread_id, quantity FROM reservation_items WHERE waiting_id = %s ORDER BY bread_id ASC",
                    (waiting_id,)
                )
                items = cur.fetchall()
                for item in items:
                    cur.execute("SELECT id FROM breads WHERE id = %s FOR UPDATE", (item["bread_id"],))
                    cur.execute(
                        "UPDATE breads SET remaining_qty = remaining_qty + %s WHERE id = %s",
                        (item["quantity"], item["bread_id"])
                    )
                cur.execute("UPDATE waitings SET status = 'CANCELLED' WHERE id = %s", (waiting_id,))
            else:
                cur.execute("UPDATE waitings SET status = %s WHERE id = %s", (new_status, waiting_id))

        conn.commit()
        return jsonify({"message": "상태가 변경되었습니다."})
    except Exception as e:
        conn.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

# 6-2. 운영자: 다음 N명(기본 5명) 대기 손님 일괄 호출
@app.route("/api/admin/waitings/call-next", methods=["POST"])
def call_next_waitings():
    if not check_pin():
        return jsonify({"error": "인증 실패"}), 401
    data = request.get_json(silent=True) or {}
    try:
        count = int(data.get("count", 5))
    except (TypeError, ValueError):
        count = 5
    count = max(1, min(count, 20))

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, waiting_number FROM waitings
                   WHERE service_date = CURDATE() AND status = 'WAITING'
                   ORDER BY id ASC
                   LIMIT %s FOR UPDATE""",
                (count,)
            )
            targets = cur.fetchall()
            if not targets:
                conn.rollback()
                return jsonify({
                    "called_count": 0,
                    "called_numbers": [],
                    "message": "호출할 대기 손님이 없습니다."
                })

            target_ids = [t["id"] for t in targets]
            called_numbers = [t["waiting_number"] for t in targets]
            placeholders = ",".join(["%s"] * len(target_ids))
            cur.execute(
                f"UPDATE waitings SET status = 'CALLED' WHERE id IN ({placeholders})",
                tuple(target_ids)
            )

        conn.commit()
        nums_str = ", ".join(f"{n}번" for n in called_numbers)
        return jsonify({
            "called_count": len(called_numbers),
            "called_numbers": called_numbers,
            "message": f"대기번호 {nums_str} ({len(called_numbers)}명)을 일괄 호출했습니다."
        })
    except Exception as e:
        conn.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

# 7. 운영자: 영업 종료 후 당일 정산 내역 조회 (취소/노쇼 건은 빵 예약 합계에서 제외)
@app.route("/api/admin/summary", methods=["GET"])
def admin_summary():
    if not check_pin():
        return jsonify({"error": "인증 실패"}), 401
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT b.name,
                          COALESCE(SUM(CASE WHEN w.id IS NOT NULL THEN ri.quantity ELSE 0 END), 0) AS total_reserved
                   FROM breads b
                   LEFT JOIN reservation_items ri ON b.id = ri.bread_id
                   LEFT JOIN waitings w ON ri.waiting_id = w.id
                        AND w.service_date = CURDATE()
                        AND w.status != 'CANCELLED'
                   GROUP BY b.id, b.name
                   ORDER BY b.id"""
            )
            bread_summary = cur.fetchall()

            cur.execute(
                """SELECT waiting_number, channel, customer_name, phone_last4, total_price, payment_status, status
                   FROM waitings
                   WHERE service_date = CURDATE()
                   ORDER BY waiting_number ASC"""
            )
            waiting_summary = cur.fetchall()
        return jsonify({
            "bread_summary": bread_summary,
            "waiting_summary": waiting_summary
        })
    finally:
        conn.close()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)