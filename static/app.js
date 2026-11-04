// 메인(냉장고) 페이지 스크립트

// 서버 응답에서 사용자에게 보여줄 오류 문구를 꺼냄 (FastAPI는 오류를 detail에 담아 보냄)
async function readError(res, fallback) {
    try {
        const data = await res.json();
        if (typeof data.detail === "string") return data.detail;
        // 입력값 검사 실패(422)는 detail이 목록으로 옴
        if (Array.isArray(data.detail)) return "입력한 값을 다시 확인해 주세요.";
    } catch (err) {
        // JSON이 아닌 응답 (서버 다운 등)
    }
    return `${fallback} (${res.status})`;
}

// ---------------- 채팅으로 재료 추가 ----------------
document.getElementById("chat-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = document.getElementById("chat-input");
    const button = e.target.querySelector("button[type=submit]");
    const replyBox = document.getElementById("chat-reply");
    const message = input.value.trim();
    if (!message) return;

    button.disabled = true;
    replyBox.textContent = "재료를 확인하는 중...";

    try {
        const res = await fetch("/chat", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ message }),
        });

        if (!res.ok) {
            replyBox.textContent = await readError(res, "재료 추가에 실패했어요.");
            return; // 실패하면 입력한 글은 남겨둬서 다시 보낼 수 있게 함
        }

        const data = await res.json();
        replyBox.textContent = data.reply;
        input.value = "";
        if (data.added_ingredients && data.added_ingredients.length > 0) {
            setTimeout(() => location.reload(), 600);
        }
    } catch (err) {
        console.error(err);
        replyBox.textContent = "서버에 연결하지 못했어요. 서버가 켜져 있는지 확인해 주세요.";
    } finally {
        button.disabled = false;
    }
});

// ---------------- 직접 재료 추가 ----------------
document.getElementById("manual-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const button = e.target.querySelector("button[type=submit]");
    const name = document.getElementById("manual-name").value.trim();
    const qtyText = document.getElementById("manual-qty").value.trim();
    const expiryInput = document.getElementById("manual-expiry");
    const expiresOn = expiryInput ? expiryInput.value : ""; // 비우면 서버가 카테고리 기본값으로 계산
    if (!name) return;

    // 수량 칸 하나에 숫자+단위를 같이 받음: "3개" -> 3, 개 / "500 ml" -> 500, ml / "3" -> 3, (개)
    // 비워두면 '수량 모름'으로 추가
    let quantity = null;
    let unit = null;
    if (qtyText) {
        const match = qtyText.replace(",", ".").match(/^(\d+(?:\.\d+)?)\s*(.*)$/);
        if (!match) {
            alert("수량은 숫자로 시작해 주세요. (예: 3개, 200g, 500ml)");
            return;
        }
        quantity = parseFloat(match[1]);
        unit = match[2].trim() || null; // 단위를 안 적으면 서버에서 '개'로 봄
    }

    button.disabled = true;
    try {
        const res = await fetch("/ingredients/pantry", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                ingredient_name: name,
                quantity: quantity,
                unit: unit || null,
                expires_on: expiresOn || null,
            }),
        });

        if (!res.ok) {
            alert(await readError(res, "재료를 추가하지 못했어요."));
            return;
        }
        location.reload();
    } catch (err) {
        console.error(err);
        alert("서버에 연결하지 못했어요. 서버가 켜져 있는지 확인해 주세요.");
    } finally {
        button.disabled = false;
    }
});

// ---------------- 사진으로 재료 인식 (확인 후 저장) ----------------
// 1) 사진 업로드 -> /chat/photo/preview 로 인식만 함 (저장 X)
// 2) "이 재료들이 맞나요?" 목록에서 이름/수량을 고치고, 아닌 건 체크 해제
// 3) "선택한 재료 저장" -> /chat/confirm 으로 체크한 것만 저장
const photoConfirm = document.getElementById("photo-confirm");
const photoList = document.getElementById("photo-confirm-list");

// 확인 목록의 한 줄 만들기 (사용자 글자가 들어가므로 innerHTML 대신 요소를 직접 만듦)
function addPhotoRow(name = "", quantity = "") {
    const li = document.createElement("li");
    li.className = "photo-confirm-row";

    const check = document.createElement("input");
    check.type = "checkbox";
    check.checked = true;
    check.className = "photo-confirm-check";
    check.setAttribute("aria-label", "저장할지 선택");

    const nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.value = name;
    nameInput.placeholder = "재료 이름";
    nameInput.className = "photo-confirm-name";

    const qtyInput = document.createElement("input");
    qtyInput.type = "text";
    qtyInput.value = quantity;
    qtyInput.placeholder = "수량 (예: 3개)";
    qtyInput.className = "photo-confirm-qty";

    // 체크를 풀면 흐리게 표시
    check.addEventListener("change", () => li.classList.toggle("is-off", !check.checked));

    li.append(check, nameInput, qtyInput);
    photoList.appendChild(li);
    return li;
}

function closePhotoConfirm() {
    photoConfirm.hidden = true;
    photoList.innerHTML = "";
}

document.getElementById("photo-input").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    if (!file) return;

    const replyBox = document.getElementById("chat-reply");
    replyBox.textContent = "사진 분석 중... (몇 초 걸릴 수 있어요)";
    closePhotoConfirm();

    const formData = new FormData();
    formData.append("file", file);

    try {
        const res = await fetch("/chat/photo/preview", { method: "POST", body: formData });

        if (!res.ok) {
            replyBox.textContent = await readError(res, "사진 인식에 실패했어요.");
            return;
        }

        const data = await res.json();
        const items = (data && data.items) || [];
        if (items.length === 0) {
            replyBox.textContent = "사진에서 식재료를 인식하지 못했어요. 더 선명한 사진으로 다시 시도해주세요.";
            return;
        }

        replyBox.textContent = "";
        items.forEach((item) => addPhotoRow(item.name, item.quantity || ""));
        photoConfirm.hidden = false;
        photoConfirm.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
        console.error(err);
        replyBox.textContent = "사진 업로드 중 오류가 발생했어요.";
    } finally {
        e.target.value = ""; // 같은 사진을 다시 선택해도 change 이벤트가 발생하도록 초기화
    }
});

document.getElementById("photo-confirm-add").addEventListener("click", () => {
    addPhotoRow().querySelector(".photo-confirm-name").focus();
});

document.getElementById("photo-confirm-cancel").addEventListener("click", () => {
    closePhotoConfirm();
    document.getElementById("chat-reply").textContent = "사진 인식 결과를 저장하지 않았어요.";
});

document.getElementById("photo-confirm-save").addEventListener("click", async (e) => {
    const button = e.currentTarget;
    const replyBox = document.getElementById("chat-reply");

    // 체크된 줄 중 이름이 있는 것만
    const items = [...photoList.querySelectorAll(".photo-confirm-row")]
        .filter((li) => li.querySelector(".photo-confirm-check").checked)
        .map((li) => ({
            name: li.querySelector(".photo-confirm-name").value.trim(),
            quantity: li.querySelector(".photo-confirm-qty").value.trim() || null,
        }))
        .filter((item) => item.name);

    if (items.length === 0) {
        alert("저장할 재료를 하나 이상 골라 주세요.");
        return;
    }

    button.disabled = true;
    try {
        const res = await fetch("/chat/confirm", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ items }),
        });
        if (!res.ok) {
            alert(await readError(res, "저장하지 못했어요."));
            return;
        }
        const data = await res.json();
        closePhotoConfirm();
        replyBox.textContent = data.reply;
        setTimeout(() => location.reload(), 800);
    } catch (err) {
        console.error(err);
        alert("서버에 연결하지 못했어요. 서버가 켜져 있는지 확인해 주세요.");
    } finally {
        button.disabled = false;
    }
});

// 예전 index.html(삭제 버튼에 onclick이 있던 버전)과도 동작하도록 남겨둠
async function deletePantryItem(id) {
    await fetch(`/ingredients/pantry/${id}`, { method: "DELETE" });
    location.reload();
}