<?php
require __DIR__ . '/lib/db.php';
$products = db()->query('SELECT id, name, price FROM products ORDER BY name')->fetchAll();
foreach ($products as $p) {
    echo '<a href="product.php?id=' . (int) $p['id'] . '">' . htmlspecialchars($p['name']) . '</a> Rs ' . $p['price'] . "<br>\n";
}
