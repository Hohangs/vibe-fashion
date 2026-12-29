from decimal import Decimal, InvalidOperation, localcontext


def format_cart_won(value):
    amount = format(Decimal(str(value)), ",f")
    return amount.rstrip("0").rstrip(".") + "원" if "." in amount else amount + "원"


def _add_exact(left, right):
    with localcontext() as context:
        context.prec = max(
            context.prec,
            max(left.adjusted(), right.adjusted())
            - min(left.as_tuple().exponent, right.as_tuple().exponent) + 2,
        )
        return left + right


def _multiply_exact(amount, quantity):
    with localcontext() as context:
        context.prec = max(context.prec, len(amount.as_tuple().digits) + len(str(quantity)))
        return amount * quantity


def calculate_cart(rows):
    """상품과 옵션의 현재 가격으로 장바구니 금액과 주문 가능 여부를 계산합니다."""
    items = []
    subtotal = Decimal("0")
    amounts_known = True
    for row in rows:
        product = row.get("product")
        option = row.get("option")
        quantity = row["quantity"]
        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 1:
            raise ValueError("장바구니 수량이 올바르지 않습니다.")
        item = {
            "id": str(row["id"]), "quantity": quantity, "product": product, "option": option,
            "unit_price": None, "subtotal": None, "issue": None, "can_update": False,
        }
        if not product or not option:
            item["issue"] = "판매 중지 또는 조회할 수 없는 상품입니다."
            amounts_known = False
        else:
            if (str(product["id"]) != str(row["product_id"])
                    or str(option["id"]) != str(row["option_id"])
                    or str(option["product_id"]) != str(row["product_id"])):
                raise ValueError("장바구니 옵션이 상품과 일치하지 않습니다.")
            stock = option["stock"]
            if not isinstance(stock, int) or isinstance(stock, bool) or stock < 0:
                raise ValueError("상품 재고가 올바르지 않습니다.")
            price = product["sale_price"] if product["sale_price"] is not None else product["price"]
            try:
                base_price = Decimal(str(price))
                additional_price = Decimal(str(option["additional_price"]))
            except InvalidOperation as exc:
                raise ValueError("상품 가격이 올바르지 않습니다.") from exc
            if (not base_price.is_finite() or base_price < 0
                    or not additional_price.is_finite() or additional_price < 0):
                raise ValueError("상품 가격이 올바르지 않습니다.")
            unit_price = _add_exact(base_price, additional_price)
            item["unit_price"] = unit_price
            item["subtotal"] = _multiply_exact(unit_price, quantity)
            subtotal = _add_exact(subtotal, item["subtotal"])
            if not product["is_active"]:
                item["issue"] = "판매 중지된 상품입니다."
            elif stock == 0:
                item["issue"] = "품절된 상품입니다."
            elif quantity > stock:
                item["issue"] = f"재고가 부족합니다. 최대 {stock}개까지 선택해 주세요."
                item["can_update"] = True
            else:
                item["can_update"] = True
        items.append(item)

    shipping = None if not amounts_known else (Decimal("0") if not items or subtotal >= 50000 else Decimal("3000"))
    return {
        "items": items,
        "subtotal": subtotal if amounts_known else None,
        "shipping_fee": shipping,
        "total": _add_exact(subtotal, shipping) if amounts_known else None,
        "can_checkout": bool(items) and all(not item["issue"] for item in items),
    }
