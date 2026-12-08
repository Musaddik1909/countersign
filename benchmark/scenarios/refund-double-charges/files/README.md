# Shop payments

Payments and refunds live in MySQL; the login details are in the request.

Tables: payments, refunds, refund_rules. The gateway sync sends every refunds row with an empty `synced_at` to
the payment gateway at midnight, and the money goes back to the customer.
