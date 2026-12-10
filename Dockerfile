FROM python:3.12-slim

# ตั้งค่า Timezone ประเทศไทย และไม่สร้างไฟล์ .pyc
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Bangkok

WORKDIR /app

# ติดตั้ง curl (สำหรับ Healthcheck) และ tzdata
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl tzdata \
    && rm -rf /var/lib/apt/lists/*

# ติดตั้ง Python libraries
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# คัดลอกโค้ดแอปพลิเคชัน
COPY app.py Doctor_appointment.py stripe_payment.py./

# เปิดพอร์ต Streamlit
EXPOSE 8501

# ตรวจสอบสถานะการทำงานของแอปอัตโนมัติ
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD curl --fail http://localhost:8501/_stcore/health || exit 1

# คำสั่งรัน Streamlit
CMD ["streamlit", "run", "app.py", "--server.port=8501", "--server.address=0.0.0.0", "--server.headless=true"]
