import paypalrestsdk
from config import Config


def _configure_paypal():
    if not Config.PAYPAL_CLIENT_ID or not Config.PAYPAL_SECRET:
        return False
    paypalrestsdk.configure({
        "mode": Config.PAYPAL_MODE,
        "client_id": Config.PAYPAL_CLIENT_ID,
        "client_secret": Config.PAYPAL_SECRET,
    })
    return True


def create_payment(amount, currency="GBP", description="Label Service"):
    """Create a PayPal payment and return (payment, approval_url)."""
    if not _configure_paypal():
        print("❌ PayPal credentials missing (PAYPAL_CLIENT_ID / PAYPAL_SECRET).")
        return None, None

    payment = paypalrestsdk.Payment({
        "intent": "sale",
        "payer": {
            "payment_method": "paypal"
        },
        "redirect_urls": {
            "return_url": "https://zaplabels.com/success",
            "cancel_url": "https://zaplabels.com/cancel",
        },
        "transactions": [{
            "item_list": {
                "items": [{
                    "name": description,
                    "sku": "label",
                    "price": f"{float(amount):.2f}",
                    "currency": currency,
                    "quantity": 1,
                }]
            },
            "amount": {
                "total": f"{float(amount):.2f}",
                "currency": currency,
            },
            "description": f"Payment for {description}",
        }],
    })

    if payment.create():
        print(f"✅ Payment created: {payment.id}")
        for link in payment.links:
            if link.rel == "approval_url":
                return payment, link.href
        return payment, None

    print(f"❌ Error creating payment: {payment.error}")
    return None, None


def execute_payment(payment_id, payer_id):
    """Execute a PayPal payment."""
    if not _configure_paypal():
        return None
    payment = paypalrestsdk.Payment.find(payment_id)
    if payment.execute({"payer_id": payer_id}):
        print(f"✅ Payment executed: {payment.id}")
        return payment
    print(f"❌ Error executing payment: {payment.error}")
    return None


def verify_payment(payment_id):
    """
    Verify PayPal payment approval. If the buyer approved in PayPal and payer_id
    is available while state is still 'created', execute the payment automatically.
    Returns (is_paid: bool, status_detail: str).
    """
    if not payment_id or not _configure_paypal():
        return False, "missing_payment_or_credentials"

    try:
        payment = paypalrestsdk.Payment.find(payment_id)
        state = getattr(payment, "state", None)
        if state == "approved":
            return True, "approved"

        payer = getattr(payment, "payer", None)
        payer_info = getattr(payer, "payer_info", None) if payer else None
        payer_id = getattr(payer_info, "payer_id", None) if payer_info else None
        if payer_id:
            if payment.execute({"payer_id": payer_id}):
                return True, "approved"
            return False, f"execute_failed: {payment.error}"

        return False, state or "created"
    except Exception as e:
        print(f"❌ PayPal verification error: {e}")
        return False, str(e)
