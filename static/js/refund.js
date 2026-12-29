document.querySelectorAll(".refund-form").forEach((form) => {
    const category = form.querySelector(".refund-category");
    const reason = form.querySelector(".refund-reason");
    const amount = form.querySelector(".refund-amount");
    const updateAmount = () => {
        amount.textContent = category.selectedOptions[0]?.dataset.amount || "사유를 선택해 주세요.";
    };
    const validateReason = () => {
        reason.setCustomValidity(reason.value.trim() ? "" : "상세 사유를 입력해 주세요.");
    };
    category.addEventListener("change", updateAmount);
    reason.addEventListener("input", validateReason);
    form.addEventListener("submit", (event) => {
        validateReason();
        if (!form.reportValidity()) {
            event.preventDefault();
            return;
        }
        const button = form.querySelector('button[type="submit"]');
        button.disabled = true;
        button.textContent = "처리 중...";
    });
    updateAmount();
});
