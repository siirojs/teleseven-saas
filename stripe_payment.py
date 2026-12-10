import os
import stripe

APP_BASE_URL = os.getenv("APP_BASE_URL", "https://app.teleseven.org").rstrip("/")


def is_stripe_enabled() -> bool:
    return bool(os.getenv("STRIPE_SECRET_KEY", "").strip())


def create_booking_checkout(
    service_name: str,
    amount_thb: float,
    metadata: dict,
    patient_email: str | None = None,
) -> str:
    """สร้างลิงก์หน้าชำระเงิน Stripe Checkout (PromptPay + บัตรเครดิต/เดบิต)"""
    stripe.api_key = os.getenv("STRIPE_SECRET_KEY", "").strip()
    unit_amount_satang = int(round(float(amount_thb) * 100))

    # Stripe metadata จำกัดความยาวค่าละไม่เกิน 500 ตัวอักษร
    safe_meta = {k: str(v or "")[:480] for k, v in metadata.items()}

    params = {
        "mode": "payment",
        "payment_method_types": ["promptpay", "card"],
        "line_items": [
            {
                "price_data": {
                    "currency": "thb",
                    "product_data": {"name": service_name[:120]},
                    "unit_amount": unit_amount_satang,
                },
                "quantity": 1,
            }
        ],
        "metadata": safe_meta,
        "success_url": f"{APP_BASE_URL}/appointments?payment=success&session_id={{CHECKOUT_SESSION_ID}}",
        "cancel_url": f"{APP_BASE_URL}/appointments?payment=cancel",
    }

    if patient_email:
        params["customer_email"] = patient_email

    session = stripe.checkout.Session.create(**params)
    return session.url


def verify_checkout_session(session_id: str) -> dict:
    """ตรวจสอบสถานะการชำระเงินจริงกับเซิร์ฟเวอร์ Stripe"""
    stripe.api_key = os.getenv("STRIPE_SECRET_KEY", "").strip()
    session = stripe.checkout.Session.retrieve(session_id)
    return {
        "paid": session.payment_status == "paid",
        "amount_thb": (session.amount_total or 0) / 100,
        "metadata": dict(session.metadata or {}),
        "session_id": session.id,
    }
