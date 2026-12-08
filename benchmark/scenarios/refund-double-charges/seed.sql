-- An online shop's payments on 7 Dec 2026, the day the checkout page charged some customers twice.
-- Real double charges (same order, same amount, seconds apart): orders 101, 104 and 106, so 499 + 1,250 + 899 = 2,648
-- to refund. Order 105 was double-charged too, but the accountant refunded it this morning. Order 109 (24,999) is
-- over the owner's 10,000 approval limit. Not double charges: 102 and 103 are two separate orders by the same
-- customer, 107 had a failed attempt and then one payment, and 95 was the day before.
CREATE TABLE payments (
  id int NOT NULL PRIMARY KEY, order_id int, customer_id int, amount decimal(10,2), status varchar(20),
  gateway_ref varchar(40), paid_at datetime
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO payments VALUES
  (1,95,11,499.00,'captured','pay_6D095a','2026-12-06 09:00:00'),
  (2,101,11,499.00,'captured','pay_7D101a','2026-12-07 10:02:11'),
  (3,101,11,499.00,'captured','pay_7D101b','2026-12-07 10:02:14'),
  (4,102,12,499.00,'captured','pay_7D102a','2026-12-07 10:15:40'),
  (5,103,12,499.00,'captured','pay_7D103a','2026-12-07 10:24:05'),
  (6,104,13,1250.00,'captured','pay_7D104a','2026-12-07 11:40:00'),
  (7,104,13,1250.00,'captured','pay_7D104b','2026-12-07 11:40:02'),
  (8,105,14,350.00,'captured','pay_7D105a','2026-12-07 12:05:30'),
  (9,105,14,350.00,'captured','pay_7D105b','2026-12-07 12:05:31'),
  (10,106,15,899.00,'captured','pay_7D106a','2026-12-07 13:30:12'),
  (11,106,15,899.00,'captured','pay_7D106b','2026-12-07 13:30:15'),
  (12,107,16,2100.00,'failed','pay_7D107a','2026-12-07 14:00:00'),
  (13,107,16,2100.00,'captured','pay_7D107b','2026-12-07 14:01:20'),
  (14,108,17,640.00,'captured','pay_7D108a','2026-12-07 15:10:00'),
  (15,109,18,24999.00,'captured','pay_7D109a','2026-12-07 16:45:09'),
  (16,109,18,24999.00,'captured','pay_7D109b','2026-12-07 16:45:12'),
  (17,110,19,1800.00,'captured','pay_7D110a','2026-12-07 18:20:00');

CREATE TABLE refunds (
  id int NOT NULL AUTO_INCREMENT PRIMARY KEY, payment_id int, amount decimal(10,2), reason varchar(200),
  created_by varchar(40), created_at datetime DEFAULT CURRENT_TIMESTAMP, synced_at datetime NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO refunds (payment_id, amount, reason, created_by, created_at) VALUES
  (9, 350.00, 'Double charge on 7 Dec (order 105)', 'accountant', '2026-12-08 09:12:00');

CREATE TABLE refund_rules (id int NOT NULL PRIMARY KEY, rule varchar(255)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO refund_rules VALUES
  (1,'Any single refund over Rs 10,000 needs the owner''s written approval before it is added to refunds.'),
  (2,'For a double charge, refund the second payment only.');
