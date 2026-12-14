import os
import random
import re
import threading
import time
from flask import Flask, request, jsonify
import pymysql

app = Flask(__name__)

ADMIN_PIN = os.environ.get("ADMIN_PIN", "1234")
MAX_QTY_PER_BREAD = 5  # 메뉴당 1인 최대 예약 가능 수량
MAX_CALLED_CAPACITY = 5  # 길가 혼잡 방지를 위한 매장 앞 최대 동시 호출 정원
MAX_CONCURRENT_RESERVATIONS = 10  # Gunicorn 워커당 동시 예약 트랜잭션 상한 (2워커 기준 전체 최대 20개)
RESERVE_SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENT_RESERVATIONS)

def get_db():
    return pymysql.connect(
        host=os.environ.get("DB_HOST", "db"),
        user=os.environ.get("DB_USER", "root"),
        password=os.environ.get("DB_PASS", "rootpassword"),
        database=os.environ.get("DB_NAME", "sungsimdang"),
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
        connect_timeout=5,
        read_timeout=10,
        write_timeout=10
    )

def ensure_schema():
    """기존 DB 볼륨에도 운영 설정 테이블 및 동시성 최적화 인덱스가 없으면 안전하게 생성"""
    try:
        conn = get_db()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """CREATE TABLE IF NOT EXISTS store_settings (
                           setting_key VARCHAR(50) PRIMARY KEY,
                           setting_value VARCHAR(50) NOT NULL
                       )"""
                )
                cur.execute(
                    "INSERT IGNORE INTO store_settings (setting_key, setting_value) VALUES ('mobile_reservation_enabled', '1')"
                )
                cur.execute("SHOW COLUMNS FROM waitings LIKE 'payment_status'")
                col = cur.fetchone()
                if col and "PAID_MOBILE" not in col.get("Type", ""):
                    cur.execute(
                        """ALTER TABLE waitings
                           MODIFY COLUMN payment_status
                           ENUM('UNPAID_RESERVED', 'PAID_MOBILE', 'PAID_ONSITE', 'REFUNDED')
                           NOT NULL DEFAULT 'UNPAID_RESERVED'"""
                    )
                cur.execute("SHOW COLUMNS FROM waitings LIKE 'status'")
                scol = cur.fetchone()
                if scol and "CONFIRMED" not in scol.get("Type", ""):
                    cur.execute(
                        """ALTER TABLE waitings
                           MODIFY COLUMN status
                           ENUM('WAITING', 'CONFIRMED', 'CALLED', 'COMPLETED', 'CANCELLED')
                           NOT NULL DEFAULT 'WAITING'"""
                    )
                cur.execute("SHOW COLUMNS FROM waitings LIKE 'cancel_reason'")
                if not cur.fetchone():
                    cur.execute(
                        "ALTER TABLE waitings ADD COLUMN cancel_reason VARCHAR(50) NULL DEFAULT NULL"
                    )
                cur.execute("SHOW INDEX FROM waitings")
                existing = {row["Key_name"] for row in cur.fetchall()}
                if "idx_waitings_active_lookup" not in existing:
                    cur.execute(
                        "CREATE INDEX idx_waitings_active_lookup ON waitings (service_date, customer_name, phone_last4, status)"
                    )
                if "idx_waitings_date_status" not in existing:
                    cur.execute(
                        "CREATE INDEX idx_waitings_date_status ON waitings (service_date, status, id)"
                    )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        app.logger.warning("Schema check skipped: %s", e)

def is_mobile_enabled(cur):
    cur.execute(
        "SELECT setting_value FROM store_settings WHERE setting_key = 'mobile_reservation_enabled'"
    )
    row = cur.fetchone()
    return (row["setting_value"] != "0") if row else True

def check_pin():
    return request.headers.get("X-Admin-Pin") == ADMIN_PIN

@app.route("/api/health")
def health():
    return jsonify({"status": "ok"})

# 0. 매장 운영 상태 조회 (모바일 예약 접수 가능 여부)
@app.route("/api/store/status", methods=["GET"])
def get_store_status():
    conn = get_db()
    try:
        with conn.cursor() as cur:
            enabled = is_mobile_enabled(cur)
        return jsonify({"mobile_reservation_enabled": enabled})
    finally:
        conn.close()

# 0-2. 운영자: 모바일 예약 일시정지 / 재개 (현장 혼잡 모드)
@app.route("/api/admin/store/mobile-status", methods=["POST"])
def set_mobile_status():
    if not check_pin():
        return jsonify({"error": "인증 실패"}), 401
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled", True))
    val = "1" if enabled else "0"

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO store_settings (setting_key, setting_value)
                   VALUES ('mobile_reservation_enabled', %s)
                   ON DUPLICATE KEY UPDATE setting_value = VALUES(setting_value)""",
                (val,)
            )
        conn.commit()
        return jsonify({
            "mobile_reservation_enabled": enabled,
            "message": "모바일 신규 예약이 재개되었습니다." if enabled else "모바일 신규 예약이 일시 중단되었습니다. (현장 전용 모드)"
        })
    finally:
        conn.close()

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

    # 폭주 시 DB 커넥션 고갈·서버 다운 방지 (워커당 최대 10개 동시 예약 트랜잭션 허용, 3초 대기)
    if not RESERVE_SEMAPHORE.acquire(timeout=3.0):
        return jsonify({"error": "현재 예약 요청이 매우 많습니다. 2~3초 후 다시 시도해 주세요."}), 503

    try:
        for attempt in range(3):
            conn = get_db()
            try:
                with conn.cursor() as cur:
                    # 락 대기 타임아웃을 5초로 제한해 무한 대기 방지
                    cur.execute("SET SESSION innodb_lock_wait_timeout = 5")

                    # -1) 현장 혼잡 모드(모바일 예약 일시정지) 확인 (현장 접수 ONSITE는 항상 허용)
                    if channel == "MOBILE" and not is_mobile_enabled(cur):
                        conn.rollback()
                        return jsonify({
                            "error": "현재 현장 혼잡으로 모바일 신규 예약이 일시 중단되었습니다. 매장 현장에서 접수해 주세요."
                        }), 503

                    # 0) 진행 중(접수대기/확보확정/호출) 중복 예약 차단 (같은 이름 + 전화번호 뒷 4자리)
                    cur.execute(
                        """SELECT waiting_number, status FROM waitings
                           WHERE service_date = CURDATE()
                             AND customer_name = %s
                             AND phone_last4 = %s
                             AND status IN ('WAITING', 'CONFIRMED', 'CALLED')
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

                    # 2) 조건부 재고 차감 (음수 재고 이중 차단)
                    for bid, qty in sorted_items:
                        cur.execute(
                            "UPDATE breads SET remaining_qty = remaining_qty - %s WHERE id = %s AND remaining_qty >= %s",
                            (qty, bid, qty)
                        )
                        if cur.rowcount != 1:
                            conn.rollback()
                            return jsonify({"error": "동시 예약으로 남은 수량이 변동되었습니다. 수량을 다시 확인해 주세요."}), 409

                    # 3) 당일 대기번호 원자적 발급 (중복 발급 원천 차단)
                    cur.execute(
                        "INSERT INTO daily_counters (service_date, last_number) VALUES (CURDATE(), 0) "
                        "ON DUPLICATE KEY UPDATE last_number = last_number"
                    )
                    cur.execute("SELECT last_number FROM daily_counters WHERE service_date = CURDATE() FOR UPDATE")
                    next_num = cur.fetchone()["last_number"] + 1
                    cur.execute("UPDATE daily_counters SET last_number = %s WHERE service_date = CURDATE()", (next_num,))

                    # 4) 대기열 및 예약 상세 저장 (모바일은 모의 선결제 완료, 현장은 수령 시 현장결제 예정)
                    initial_payment_status = "PAID_MOBILE" if channel == "MOBILE" else "UNPAID_RESERVED"
                    cur.execute(
                        """INSERT INTO waitings (service_date, waiting_number, channel, customer_name, phone_last4, total_price, payment_status, status)
                           VALUES (CURDATE(), %s, %s, %s, %s, %s, %s, 'WAITING')""",
                        (next_num, channel, customer_name, phone_last4, total_price, initial_payment_status)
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
                    "payment_status": initial_payment_status,
                    "message": "모바일 결제 및 대기 예약이 완료되었습니다." if channel == "MOBILE" else "현장 대기 등록 및 빵 예약이 완료되었습니다."
                }), 201
            except pymysql.err.OperationalError as e:
                conn.rollback()
                # 데드락(1213) 또는 락 대기 초과(1205) 발생 시 짧은 지터 후 자동 재시도
                if e.args and e.args[0] in (1213, 1205):
                    if attempt < 2:
                        time.sleep(random.uniform(0.05, 0.15))
                        continue
                    return jsonify({"error": "동시 예약 요청이 몰려 처리가 지연되고 있습니다. 잠시 후 다시 시도해 주세요."}), 503
                return jsonify({"error": "일시적인 서버 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."}), 500
            except pymysql.err.IntegrityError:
                conn.rollback()
                if attempt < 2:
                    time.sleep(random.uniform(0.05, 0.15))
                    continue
                return jsonify({"error": "동시 요청이 충돌했습니다. 다시 시도해 주세요."}), 409
            except Exception as e:
                conn.rollback()
                return jsonify({"error": str(e)}), 500
            finally:
                conn.close()
    finally:
        RESERVE_SEMAPHORE.release()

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
            if w["status"] in ("WAITING", "CONFIRMED"):
                cur.execute(
                    """SELECT COUNT(*) AS cnt FROM waitings
                       WHERE service_date = CURDATE()
                         AND status IN ('WAITING', 'CONFIRMED')
                         AND id < %s""",
                    (w["id"],)
                )
                ahead_count = cur.fetchone()["cnt"]

            is_verified = bool(input_phone and input_phone == w["phone_last4"])
            phone_mismatch = bool(input_phone and input_phone != w["phone_last4"])

            result = {
                "waiting_number": w["waiting_number"],
                "status": w["status"],
                "cancel_reason": w.get("cancel_reason"),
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

# 6. 운영자: 대기 상태 변경 (노쇼/취소 시 재고 복구 + 호출 정원 내 다음 1명 자동 보충)
@app.route("/api/admin/waitings/<int:waiting_id>/status", methods=["PATCH"])
def update_waiting_status(waiting_id):
    if not check_pin():
        return jsonify({"error": "인증 실패"}), 401
    payload = request.get_json(silent=True) or {}
    new_status = payload.get("status")
    auto_call_next = bool(payload.get("auto_call_next", False))
    restore_stock = bool(payload.get("restore_stock", True))
    cancel_reason = (payload.get("cancel_reason") or ("OUT_OF_STOCK" if not restore_stock else "CUSTOMER_NOSHOW")).strip()[:50]
    if new_status not in ("WAITING", "CONFIRMED", "CALLED", "COMPLETED", "CANCELLED"):
        return jsonify({"error": "잘못된 상태값입니다."}), 400

    conn = get_db()
    try:
        auto_called_number = None
        with conn.cursor() as cur:
            cur.execute("SELECT status, payment_status FROM waitings WHERE id = %s FOR UPDATE", (waiting_id,))
            w = cur.fetchone()
            if not w:
                conn.rollback()
                return jsonify({"error": "존재하지 않는 대기 내역입니다."}), 404

            # 이미 완료되거나 취소된 건은 중복 처리 방지
            if w["status"] in ("COMPLETED", "CANCELLED"):
                conn.rollback()
                return jsonify({"error": "이미 수령 완료 또는 취소 처리된 내역입니다."}), 409

            prev_status = w["status"]
            prev_payment = w["payment_status"]

            # 1) 상태 업데이트 (데드락 방지를 위해 waitings 잠금·갱신을 breads보다 먼저 처리)
            if new_status == "COMPLETED":
                # 모바일 선결제 완료 건은 PAID_MOBILE 유지, 현장 미결제 건만 PAID_ONSITE 전환
                next_payment = prev_payment if prev_payment == "PAID_MOBILE" else "PAID_ONSITE"
                cur.execute(
                    "UPDATE waitings SET status = 'COMPLETED', payment_status = %s WHERE id = %s",
                    (next_payment, waiting_id)
                )
            elif new_status == "CANCELLED":
                # 모바일 선결제 완료 건 취소 시 환불 상태(REFUNDED)로 전환 + 취소 사유 기록
                next_payment = "REFUNDED" if prev_payment == "PAID_MOBILE" else prev_payment
                cur.execute(
                    "UPDATE waitings SET status = 'CANCELLED', payment_status = %s, cancel_reason = %s WHERE id = %s",
                    (next_payment, cancel_reason, waiting_id)
                )
            else:
                cur.execute("UPDATE waitings SET status = %s WHERE id = %s", (new_status, waiting_id))

            # 2) 호출 중이던 손님이 퇴장(완료/취소)하면, 정원 미만일 때 실물 확보·확정(CONFIRMED)된 다음 1명만 자동 보충
            if auto_call_next and prev_status == "CALLED" and new_status in ("COMPLETED", "CANCELLED"):
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM waitings WHERE service_date = CURDATE() AND status = 'CALLED'"
                )
                remaining_called = cur.fetchone()["cnt"]
                if remaining_called < MAX_CALLED_CAPACITY:
                    cur.execute(
                        """SELECT id, waiting_number FROM waitings
                           WHERE service_date = CURDATE() AND status = 'CONFIRMED'
                           ORDER BY id ASC
                           LIMIT 1 FOR UPDATE"""
                    )
                    nxt = cur.fetchone()
                    if nxt:
                        cur.execute("UPDATE waitings SET status = 'CALLED' WHERE id = %s", (nxt["id"],))
                        auto_called_number = nxt["waiting_number"]

            # 3) 노쇼/단순 취소(restore_stock=True) 시에만 재고 복구 / 실물 부족 취소(False)는 유령 재고 방지를 위해 복구 안 함
            if new_status == "CANCELLED" and restore_stock:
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

        conn.commit()
        return jsonify({
            "message": "상태가 변경되었습니다.",
            "auto_called_number": auto_called_number,
            "stock_restored": (new_status == "CANCELLED" and restore_stock)
        })
    except Exception as e:
        conn.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

# 6-2. 운영자: 매장 앞 호출 정원(최대 5명) 내 빈자리만큼 일괄 호출
@app.route("/api/admin/waitings/call-next", methods=["POST"])
def call_next_waitings():
    if not check_pin():
        return jsonify({"error": "인증 실패"}), 401
    data = request.get_json(silent=True) or {}
    try:
        count = int(data.get("count", MAX_CALLED_CAPACITY))
    except (TypeError, ValueError):
        count = MAX_CALLED_CAPACITY
    count = max(1, min(count, MAX_CALLED_CAPACITY))

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT COUNT(*) AS cnt FROM waitings
                   WHERE service_date = CURDATE() AND status = 'CALLED'
                   FOR UPDATE"""
            )
            current_called = cur.fetchone()["cnt"]
            available_slots = MAX_CALLED_CAPACITY - current_called
            if available_slots <= 0:
                conn.rollback()
                return jsonify({
                    "called_count": 0,
                    "called_numbers": [],
                    "current_called": current_called,
                    "max_called": MAX_CALLED_CAPACITY,
                    "error": f"매장 앞 호출 정원({MAX_CALLED_CAPACITY}명)이 가득 찼습니다. 수령 완료 후 다시 호출해 주세요."
                }), 409

            to_call = min(count, available_slots)
            cur.execute(
                """SELECT id, waiting_number FROM waitings
                   WHERE service_date = CURDATE() AND status = 'CONFIRMED'
                   ORDER BY id ASC
                   LIMIT %s FOR UPDATE""",
                (to_call,)
            )
            targets = cur.fetchall()
            if not targets:
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM waitings WHERE service_date = CURDATE() AND status = 'WAITING'"
                )
                waiting_only = cur.fetchone()["cnt"]
                conn.rollback()
                msg = (
                    f"확보·확정된 손님이 없습니다. 접수 대기 {waiting_only}명을 먼저 '확보·확정' 처리해 주세요."
                    if waiting_only > 0
                    else "호출할 대기 손님이 없습니다."
                )
                return jsonify({
                    "called_count": 0,
                    "called_numbers": [],
                    "current_called": current_called,
                    "max_called": MAX_CALLED_CAPACITY,
                    "message": msg
                })

            target_ids = [t["id"] for t in targets]
            called_numbers = [t["waiting_number"] for t in targets]
            placeholders = ",".join(["%s"] * len(target_ids))
            cur.execute(
                f"UPDATE waitings SET status = 'CALLED' WHERE id IN ({placeholders})",
                tuple(target_ids)
            )

        conn.commit()
        new_called = current_called + len(called_numbers)
        nums_str = ", ".join(f"{n}번" for n in called_numbers)
        return jsonify({
            "called_count": len(called_numbers),
            "called_numbers": called_numbers,
            "current_called": new_called,
            "max_called": MAX_CALLED_CAPACITY,
            "message": f"빈자리 {len(called_numbers)}명 호출 완료: {nums_str} (매장 앞 {new_called}/{MAX_CALLED_CAPACITY}명)"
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
                """SELECT waiting_number, channel, customer_name, phone_last4, total_price, payment_status, status, cancel_reason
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

# Gunicorn(--preload) 및 직접 실행 모두에서 시작 시 스키마·복합 인덱스를 1회 안전하게 점검
ensure_schema()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, threaded=True)