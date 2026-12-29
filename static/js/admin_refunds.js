(() => {
    const completedUrl = new URL(window.location.href);
    completedUrl.search = "?tab=completed";

    async function decide(form, status) {
        let response;
        try {
            response = await fetch(form.action, {method: "POST", body: new FormData(form), credentials: "same-origin"});
        } catch {
            throw new Error("처리 결과를 확인하지 못했습니다. 목록을 새로고침해 주세요.");
        }
        if (response.redirected) {
            window.location.assign(response.url);
            return false;
        }
        let data;
        try {
            data = await response.json();
        } catch {
            throw new Error("처리 결과를 확인하지 못했습니다. 목록을 새로고침해 주세요.");
        }
        if (!response.ok) throw new Error(data.error || "처리하지 못했습니다. 목록을 새로고침해 주세요.");
        if (data.refund_id !== form.dataset.id || data.status !== status) {
            throw new Error("처리 결과를 확인하지 못했습니다. 목록을 새로고침해 주세요.");
        }
        window.location.assign(completedUrl.href);
        return true;
    }

    document.querySelectorAll("[data-approve-form]").forEach((form) => {
        const button = form.querySelector('button[type="submit"]');
        const error = form.parentElement.querySelector("[data-approve-error]");
        form.addEventListener("submit", async (event) => {
            event.preventDefault();
            if (button.disabled || !window.confirm("환불 신청을 승인하시겠습니까? 실제 환불은 이루어지지 않습니다.")) return;
            button.disabled = true;
            error.textContent = "";
            try {
                await decide(form, "approved");
            } catch (failure) {
                error.textContent = failure.message || "처리 결과를 확인하지 못했습니다. 목록을 새로고침해 주세요.";
            } finally {
                button.disabled = false;
            }
        });
    });

    const modal = document.getElementById("reject-modal");
    const form = document.getElementById("reject-form");
    const button = form.querySelector('button[type="submit"]');
    const error = form.querySelector("[data-reject-error]");
    modal.addEventListener("show.bs.modal", (event) => {
        if (button.disabled) {
            event.preventDefault();
            return;
        }
        form.reset();
        error.textContent = "";
        form.action = event.relatedTarget.dataset.url;
        form.dataset.id = event.relatedTarget.dataset.id;
    });
    modal.addEventListener("hide.bs.modal", (event) => {
        if (button.disabled) event.preventDefault();
    });
    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (button.disabled) return;
        const memo = form.elements.admin_memo.value.trim();
        if (!memo || [...memo].length > 500) {
            error.textContent = "반려 사유를 1~500자로 입력해 주세요.";
            return;
        }
        form.elements.admin_memo.value = memo;
        button.disabled = true;
        error.textContent = "";
        try {
            await decide(form, "rejected");
        } catch (failure) {
            error.textContent = failure.message || "처리 결과를 확인하지 못했습니다. 목록을 새로고침해 주세요.";
        } finally {
            button.disabled = false;
        }
    });
})();
