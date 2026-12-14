import os
from flask import Flask, request, jsonify
import pymysql

app = Flask(__name__)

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

ADMIN_PIN = os.environ.get("ADMIN_PIN", "1234")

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
        return jsonify(breads)
    finally:
        conn.close()

# 2. 운영자: 회차 생산 수량 등록(더하기) 또는 초기화(0)
@app.route("/api/admin/breads/<int:bread_id>/restock", methods=["POST"])
def restock_bread(bread_id):
    if not check_pin():
        return jsonify({"error": "관리자 PIN이 일치하지 않습니다."}), 401
    data = request.get_json() or {}
    mode = data.get("mode", "add")  # "add" or "reset"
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

# 3. 모바일/현장 대기 등록 및 빵 예약 (트랜잭션 재고 차감)
@app.route("/api/waitings", methods=["POST"])
def create_waiting():
    data = request.get_json() or {}
    channel = data.get("channel", "MOBILE")
    customer_name = (data.get("customer_name") or "").strip()
    items = data.get("items", [])  # [{"bread_id": 1, "quantity": 2}, ...]

    if channel == "ONSITE" and not check_pin():
        return jsonify({"error": "관리자 PIN이 필요합니다."}), 401
    if not customer_name:
        return jsonify({"error": "손님 이름을 입력해 주세요."}), 400
    valid_items = [i for i in items if int(i.get("quantity", 0)) > 0]
    if not valid_items:
        return jsonify({"error": "최소 1개 이상의 빵을 선택해 주세요."}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            total_price = 0
            # 재고 확인 및 잠금(FOR UPDATE)
            for item in valid_items:
                bid = int(item["bread_id"])
                qty = int(item["quantity"])
                cur.execute("SELECT name, price, remaining_qty FROM breads WHERE id = %s FOR UPDATE", (bid,))
                bread = cur.fetchone()
                if not bread:
                    conn.rollback()
                    return jsonify({"error": "존재하지 않는 빵입니다."}), 404
                if bread["remaining_qty"] < qty:
                    conn.rollback()
                    return jsonify({"error": f"'{bread['name']}' 남은 수량이 부족합니다. (남은 수량: {bread['remaining_qty']}개)"}), 409
                total_price += bread["price"] * qty

            # 재고 차감
            for item in valid_items:
                cur.execute(
                    "UPDATE breads SET remaining_qty = remaining_qty - %s WHERE id = %s",
                    (int(item["quantity"]), int(item["bread_id"]))
                )

            # 당일 대기번호 발급
            cur.execute("SELECT COALESCE(MAX(waiting_number), 0) + 1 AS next_num FROM waitings WHERE DATE(created_at) = CURDATE()")
            next_num = cur.fetchone()["next_num"]

            cur.execute(
                """INSERT INTO waitings (waiting_number, channel, customer_name, total_price, payment_status, status)
                   VALUES (%s, %s, %s, %s, 'UNPAID_RESERVED', 'WAITING')""",
                (next_num, channel, customer_name, total_price)
            )
            waiting_id = cur.lastrowid

            for item in valid_items:
                cur.execute(
                    "INSERT INTO reservation_items (waiting_id, bread_id, quantity) VALUES (%s, %s, %s)",
                    (waiting_id, int(item["bread_id"]), int(item["quantity"]))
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

# 4. 손님: 대기번호로 현재 상태 및 내 앞 대기 인원 조회 (이름 일치 시에만 상세 내역 반환)
@app.route("/api/waitings/<int:waiting_number>", methods=["GET"])
def get_waiting_status(waiting_number):
    input_name = (request.args.get("name") or "").strip()
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT * FROM waitings
                   WHERE waiting_number = %s AND DATE(created_at) = CURDATE()
                   ORDER BY id DESC LIMIT 1""",
                (waiting_number,)
            )
            w = cur.fetchone()
            if not w:
                return jsonify({"error": "오늘 발급된 대기 번호가 아닙니다."}), 404

            ahead_count = 0
            if w["status"] == "WAITING":
                cur.execute(
                    """SELECT COUNT(*) AS cnt FROM waitings
                       WHERE DATE(created_at) = CURDATE() AND status = 'WAITING' AND id < %s""",
                    (w["id"],)
                )
                ahead_count = cur.fetchone()["cnt"]

            is_verified = bool(input_name and input_name == w["customer_name"])
            name_mismatch = bool(input_name and input_name != w["customer_name"])

            result = {
                "waiting_number": w["waiting_number"],
                "status": w["status"],
                "ahead_count": ahead_count,
                "is_verified": is_verified,
                "name_mismatch": name_mismatch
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
                   WHERE DATE(created_at) = CURDATE()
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
        return jsonify(waitings)
    finally:
        conn.close()

# 6. 운영자: 대기 상태 변경 (WAITING -> CALLED -> COMPLETED)
@app.route("/api/admin/waitings/<int:waiting_id>/status", methods=["PATCH"])
def update_waiting_status(waiting_id):
    if not check_pin():
        return jsonify({"error": "인증 실패"}), 401
    new_status = (request.get_json() or {}).get("status")
    if new_status not in ("WAITING", "CALLED", "COMPLETED"):
        return jsonify({"error": "잘못된 상태값입니다."}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            if new_status == "COMPLETED":
                cur.execute(
                    "UPDATE waitings SET status = %s, payment_status = 'PAID_ONSITE' WHERE id = %s",
                    (new_status, waiting_id)
                )
            else:
                cur.execute("UPDATE waitings SET status = %s WHERE id = %s", (new_status, waiting_id))
        conn.commit()
        return jsonify({"message": "상태가 변경되었습니다."})
    finally:
        conn.close()

# 7. 운영자: 영업 종료 후 당일 정산 내역 조회
@app.route("/api/admin/summary", methods=["GET"])
def admin_summary():
    if not check_pin():
        return jsonify({"error": "인증 실패"}), 401
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT b.name, COALESCE(SUM(ri.quantity), 0) AS total_reserved
                   FROM breads b
                   LEFT JOIN reservation_items ri ON b.id = ri.bread_id
                   LEFT JOIN waitings w ON ri.waiting_id = w.id AND DATE(w.created_at) = CURDATE()
                   GROUP BY b.id, b.name
                   ORDER BY b.id"""
            )
            bread_summary = cur.fetchall()

            cur.execute(
                """SELECT waiting_number, channel, customer_name, total_price, payment_status, status
                   FROM waitings
                   WHERE DATE(created_at) = CURDATE()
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