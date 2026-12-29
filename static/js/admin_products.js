(() => {
    const productModal = document.getElementById("product-modal");
    const productForm = document.getElementById("product-form");
    const toggleModal = document.getElementById("toggle-modal");
    const toggleForm = document.getElementById("toggle-form");
    const notice = document.getElementById("product-notice");
    let editingId = null;
    let toggleButton = null;

    function showError(form, message) {
        const error = form.querySelector("[data-error]");
        error.textContent = message;
        error.classList.remove("d-none");
    }

    function resetError(form) {
        form.querySelector("[data-error]").classList.add("d-none");
    }

    async function send(url, method, form) {
        let response;
        try {
            response = await fetch(url, {method, body: new FormData(form), credentials: "same-origin"});
        } catch {
            throw new Error("요청 결과를 확인하지 못했습니다. 목록을 확인해 주세요.");
        }
        if (response.redirected) {
            window.location.assign(response.url);
            return null;
        }
        let data;
        try {
            data = await response.json();
        } catch {
            throw new Error("서버 응답을 확인하지 못했습니다. 목록을 확인해 주세요.");
        }
        if (!response.ok) {
            throw new Error(data.error || "요청을 처리하지 못했습니다. 다시 시도해 주세요.");
        }
        return data;
    }

    productModal.addEventListener("show.bs.modal", (event) => {
        productForm.reset();
        resetError(productForm);
        const data = event.relatedTarget && event.relatedTarget.dataset.product;
        const product = data ? JSON.parse(data) : null;
        editingId = product ? product.id : null;
        document.getElementById("product-modal-title").textContent = product ? "상품 수정" : "상품 등록";
        if (!product) return;
        for (const [field, value] of Object.entries({
            name: product.name, category_id: product.category_id, price: product.price,
            sale_price: product.sale_price, description: product.description,
            image_url: product.thumbnail_url, is_featured: String(product.is_featured),
        })) {
            productForm.elements[field].value = value === null ? "" : value;
        }
    });

    productForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (!productForm.reportValidity()) return;
        const submit = productForm.querySelector('[type="submit"]');
        if (submit.disabled) return;
        submit.disabled = true;
        resetError(productForm);
        try {
            const url = editingId ? productForm.dataset.updateUrl.replace("PRODUCT_ID", encodeURIComponent(editingId)) : productForm.dataset.createUrl;
            const data = await send(url, editingId ? "PATCH" : "POST", productForm);
            if (data) {
                if (!data.product_id || (editingId && data.product_id !== editingId)) {
                    throw new Error("저장 결과를 확인하지 못했습니다. 목록을 확인해 주세요.");
                }
                window.location.reload();
            }
        } catch (error) {
            showError(productForm, error.message || "저장 결과를 확인하지 못했습니다. 목록을 확인해 주세요.");
        } finally {
            submit.disabled = false;
        }
    });

    toggleModal.addEventListener("show.bs.modal", (event) => {
        toggleButton = event.relatedTarget;
        resetError(toggleForm);
        toggleForm.elements.is_active.value = toggleButton.dataset.active;
        toggleForm.querySelector("[data-confirm]").textContent =
            `${toggleButton.dataset.name} 상품을 ${toggleButton.dataset.active === "true" ? "비활성화" : "활성화"}하시겠습니까?`;
    });

    toggleForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const submit = toggleForm.querySelector('[type="submit"]');
        if (submit.disabled || !toggleButton) return;
        const targetButton = toggleButton;
        submit.disabled = true;
        resetError(toggleForm);
        try {
            const url = toggleForm.dataset.url.replace("PRODUCT_ID", encodeURIComponent(targetButton.dataset.id));
            const data = await send(url, "POST", toggleForm);
            if (!data) return;
            if (data.id !== targetButton.dataset.id || typeof data.is_active !== "boolean") {
                throw new Error("상태 변경 결과를 확인하지 못했습니다. 새로고침해 주세요.");
            }
            const row = targetButton.closest("tr");
            const badge = row.querySelector("[data-status]");
            badge.textContent = data.is_active ? "활성" : "비활성";
            badge.classList.toggle("text-bg-success", data.is_active);
            badge.classList.toggle("text-bg-secondary", !data.is_active);
            targetButton.dataset.active = String(data.is_active);
            targetButton.textContent = data.is_active ? "비활성화" : "활성화";
            const filter = document.getElementById("status").value;
            if (filter !== "all" && (filter === "active") !== data.is_active) row.remove();
            document.getElementById("empty-products").classList.toggle("d-none", !!document.querySelector("#product-rows tr"));
            notice.textContent = data.message;
            notice.className = "alert alert-success";
            if (toggleButton === targetButton) bootstrap.Modal.getInstance(toggleModal).hide();
        } catch (error) {
            showError(toggleForm, error.message || "상태 변경 결과를 확인하지 못했습니다. 새로고침해 주세요.");
        } finally {
            submit.disabled = false;
        }
    });
})();
