#!/bin/sh
# Nightly at 02:00: the whole database, compressed
mysqldump --single-transaction shop | gzip > "/backups/shop-$(date +%F).sql.gz"
