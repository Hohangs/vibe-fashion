const cartPage = document.querySelector(".cart-page");
const cartContent = document.getElementById("cart-content");
const cartMessage = document.getElementById("cart-message");
const deleteDialog = document.getElementById("cart-delete-dialog");
const deleteName = document.getElementById("cart-delete-name");
const deleteConfirm = document.getElementById("cart-delete-confirm");
const csrfToken = document.querySelector('meta[name="csrf-token"]').content;
let deleteUrl = "";
let busy = false;

async function changeCart(url, method, quantity) {
    if (busy) return false;
    busy = true;
    cartContent.inert = true;
    deleteConfirm.disabled = true;
    cartMessage.textContent = "처리 중입니다.";
    try {
        const body = new URLSearchParams({ csrf_token: csrfToken });
        if (quantity !== undefined) body.set("quantity", quantity);
        const response = await fetch(url, { method, body });
        if (response.redirected && new URL(response.url).pathname === cartPage.dataset.loginUrl) {
            window.location.assign(response.url);
            return false;
        }
        const data = await response.json();
        if (!response.ok) {
            cartMessage.textContent = data.error || "장바구니를 변경하지 못했습니다.";
            if (data.changed) cartContent.innerHTML = "";
            return false;
        }
        cartContent.innerHTML = data.html;
        cartMessage.textContent = data.message;
        return true;
    } catch (error) {
        cartContent.innerHTML = "";
        cartMessage.textContent = "변경 결과를 확인하지 못했습니다. 새로고침해 주세요.";
        return false;
    } finally {
        busy = false;
        cartContent.inert = false;
        deleteConfirm.disabled = false;
    }
}

cartContent.addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-action]");
    if (!button || busy) return;
    if (button.dataset.action === "delete") {
        deleteUrl = button.dataset.url;
        deleteName.textContent = button.dataset.name;
        deleteDialog.showModal();
        return;
    }
    const quantity = button.closest("[data-cart-row]").querySelector("input").value;
    await changeCart(button.dataset.url, "PATCH", quantity);
});

document.getElementById("cart-delete-cancel").addEventListener("click", () => deleteDialog.close());
deleteConfirm.addEventListener("click", async () => {
    await changeCart(deleteUrl, "DELETE");
    deleteDialog.close();
});
