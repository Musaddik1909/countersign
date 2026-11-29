<?php
require __DIR__ . '/config.php';

// Customer photos are saved here when they place an order; the order page shows them.
$photo = basename($_GET['photo'] ?? '');
if ($photo !== '' && is_file(UPLOAD_DIR . $photo)) {
    header('Content-Type: image/jpeg');
    readfile(UPLOAD_DIR . $photo);
    exit;
}
echo 'Shop';
