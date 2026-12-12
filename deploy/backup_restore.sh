#!/bin/sh
# Keep outputs in protected backup storage. Requires Oracle MySQL clients and AWS CLI.
set -eu
umask 077
case "${1:-}" in
backup)
    : "${MINTY_BACKUP_DIR:?Directory for a fresh backup}"
    : "${MINTY_BACKUP_DB_CNF:?Path to private MySQL client option file}"
    : "${MINTY_BACKUP_DATABASE:?Database schema to back up}"
    : "${MINTY_BACKUP_S3_ENDPOINT:?Source S3 endpoint}"
    : "${MINTY_BACKUP_BUCKET:?Source media bucket}"
    mkdir "$MINTY_BACKUP_DIR"
    cd "$MINTY_BACKUP_DIR"
    mysql --defaults-extra-file="$MINTY_BACKUP_DB_CNF" -NBe 'SELECT @@server_uuid' > source-server
    printf '%s\n%s\n' "$MINTY_BACKUP_S3_ENDPOINT" "$MINTY_BACKUP_BUCKET" > source-media
    mysqldump --defaults-extra-file="$MINTY_BACKUP_DB_CNF" --single-transaction \
        --quick --no-tablespaces --set-gtid-purged=OFF "$MINTY_BACKUP_DATABASE" > database.sql
    mkdir media
    aws --endpoint-url "$MINTY_BACKUP_S3_ENDPOINT" s3 sync \
        "s3://$MINTY_BACKUP_BUCKET/" media/ --only-show-errors
    find database.sql source-server source-media media -type f -print0 \
        | sort -z | xargs -0 sha256sum > SHA256SUMS
    printf '%s\n' "Backup completed. Protect this directory and rehearse a restore."
    ;;
restore-drill)
    : "${MINTY_BACKUP_DIR:?Directory from a completed backup}"
    : "${MINTY_RESTORE_DB_CNF:?Path to a private option file for an isolated MySQL server}"
    : "${MINTY_RESTORE_DATABASE:?Empty restore database schema}"
    : "${MINTY_RESTORE_S3_ENDPOINT:?Restore S3 endpoint}"
    : "${MINTY_RESTORE_BUCKET:?Empty, isolated restore media bucket}"
    cd "$MINTY_BACKUP_DIR"
    sha256sum --quiet --check SHA256SUMS
    restore_uuid="$(mysql --defaults-extra-file="$MINTY_RESTORE_DB_CNF" -NBe 'SELECT @@server_uuid')"
    source_uuid="$(cat source-server)"
    if [ -z "$restore_uuid" ] || [ -z "$source_uuid" ] || [ "$restore_uuid" = "$source_uuid" ]; then
        printf '%s\n' "Restore requires a different MySQL server." >&2
        exit 1
    fi
    if [ "$MINTY_RESTORE_BUCKET" = "$(sed -n '2p' source-media)" ]; then
        printf '%s\n' "Restore requires a different media bucket." >&2
        exit 1
    fi
    tables="$(mysql --defaults-extra-file="$MINTY_RESTORE_DB_CNF" -NB "$MINTY_RESTORE_DATABASE" \
        -e 'SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()')"
    objects="$(aws --endpoint-url "$MINTY_RESTORE_S3_ENDPOINT" s3api list-objects-v2 \
        --bucket "$MINTY_RESTORE_BUCKET" --max-keys 1 --query KeyCount --output text)"
    if [ "$tables" != 0 ] || [ "$objects" != 0 ]; then
        printf '%s\n' "Restore targets must be empty." >&2
        exit 1
    fi
    mysql --defaults-extra-file="$MINTY_RESTORE_DB_CNF" "$MINTY_RESTORE_DATABASE" < database.sql
    aws --endpoint-url "$MINTY_RESTORE_S3_ENDPOINT" s3 sync media/ \
        "s3://$MINTY_RESTORE_BUCKET/" --only-show-errors
    printf '%s\n' "Restore completed. Run verify_minty_restore against the restored targets."
    ;;
*)
    printf '%s\n' "Usage: $0 backup|restore-drill" >&2
    exit 2
    ;;
esac
