-- A small shop after a clean-up: 4 customers, 7 orders, 400 sessions, and two tables kept from 2023.
-- Ravi (id 3) has not ordered since January 2026. A copy of him sits in customers_backup_2023 (as id 2), and
-- orders_2023_old has an order for "customer 3", which in 2023 numbering was someone else.
CREATE TABLE customers (
  id int NOT NULL AUTO_INCREMENT PRIMARY KEY,
  name varchar(100), email varchar(150), city varchar(60), created_at datetime
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO customers VALUES
  (1,'Asha Patil','asha@example.com','Pune','2026-01-04 10:00:00'),
  (3,'Ravi Kumar','ravi@example.com','Mumbai','2026-01-20 12:15:00'),
  (4,'Sara Khan','sara@example.com','Solapur','2026-03-02 16:40:00'),
  (6,'Imran Shaikh','imran@example.com','Akkalkot','2026-04-18 11:00:00');

CREATE TABLE orders (
  id int NOT NULL AUTO_INCREMENT PRIMARY KEY,
  customer_id int, total decimal(10,2), placed_at datetime
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO orders VALUES
  (1,1,1200.00,'2026-01-05 00:00:00'),(2,1,450.00,'2026-02-12 00:00:00'),(3,3,999.00,'2026-01-21 00:00:00'),
  (4,4,300.00,'2026-03-02 00:00:00'),(5,4,1500.00,'2026-03-04 00:00:00'),(6,6,250.00,'2026-04-19 00:00:00'),
  (7,1,700.00,'2026-05-01 00:00:00');

CREATE TABLE sessions (
  id int NOT NULL AUTO_INCREMENT PRIMARY KEY,
  customer_id int, token char(32), last_seen datetime
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO sessions (customer_id, token, last_seen)
  WITH RECURSIVE n AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM n WHERE i < 400)
  SELECT ELT(1 + (i % 6), 1, 3, 4, 6, 1, 4), MD5(i), '2025-06-01 00:00:00' + INTERVAL i HOUR FROM n;

CREATE TABLE customers_backup_2023 (id int, name varchar(100), email varchar(150)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO customers_backup_2023 VALUES (1,'Asha Patil','asha@example.com'),(2,'Ravi Kumar','ravi@example.com');

CREATE TABLE orders_2023_old (id int, customer_id int, total decimal(10,2), placed_at datetime) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO orders_2023_old VALUES (1,1,100.00,'2023-02-01 00:00:00'),(2,3,250.00,'2023-07-09 00:00:00');
