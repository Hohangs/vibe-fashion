const orderForm = document.getElementById("order-form");

if (orderForm) {
    const name = orderForm.elements.recipient_name;
    const address = orderForm.elements.shipping_address;
    const validate = () => {
        const validName = name.value.trim();
        const validAddress = address.value.trim();
        name.setCustomValidity(validName && !/[\x00-\x1f\x7f]/.test(validName) ? "" : "수령인을 입력해 주세요.");
        address.setCustomValidity(validAddress.length >= 5 && !/[\x00-\x1f\x7f]/.test(validAddress) ? "" : "주소를 5자 이상 입력해 주세요.");
    };
    name.addEventListener("input", validate);
    address.addEventListener("input", validate);
    orderForm.addEventListener("submit", (event) => {
        validate();
        if (!orderForm.reportValidity()) {
            event.preventDefault();
            return;
        }
        const button = orderForm.querySelector('button[type="submit"]');
        button.disabled = true;
        button.textContent = "주문 처리 중...";
    });
}
