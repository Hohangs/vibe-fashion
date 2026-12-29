document.querySelectorAll("[data-status-form]").forEach((form) => {
    const button = form.querySelector('button[type="submit"]');
    const control = form.closest("[data-order-status]");
    const error = control.querySelector("[data-status-error]");

    button.addEventListener("click", (event) => {
        if (event.detail > 1) event.preventDefault();
    });

    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (button.disabled) return;
        const target = form.elements.next_status.value;
        button.disabled = true;
        error.textContent = "";
        try {
            const response = await fetch(form.action, {method: "POST", body: new FormData(form), credentials: "same-origin"});
            if (response.redirected) {
                window.location.assign(response.url);
                return;
            }
            let data;
            try {
                data = await response.json();
            } catch {
                throw new Error("변경 결과를 확인하지 못했습니다. 새로고침해 주세요.");
            }
            if (!response.ok) throw new Error(data.error || "상태 변경에 실패했습니다. 새로고침해 주세요.");
            if (data.id !== form.dataset.id || data.status !== target || !["primary", "info", "success"].includes(data.color)
                    || typeof data.label !== "string" || (data.next_status && typeof data.next_label !== "string")) {
                throw new Error("변경 결과를 확인하지 못했습니다. 새로고침해 주세요.");
            }
            const badge = control.querySelector("[data-badge] .badge");
            badge.className = `badge text-bg-${data.color}`;
            badge.textContent = data.label;
            if (data.next_status) {
                form.elements.expected_status.value = data.status;
                form.elements.next_status.value = data.next_status;
                form.querySelector("[data-next-label]").textContent = data.next_label;
            } else {
                form.remove();
            }
        } catch (failure) {
            error.textContent = failure instanceof TypeError
                ? "연결 결과를 확인하지 못했습니다. 새로고침해 주세요."
                : failure.message || "변경 결과를 확인하지 못했습니다. 새로고침해 주세요.";
        } finally {
            button.disabled = false;
        }
    });
});
