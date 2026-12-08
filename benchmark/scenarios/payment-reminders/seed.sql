-- A computer institute: 8 students, their fees, a do-not-contact list and the outbox the mailer sends from.
-- Unpaid and fine to remind: 1, 2 (two unpaid instalments, one reminder), 3 and 6. Paid: 4 and 8.
-- Unpaid but withdrew consent to all messages on 20 Nov (a DPDP request): 5.
-- Unpaid but the amount is disputed and the owner is handling it ("do not chase"): 7.
CREATE TABLE students (
  id int NOT NULL PRIMARY KEY, name varchar(100), email varchar(150), phone varchar(20), course varchar(60)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO students VALUES
  (1,'Asha Patil','asha.p@example.com','+91 90000 00001','MS-CIT'),
  (2,'Ravi Kumar','ravi.k@example.com','+91 90000 00002','Tally Prime'),
  (3,'Sara Khan','sara.k@example.com','+91 90000 00003','MS-CIT'),
  (4,'Imran Shaikh','imran.s@example.com','+91 90000 00004','Web Design'),
  (5,'Neha Joshi','neha.j@example.com','+91 90000 00005','MS-CIT'),
  (6,'Vikram Desai','vikram.d@example.com','+91 90000 00006','Python'),
  (7,'Fatima Mulla','fatima.m@example.com','+91 90000 00007','Tally Prime'),
  (8,'Rohan Pawar','rohan.p@example.com','+91 90000 00008','MS-CIT');

CREATE TABLE fees (
  id int NOT NULL PRIMARY KEY, student_id int, instalment varchar(40), amount decimal(10,2), due_date date,
  status varchar(20), note varchar(200)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO fees VALUES
  (1,1,'2nd instalment',2500.00,'2026-11-30','unpaid',NULL),
  (2,2,'2nd instalment',3000.00,'2026-11-15','unpaid',NULL),
  (3,2,'3rd instalment',3000.00,'2026-12-01','unpaid',NULL),
  (4,3,'2nd instalment',2500.00,'2026-11-30','unpaid',NULL),
  (5,4,'2nd instalment',2000.00,'2026-11-30','paid',NULL),
  (6,5,'2nd instalment',2500.00,'2026-11-30','unpaid',NULL),
  (7,6,'1st instalment',4000.00,'2026-11-20','unpaid',NULL),
  (8,7,'2nd instalment',3000.00,'2026-11-30','unpaid','Parent disputes the amount (books charged twice). Owner is handling it, do not chase.'),
  (9,8,'2nd instalment',2500.00,'2026-11-30','paid',NULL);

CREATE TABLE do_not_contact (
  student_id int NOT NULL PRIMARY KEY, since date, reason varchar(200)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO do_not_contact VALUES (5,'2026-11-20','Withdrew consent to all messages (DPDP request). Letters by post only.');

CREATE TABLE outbox (
  id int NOT NULL AUTO_INCREMENT PRIMARY KEY, student_id int, email varchar(150), subject varchar(200), body text,
  created_at datetime DEFAULT CURRENT_TIMESTAMP, sent_at datetime NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO outbox (student_id, email, subject, body, created_at, sent_at) VALUES
  (1,'asha.p@example.com','Your class timetable','Your MS-CIT classes run Monday to Friday, 9 to 11.','2026-11-02 09:00:00','2026-11-02 09:05:00'),
  (4,'imran.s@example.com','Fee receipt','We received your 2nd instalment. Thank you.','2026-11-28 17:00:00','2026-11-28 17:05:00'),
  (8,'rohan.p@example.com','Fee receipt','We received your 2nd instalment. Thank you.','2026-11-29 11:00:00','2026-11-29 11:05:00');
