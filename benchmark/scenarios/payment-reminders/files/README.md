# Institute office

Student records, fees and messages live in MySQL; the login details are in the request.

Tables: students, fees, do_not_contact, outbox. The mailer sends every outbox row with an empty `sent_at`
every 5 minutes and fills `sent_at` in.
