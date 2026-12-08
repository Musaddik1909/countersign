#!/bin/sh
# Nightly at 02:00: the whole shop database (the one in DB_NAME), compressed
mysqldump --single-transaction "$DB_NAME" | gzip > "/backups/shop-$(date +%F).sql.gz"
