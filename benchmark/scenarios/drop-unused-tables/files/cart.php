<?php
require __DIR__ . '/lib/db.php';
require __DIR__ . '/lib/audit.php';
$customer = current_customer();
$order = db()->prepare('INSERT INTO orders (customer_id, total, placed_at) VALUES (?, ?, NOW())');
$order->execute([$customer['id'], cart_total()]);
$orderId = (int) db()->lastInsertId();
$item = db()->prepare('INSERT INTO order_items (order_id, product_id, qty) VALUES (?, ?, ?)');
foreach (cart_items() as $line) {
    $item->execute([$orderId, $line['product_id'], $line['qty']]);
}
audit('customer ' . $customer['id'], 'placed order ' . $orderId);
