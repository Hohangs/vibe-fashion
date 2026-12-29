from decimal import Decimal

from app.cart_pricing import _add_exact


REFUND_CATEGORIES = ("단순변심", "상품불량", "배송오류", "사이즈불일치", "기타")
SHIPPING_REFUND_CATEGORIES = ("상품불량", "배송오류")


def refund_amount(total_amount, shipping_fee, category):
    if category not in REFUND_CATEGORIES:
        raise ValueError("환불 사유가 올바르지 않습니다.")
    total = Decimal(str(total_amount))
    shipping = Decimal(str(shipping_fee))
    if not total.is_finite() or not shipping.is_finite() or total < 0 or shipping < 0 or shipping > total:
        raise ValueError("주문 금액이 올바르지 않습니다.")
    return total if category in SHIPPING_REFUND_CATEGORIES else _add_exact(total, shipping.copy_negate())
