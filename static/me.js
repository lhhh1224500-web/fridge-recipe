// 내 정보 화면: 닉네임/비밀번호 변경, 못 먹는 재료, 내가 찾아온 레시피, 회원 탈퇴, 관리자 비밀번호 초기화

// 서버에 JSON으로 보내고, 실패하면 서버가 준 이유(detail)로 에러를 냄
async function api(url, method = "GET", body) {
    const options = { method, headers: {} };
    if (body !== undefined) {
        options.headers["Content-Type"] = "application/json";
        options.body = JSON.stringify(body);
    }
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
        const detail = Array.isArray(data.detail) ? "입력한 내용을 다시 확인해 주세요." : data.detail;
        throw new Error(detail || `요청에 실패했어요. (${res.status})`);
    }
    return data;
}

// 폼 아래 한 줄 안내 (ok=true면 초록, 아니면 빨강)
function showMsg(el, text, ok) {
    if (!el) return;
    el.textContent = text;
    el.classList.toggle("is-ok", Boolean(ok));
    el.classList.toggle("is-fail", !ok && Boolean(text));
}

// 로그아웃/탈퇴할 때 이 브라우저에 남은 내 기록 지우기 (base.html과 같은 목록)
function clearLocalRecords() {
    ["recipeChatLog", "recipeJobs", "confirmedRecipeId"].forEach((key) => {
        try { localStorage.removeItem(key); } catch (err) {}
    });
}

// 폼 하나를 fetch로 처리 (버튼은 처리 중 잠금)
function handleForm(form, work) {
    if (!form) return;
    const msg = form.querySelector(".me-msg");
    form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const button = form.querySelector("button[type=submit]");
        button.disabled = true;
        showMsg(msg, "");
        try {
            const text = await work(new FormData(form));
            if (text) showMsg(msg, text, true);
        } catch (err) {
            showMsg(msg, `⚠️ ${err.message}`, false);
        } finally {
            button.disabled = false;
        }
    });
}

// ---------------------------------------------------------------------------
// 닉네임
// ---------------------------------------------------------------------------
handleForm(document.getElementById("nickname-form"), async (fd) => {
    const data = await api("/me/nickname", "PATCH", { nickname: fd.get("nickname") });
    const topName = document.querySelector(".topbar-name");
    if (topName) topName.textContent = `${data.nickname}님`;
    if (window.APP_USER) window.APP_USER.nickname = data.nickname;
    return "✅ 닉네임을 바꿨어요.";
});

// ---------------------------------------------------------------------------
// 비밀번호 (임시 비밀번호로 들어온 화면도 같은 폼)
// ---------------------------------------------------------------------------
const passwordForm = document.getElementById("password-form");
handleForm(passwordForm, async (fd) => {
    const body = {
        current_password: fd.get("current_password"),
        new_password: fd.get("new_password"),
        new_password2: fd.get("new_password2"),
    };
    if (body.new_password !== body.new_password2) throw new Error("새 비밀번호 확인이 맞지 않아요.");
    const data = await api("/me/password", "POST", body);
    passwordForm.reset();
    if (passwordForm.dataset.after) {
        location.href = passwordForm.dataset.after; // 임시 비밀번호 화면 -> 바꿨으면 앱으로
        return "✅ 바꿨어요. 잠시만요...";
    }
    return `✅ ${data.message}`;
});

// ---------------------------------------------------------------------------
// 못 먹는 재료
// ---------------------------------------------------------------------------
const avoidList = document.getElementById("avoid-list");
const avoidMsg = document.getElementById("avoid-msg");
const LEVEL_TEXT = { allergy: "🚫 알레르기", dislike: "🙅 안 좋아함" };

function renderAvoids(items) {
    if (!avoidList) return;
    avoidList.innerHTML = "";
    if (!items.length) {
        const li = document.createElement("li");
        li.className = "hint";
        li.textContent = "아직 등록한 재료가 없어요.";
        avoidList.appendChild(li);
    }
    items.forEach((item) => {
        const li = document.createElement("li");
        li.className = `avoid-item lv-${item.level}`;

        const head = document.createElement("div");
        head.className = "avoid-item-head";

        const name = document.createElement("strong");
        name.textContent = item.term; // textContent: 입력한 글에 HTML이 섞여도 안전
        head.appendChild(name);

        // 누르면 알레르기 <-> 안 좋아함
        const level = document.createElement("button");
        level.type = "button";
        level.className = "avoid-level-btn";
        level.textContent = LEVEL_TEXT[item.level] || item.level;
        level.title = "눌러서 바꾸기";
        level.addEventListener("click", () => saveAvoid(item.term, item.level === "allergy" ? "dislike" : "allergy"));
        head.appendChild(level);

        const del = document.createElement("button");
        del.type = "button";
        del.className = "avoid-del-btn";
        del.textContent = "×";
        del.setAttribute("aria-label", `${item.term} 지우기`);
        del.addEventListener("click", () => deleteAvoid(item.id));
        head.appendChild(del);
        li.appendChild(head);

        // 묶음이면 무엇을 확인하는지 보여줌
        if (item.group || item.covers.length) {
            const info = document.createElement("p");
            info.className = "avoid-covers";
            info.textContent = `${item.group ? `${item.group}: ` : ""}${item.covers.join(", ")}${item.covers.length >= 12 ? " 등" : ""}`;
            li.appendChild(info);
        }
        if (item.level === "allergy" && item.maybe.length) {
            const maybe = document.createElement("p");
            maybe.className = "avoid-covers is-maybe";
            maybe.textContent = `확인 필요: ${item.maybe.join(", ")} (들어 있을 수 있어요)`;
            li.appendChild(maybe);
        }
        avoidList.appendChild(li);
    });
}

async function loadAvoids() {
    if (!avoidList) return; // 임시 비밀번호 화면에는 없음
    try {
        renderAvoids(await api("/me/avoids"));
    } catch (err) {
        showMsg(avoidMsg, `⚠️ ${err.message}`, false);
    }
}

async function saveAvoid(term, level) {
    showMsg(avoidMsg, "");
    try {
        const item = await api("/me/avoids", "POST", { term, level });
        await loadAvoids();
        showMsg(avoidMsg, `✅ '${item.term}'을(를) ${LEVEL_TEXT[item.level]}(으)로 저장했어요.`, true);
        return true;
    } catch (err) {
        showMsg(avoidMsg, `⚠️ ${err.message}`, false);
        return false;
    }
}

async function deleteAvoid(id) {
    try {
        await api(`/me/avoids/${id}`, "DELETE");
        await loadAvoids();
        showMsg(avoidMsg, "");
    } catch (err) {
        showMsg(avoidMsg, `⚠️ ${err.message}`, false);
    }
}

document.getElementById("avoid-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const term = String(fd.get("term") || "").trim();
    if (!term) return;
    if (await saveAvoid(term, fd.get("level"))) e.target.term.value = "";
});

document.getElementById("avoid-quick")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-term]");
    if (btn) saveAvoid(btn.dataset.term, "allergy");
});

// ---------------------------------------------------------------------------
// 내가 찾아온 레시피
// ---------------------------------------------------------------------------
const myList = document.getElementById("my-recipe-list");

async function loadMyRecipes() {
    if (!myList) return;
    let recipes;
    try {
        recipes = await api("/me/recipes");
    } catch (err) {
        myList.innerHTML = "";
        const li = document.createElement("li");
        li.className = "hint";
        li.textContent = `⚠️ ${err.message}`;
        myList.appendChild(li);
        return;
    }
    myList.innerHTML = "";
    if (!recipes.length) {
        const li = document.createElement("li");
        li.className = "hint";
        li.textContent = "아직 찾아온 레시피가 없어요. 레시피 탭에서 없는 요리를 검색하면 찾아와요.";
        myList.appendChild(li);
        return;
    }
    recipes.forEach((r) => {
        const li = document.createElement("li");
        li.className = "my-recipe-item";
        li.dataset.recipeId = r.id; // 못 먹는 재료 표시(avoid-badges.js)가 붙음

        const link = document.createElement("a");
        link.href = `/recipes-page?recipe=${r.id}`;
        link.className = "my-recipe-link";
        const title = document.createElement("h3");
        title.textContent = r.name;
        link.appendChild(title);
        if (r.summary) {
            const summary = document.createElement("p");
            summary.className = "recipe-summary";
            summary.textContent = r.summary;
            link.appendChild(summary);
        }
        const source = document.createElement("small");
        source.textContent = r.source || "출처 정보 없음";
        link.appendChild(source);
        li.appendChild(link);

        const del = document.createElement("button");
        del.type = "button";
        del.className = "my-recipe-del";
        del.textContent = "🗑 삭제";
        del.addEventListener("click", async () => {
            if (!confirm(`'${r.name}' 레시피를 지울까요?\n다른 사람에게서도 사라져요.`)) return;
            del.disabled = true;
            try {
                await api(`/recipes/${r.id}`, "DELETE");
                li.remove();
                if (!myList.querySelector(".my-recipe-item")) loadMyRecipes();
            } catch (err) {
                del.disabled = false;
                alert(err.message);
            }
        });
        li.appendChild(del);
        myList.appendChild(li);
    });
}

// ---------------------------------------------------------------------------
// 회원 탈퇴
// ---------------------------------------------------------------------------
handleForm(document.getElementById("delete-form"), async (fd) => {
    if (!confirm("정말 탈퇴할까요? 되돌릴 수 없어요.")) return "";
    await api("/me/delete", "POST", { password: fd.get("password") });
    clearLocalRecords();
    alert("탈퇴했어요. 그동안 이용해 주셔서 고마워요.");
    location.href = "/recipes-page";
    return "";
});

// ---------------------------------------------------------------------------
// 관리자
// ---------------------------------------------------------------------------
const tempBox = document.getElementById("temp-password");

handleForm(document.getElementById("reset-form"), async (fd) => {
    const username = String(fd.get("username") || "").trim();
    if (!confirm(`'${username}'의 비밀번호를 임시 비밀번호로 바꿀까요?\n그 사람은 모든 기기에서 로그아웃돼요.`)) return "";
    const data = await api("/admin/reset-password", "POST", { username });
    document.getElementById("temp-who").textContent = `${data.nickname}(${data.username})`;
    document.getElementById("temp-value").textContent = data.temp_password;
    tempBox.hidden = false;
    document.getElementById("reset-form").reset();
    return "✅ 초기화했어요.";
});

document.getElementById("temp-copy")?.addEventListener("click", async (e) => {
    const value = document.getElementById("temp-value").textContent;
    try {
        await navigator.clipboard.writeText(value);
        e.target.textContent = "복사됨";
    } catch (err) {
        e.target.textContent = "길게 눌러 복사";
    }
});

async function loadStats() {
    const el = document.getElementById("admin-stats");
    if (!el) return;
    try {
        const s = await api("/admin/stats");
        el.textContent = `회원 ${s.users}명 · 레시피 ${s.recipes}개 (회원이 찾아온 것 ${s.found_by_users}개)`;
    } catch (err) {
        el.textContent = `⚠️ ${err.message}`;
    }
}

loadAvoids();
loadMyRecipes();
loadStats();
