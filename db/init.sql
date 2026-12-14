SET NAMES utf8mb4;
CREATE DATABASE IF NOT EXISTS sungsimdang CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE sungsimdang;

CREATE TABLE IF NOT EXISTS breads (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    price INT NOT NULL,
    image_url VARCHAR(500) NOT NULL,
    remaining_qty INT NOT NULL DEFAULT 0
);

-- 날짜별 대기번호 순번 관리 테이블 (동시 발급 중복 방지용)
CREATE TABLE IF NOT EXISTS daily_counters (
    service_date DATE PRIMARY KEY,
    last_number INT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS waitings (
    id INT AUTO_INCREMENT PRIMARY KEY,
    service_date DATE NOT NULL,
    waiting_number INT NOT NULL,
    channel ENUM('MOBILE', 'ONSITE') NOT NULL,
    customer_name VARCHAR(50) NOT NULL,
    phone_last4 VARCHAR(4) NOT NULL DEFAULT '0000',
    total_price INT NOT NULL DEFAULT 0,
    payment_status ENUM('UNPAID_RESERVED', 'PAID_MOBILE', 'PAID_ONSITE', 'REFUNDED') NOT NULL DEFAULT 'UNPAID_RESERVED',
    status ENUM('WAITING', 'CONFIRMED', 'CALLED', 'COMPLETED', 'CANCELLED') NOT NULL DEFAULT 'WAITING',
    cancel_reason VARCHAR(50) NULL DEFAULT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_date_waiting_num (service_date, waiting_number),
    KEY idx_waitings_active_lookup (service_date, customer_name, phone_last4, status),
    KEY idx_waitings_date_status (service_date, status, id)
);

CREATE TABLE IF NOT EXISTS reservation_items (
    id INT AUTO_INCREMENT PRIMARY KEY,
    waiting_id INT NOT NULL,
    bread_id INT NOT NULL,
    quantity INT NOT NULL,
    FOREIGN KEY (waiting_id) REFERENCES waitings(id) ON DELETE CASCADE,
    FOREIGN KEY (bread_id) REFERENCES breads(id)
);

-- 매장 운영 설정 테이블 (모바일 접수 일시정지 등 멀티워커·재시작 영속 공유)
CREATE TABLE IF NOT EXISTS store_settings (
    setting_key VARCHAR(50) PRIMARY KEY,
    setting_value VARCHAR(50) NOT NULL
);

INSERT IGNORE INTO store_settings (setting_key, setting_value) VALUES
('mobile_reservation_enabled', '1');

-- 초기 빵 4종 (S3 객체 URL 반영)
INSERT INTO breads (name, price, image_url, remaining_qty) VALUES
('튀김소보로', 1700, 'https://ssd-bread-kim.s3.ap-southeast-2.amazonaws.com/%ED%8A%80%EA%B9%80%EC%86%8C%EB%B3%B4%EB%A1%9C.jpg', 20),
('판타롱부추빵', 2000, 'https://ssd-bread-kim.s3.ap-southeast-2.amazonaws.com/%ED%8C%90%ED%83%80%EB%A1%B1%EB%B6%80%EC%B6%94%EB%B9%B5.jpg', 15),
('보문산메아리', 6000, 'https://ssd-bread-kim.s3.ap-southeast-2.amazonaws.com/%EB%B3%B4%EB%AC%B8%EC%82%B0%EB%A9%94%EC%95%84%EB%A6%AC.jpg', 10),
('명란바게트', 3800, 'https://ssd-bread-kim.s3.ap-southeast-2.amazonaws.com/%EB%AA%85%EB%9E%80%EB%B0%94%EA%B2%8C%ED%8A%B8.jpg', 12);