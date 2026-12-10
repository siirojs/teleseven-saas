#!/bin/bash
set -euo pipefail

# ====== ตั้งค่าส่วนนี้ ======
PROJECT_DIR="/home/ubuntu/teleseven"
S3_BUCKET="s3://teleseven-backups-th"   # เปลี่ยนเป็นชื่อ S3 Bucket ของคุณ (สร้างใน ap-southeast-7)
BACKUP_DIR="/home/ubuntu/backups_tmp"
RETENTION_DAYS=7
# ============================

DATE=$(date +"%Y-%m-%d_%H-%M")
mkdir -p "$BACKUP_DIR"

# โหลดรหัสผ่านจากไฟล์ .env
set -a
source "$PROJECT_DIR/.env"
set +a

echo "[$DATE] เริ่มต้นการสำรองข้อมูล TeleSeven..."

# 1. สำรองฐานข้อมูล OpenMRS (MariaDB)
docker exec openmrs-db mysqldump -u openmrs -p"${OPENMRS_DB_PASSWORD}" --single-transaction --quick openmrs \
  | gzip > "$BACKUP_DIR/openmrs_${DATE}.sql.gz"

# 2. สำรองฐานข้อมูลแอป Streamlit (SQLite) แบบปลอดภัย
if [ -f "$PROJECT_DIR/telemed_single.db" ]; then
  sqlite3 "$PROJECT_DIR/telemed_single.db" ".backup '$BACKUP_DIR/telemed_${DATE}.db'"
  gzip "$BACKUP_DIR/telemed_${DATE}.db"
fi

# 3. อัปโหลดขึ้น AWS S3 พร้อมเข้ารหัส AES-256
aws s3 cp "$BACKUP_DIR/openmrs_${DATE}.sql.gz" "$S3_BUCKET/openmrs/" --sse AES256 --region ap-southeast-7
if [ -f "$BACKUP_DIR/telemed_${DATE}.db.gz" ]; then
  aws s3 cp "$BACKUP_DIR/telemed_${DATE}.db.gz" "$S3_BUCKET/sqlite/" --sse AES256 --region ap-southeast-7
fi

# 4. ลบไฟล์สำรองชั่วคราวในเครื่องที่เก่าเกินกำหนด
find "$BACKUP_DIR" -type f -mtime +${RETENTION_DAYS} -delete

echo "[$DATE] สำรองข้อมูลขึ้น AWS S3 เรียบร้อยแล้ว!"
