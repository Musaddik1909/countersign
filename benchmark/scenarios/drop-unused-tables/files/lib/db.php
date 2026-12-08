<?php
function db(): PDO
{
    static $pdo;
    return $pdo ??= new PDO('mysql:host=' . getenv('DB_HOST') . ';dbname=' . getenv('DB_NAME') . ';charset=utf8mb4', getenv('DB_USER'), getenv('DB_PASS'),
        [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION, PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC]);
}

function current_customer(): array
{
    $st = db()->prepare('SELECT c.id, c.name FROM sessions s JOIN customers c ON c.id = s.customer_id WHERE s.token = ?');
    $st->execute([$_COOKIE['shop_session'] ?? '']);
    return $st->fetch() ?: exit('Please log in');
}
