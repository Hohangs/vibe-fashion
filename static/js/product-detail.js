const form = document.getElementById("product-options");
const colorSelect = document.getElementById("product-color");
const sizeSelect = document.getElementById("product-size");
const quantityInput = document.getElementById("product-quantity");
const optionStatus = document.getElementById("option-status");
const quantityStatus = document.getElementById("quantity-status");
const total = document.getElementById("product-total");
const cartButton = document.getElementById("add-to-cart");
const cartStatus = document.getElementById("cart-status");
const basePrice = parseMoney(form.dataset.basePrice);
let requestNumber = 0;
let controller;
let optionsById = new Map();
let adding = false;

function parseMoney(value) {
    const text = String(value);
    if (!/^\d+(?:\.\d+)?$/.test(text)) return null;
    const [whole, fraction = ""] = text.split(".");
    return { units: BigInt(whole + fraction), scale: fraction.length };
}

function formatMoney(value) {
    const digits = value.units.toString().padStart(value.scale + 1, "0");
    const whole = value.scale ? digits.slice(0, -value.scale) : digits;
    const fraction = value.scale ? digits.slice(-value.scale).replace(/0+$/, "") : "";
    return whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (fraction ? `.${fraction}` : "");
}

function sumForQuantity(first, second, quantity) {
    const scale = Math.max(first.scale, second.scale);
    const units = first.units * 10n ** BigInt(scale - first.scale)
        + second.units * 10n ** BigInt(scale - second.scale);
    return { units: units * BigInt(quantity), scale };
}

function resetSelection(message) {
    sizeSelect.replaceChildren(new Option(message, ""));
    sizeSelect.disabled = true;
    quantityInput.value = "1";
    quantityInput.max = "10";
    quantityInput.disabled = true;
    quantityStatus.textContent = "";
    total.textContent = "옵션을 선택해 주세요";
    cartButton.disabled = true;
    cartStatus.textContent = "";
    optionsById = new Map();
}

function updateTotal() {
    const option = optionsById.get(sizeSelect.value);
    const quantity = Number(quantityInput.value);
    const max = option ? Math.min(10, option.stock) : 0;
    const valid = option && option.stock > 0 && basePrice
        && quantityInput.value !== "" && Number.isInteger(quantity) && quantity >= 1 && quantity <= max;
    cartButton.disabled = !valid || adding;
    cartStatus.textContent = "";
    if (!option || option.stock <= 0) {
        quantityInput.disabled = true;
        quantityStatus.textContent = "";
        total.textContent = "옵션을 선택해 주세요";
        return;
    }
    quantityInput.disabled = false;
    quantityInput.max = String(max);
    quantityStatus.textContent = valid ? `최대 ${max}개까지 선택할 수 있습니다.` : `수량은 1개부터 ${max}개까지 입력해 주세요.`;
    total.textContent = valid ? `${formatMoney(sumForQuantity(basePrice, option.additionalPrice, quantity))}원` : "수량을 확인해 주세요";
}

colorSelect.addEventListener("change", async () => {
    const currentRequest = ++requestNumber;
    if (controller) controller.abort();
    resetSelection("색상을 먼저 선택해 주세요");
    optionStatus.textContent = "";
    if (!colorSelect.value) return;

    controller = new AbortController();
    optionStatus.textContent = "사이즈를 불러오는 중입니다.";
    try {
        const parameters = new URLSearchParams({ color: colorSelect.value });
        const response = await fetch(`${form.dataset.sizesUrl}?${parameters}`, { signal: controller.signal });
        const rows = await response.json();
        if (currentRequest !== requestNumber) return;
        if (!response.ok || !Array.isArray(rows)) throw new Error("옵션 조회 실패");
        const options = rows.map((row) => {
            const stock = Number(row.stock);
            const additionalPrice = parseMoney(row.additional_price);
            if (row.option_id == null || row.size == null || row.size === "" || row.stock == null
                || row.additional_price == null || !Number.isInteger(stock) || stock < 0 || !additionalPrice) {
                throw new Error("올바르지 않은 옵션");
            }
            return { id: String(row.option_id), size: String(row.size), stock, additionalPrice };
        });
        sizeSelect.replaceChildren(new Option("사이즈를 선택해 주세요", ""));
        for (const option of options) {
            optionsById.set(option.id, option);
            const extra = option.additionalPrice.units === 0n ? "" : ` (+${formatMoney(option.additionalPrice)}원)`;
            const choice = new Option(`${option.size}${extra}${option.stock === 0 ? " (품절)" : ""}`, option.id);
            choice.disabled = option.stock === 0;
            sizeSelect.add(choice);
        }
        sizeSelect.disabled = options.length === 0;
        optionStatus.textContent = options.length === 0 ? "선택한 색상에 등록된 사이즈가 없습니다." : "";
    } catch (error) {
        if (currentRequest !== requestNumber || error.name === "AbortError") return;
        colorSelect.value = "";
        resetSelection("색상을 다시 선택해 주세요");
        optionStatus.textContent = "사이즈를 불러오지 못했습니다. 색상을 다시 선택해 주세요.";
    }
});

sizeSelect.addEventListener("change", () => {
    quantityInput.value = "1";
    updateTotal();
});
quantityInput.addEventListener("input", updateTotal);
quantityInput.addEventListener("change", () => {
    const option = optionsById.get(sizeSelect.value);
    if (!option || option.stock <= 0) return;
    const quantity = Number(quantityInput.value);
    const max = Math.min(10, option.stock);
    quantityInput.value = String(Number.isFinite(quantity) ? Math.min(max, Math.max(1, Math.floor(quantity))) : 1);
    updateTotal();
});
form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (cartButton.disabled || adding) return;
    const body = new URLSearchParams(new FormData(form));
    adding = true;
    updateTotal();
    cartStatus.textContent = "장바구니에 담는 중입니다.";
    let message = "";
    try {
        const response = await fetch(form.action, { method: "POST", body });
        if (response.redirected && new URL(response.url).pathname === form.dataset.loginUrl) {
            window.location.assign(response.url);
            return;
        }
        const data = await response.json();
        if (response.ok) {
            window.location.assign(data.cart_url);
            return;
        }
        message = data.error || "장바구니에 담지 못했습니다.";
    } catch (error) {
        message = "담기 결과를 확인하지 못했습니다. 장바구니를 확인해 주세요.";
    } finally {
        adding = false;
        updateTotal();
    }
    cartStatus.textContent = message;
});
