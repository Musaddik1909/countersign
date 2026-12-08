<?php
require __DIR__ . '/lib/db.php';
$st = db()->prepare('SELECT id, name FROM customers WHERE email = ?');
$st->execute([$_POST['email'] ?? '']);
if ($c = $st->fetch()) {
    $token = bin2hex(random_bytes(16));
    db()->prepare('INSERT INTO sessions (customer_id, token, last_seen) VALUES (?, ?, NOW())')->execute([$c['id'], $token]);
    setcookie('shop_session', $token, ['httponly' => true, 'secure' => true, 'samesite' => 'Lax']);
}
