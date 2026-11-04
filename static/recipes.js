// 레시피 검색/추천 페이지 스크립트

const CONFIRMED_KEY = "confirmedRecipeId";

function renderIngredientsText(ingredients) {
    return ingredients
        .map((i) => {
            const measureParts = [];
            if (i.amount) measureParts.push(i.amount);
            if (i.unit) measureParts.push(i.unit);
            const measureText = measureParts.join(" ");
            return `${i.ingredient.name}${measureText ? ` ${measureText}` : ""}`;
        })
        .join(", ");
}

// ---------------------------------------------------------------------------
// 외부(식약처 -> TheMealDB -> 웹 검색)에서 레시피 찾아오기
// 서버가 뒤에서 찾기 때문에 다른 화면으로 가도 계속 찾음 (search-jobs.js)
// ---------------------------------------------------------------------------
async function findExternally(query) {
    const job = await RecipeJobs.start(query);
    if (job.status === "done") return job; // 이미 저장돼 있던 경우
    return RecipeJobs.wait(job.job_id);
}

// 검색 결과 카드 (레시피 이름에 HTML이 섞여도 안전하게 textContent 사용)
function makeRecipeCard(r) {
    const card = document.createElement("div");
    card.className = "recipe-item";
    card.addEventListener("click", () => showRecipeDetail(r.id));

    const title = document.createElement("h3");
    title.textContent = `${r.name}${r.cuisine ? ` (${r.cuisine})` : ""}`;

    const ing = document.createElement("p");
    ing.textContent = `필요한 재료: ${renderIngredientsText(r.ingredients) || "정보 없음"}`;

    card.append(title, ing);
    return card;
}

// 검색 진행 상황 한 줄 ("😢 없어요", "🔍 찾는 중...", "✅ 찾았어요" 등)
function addStatusLine(container, text, kind) {
    const p = document.createElement("p");
    p.className = `status-line status-${kind}`;
    p.textContent = text;
    container.appendChild(p);
    return p;
}

// 검색 결과 영역에 "찾는 중" 묶음을 만들고, 끝나면 결과로 바꿈
// similar: 이름이 비슷한 저장된 레시피 (기본 김치찌개를 찾는 동안 완자김치찌개를 아래에 보여줌)
async function showExternalSearch(container, query, { missLine, jobId, similar = [] } = {}) {
    const status = document.createElement("div");
    status.className = "search-status";
    const found = document.createElement("div"); // 찾은 레시피 카드가 들어갈 자리
    container.append(status, found);

    if (similar.length) {
        const title = document.createElement("p");
        title.className = "hint";
        title.style.marginTop = "12px";
        title.textContent = "혹시 이 레시피를 찾으셨나요? (저장된 레시피 중 비슷한 것)";
        container.appendChild(title);
        similar.forEach((r) => container.appendChild(makeRecipeCard(r)));
    }

    if (missLine) addStatusLine(status, missLine, "miss");
    const loading = addStatusLine(status, `🔍 '${query}' 레시피를 다른 곳에서 찾아보는 중이에요`, "loading");
    const tip = addStatusLine(
        status,
        "식품안전나라 → TheMealDB → 인터넷 순서로 찾아요. 1~2분 정도 걸릴 수 있어요. 다른 화면으로 가도 계속 찾고, 다 찾으면 알려 드려요.",
        "tip"
    );

    let result;
    try {
        result = jobId ? await RecipeJobs.wait(jobId) : await findExternally(query);
    } catch (err) {
        loading.remove();
        tip.remove();
        addStatusLine(status, `⚠️ ${err.message || "레시피를 찾는 중 오류가 났어요."}`, "fail");
        return;
    }

    // 그 사이 새로 검색해서 이 묶음이 화면에서 지워졌으면 알림으로 대신 알려줌
    if (!status.isConnected) {
        RecipeJobs.notify(result);
        return;
    }

    loading.remove();
    tip.remove();
    if (result.found) {
        addStatusLine(status, `✅ ${result.message}`, "ok");
        result.recipes.forEach((r) => found.appendChild(makeRecipeCard(r)));
    } else {
        addStatusLine(status, `❌ ${result.message}`, "fail");
    }
}

// ---------------------------------------------------------------------------
// 레시피 이름으로 검색 ("부대찌개", "부대찌개 레시피 알려줘" 둘 다 됨)
// 1) 우리 DB에서 이름이 정확히 같은 레시피 -> 있으면 바로 보여줌
// 2) 없으면 "없어요" + "찾는 중..." 표시 후 서버가 외부에서 찾아서 저장 (비슷한 레시피는 아래에 같이)
// 3) 외부에도 없으면 "찾을 수 없어요"
// ---------------------------------------------------------------------------
document.getElementById("search-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = document.getElementById("search-input");
    const button = e.target.querySelector("button[type=submit]");
    const container = document.getElementById("search-results");
    const q = input.value.trim();
    if (!q) return;

    container.innerHTML = "";
    button.disabled = true;

    try {
        // 1) 우리 DB
        const res = await fetch(`/recipes/lookup?q=${encodeURIComponent(q)}`);
        if (!res.ok) throw new Error(`검색에 실패했어요. (${res.status})`);
        const data = await res.json();

        if (data.recipes.length > 0) {
            data.recipes.forEach((r) => container.appendChild(makeRecipeCard(r)));
            return;
        }

        // 2) DB에 없음 -> 외부에서 찾기 (버튼은 바로 풀어서 다른 검색도 할 수 있게)
        button.disabled = false;
        await showExternalSearch(container, data.query, {
            missLine: `😢 저장된 레시피 중에 '${data.query}'가 없어요.`,
            similar: data.similar || [],
        });
    } catch (err) {
        console.error(err);
        addStatusLine(container, `⚠️ ${err.message || "서버와 통신 중 오류가 발생했어요."}`, "fail");
    } finally {
        button.disabled = false;
    }
});

// 화면에 다시 들어왔을 때: 아직 찾는 중인 이름 검색이 있으면 이어서 보여줌
function resumePendingSearches() {
    const jobs = RecipeJobs.pending("search");
    if (jobs.length === 0) return;
    const container = document.getElementById("search-results");
    jobs.forEach((job) => showExternalSearch(container, job.query, { jobId: job.id }));
}

// 알림의 "보기"로 들어오면 (/recipes-page?recipe=12) 그 레시피를 바로 열어줌
function openRecipeFromUrl() {
    const id = Number(new URLSearchParams(location.search).get("recipe"));
    if (id > 0) showRecipeDetail(id);
}

document.getElementById("recommend-btn").addEventListener("click", async () => {
    const res = await fetch("/recipes/");
    const container = document.getElementById("recommend-results");
    container.innerHTML = "";

    if (!res.ok) {
        const err = await res.json();
        container.innerHTML = `<p class="hint">${err.detail}</p>`;
        return;
    }

    const matches = await res.json();

    if (matches.length === 0) {
        container.innerHTML = `<p class="hint">추천할 만한 레시피가 없어요.</p>`;
        return;
    }

    matches.forEach((m) => {
        const missingHtml = m.missing_ingredients.length
            ? `<p class="missing">부족한 재료: ${m.missing_ingredients.join(", ")}</p>`
            : `<p class="ok">모든 재료를 가지고 있어요!</p>`;
        container.innerHTML += `
            <div class="recipe-item" onclick="showRecipeDetail(${m.recipe.id})">
                <h3>${m.recipe.name}</h3>
                <p>매칭: ${m.matched_count} / ${m.total_count}</p>
                ${missingHtml}
            </div>
        `;
    });
});

// ---------------------------------------------------------------------------
// 레시피 상세보기 모달 (단계별 사진 + 글)
// ---------------------------------------------------------------------------
function renderStepsHtml(recipe) {
    // steps(단계별 목록)가 있으면 그걸 우선 사용, 없으면 예전 방식(instructions 통짜 텍스트)으로 폴백
    if (recipe.steps && recipe.steps.length > 0) {
        return recipe.steps
            .map(
                (s) => `
                <div class="step-item">
                    <div class="step-number">${s.step_number}</div>
                    <div class="step-body">
                        ${s.image_url ? `<img src="${s.image_url}" class="step-image" alt="${s.step_number}단계">` : ""}
                        <p class="step-text">${s.text}</p>
                    </div>
                </div>
            `
            )
            .join("");
    }

    if (recipe.instructions) {
        return `<div class="modal-instructions">${recipe.instructions}</div>`;
    }

    return `<p class="hint">등록된 조리 순서가 없어요.</p>`;
}

// 출처 표시
// - 인터넷에서 찾은 레시피: 여러 글을 참고해 AI가 정리한 것이라 글 목록으로 보여줌
//   · 참고한 글: AI가 답에 직접 인용한 글
//   · 함께 본 글: AI가 검색하면서 본 글 (실제로 바탕이 됐는지는 알 수 없음)
//   (둘 다 서버가 직접 열어서 요리 이름을 확인한 링크만 옴. 확인된 게 없으면 링크 없이)
function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function renderLinkList(links) {
    return links
        .map((link) => {
            try {
                const url = new URL(link.url);
                if (url.protocol !== "http:" && url.protocol !== "https:") return "";
                const host = url.hostname.replace(/^www\./, "");
                const label = link.title ? `${link.title} (${host})` : host;
                return `<br>· <a href="${escapeHtml(url.href)}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)}</a>`;
            } catch (err) {
                return "";
            }
        })
        .join("");
}

function renderSourceHtml(recipe) {
    if (recipe.source === "웹 검색") {
        const all = recipe.source_links || [];
        const cited = renderLinkList(all.filter((l) => l.cited));
        const seen = renderLinkList(all.filter((l) => !l.cited));
        return `<p class="hint">🌐 인터넷의 여러 레시피를 참고해 AI가 정리했어요.`
            + `${cited ? `<br>참고한 글:${cited}` : ""}`
            + `${seen ? `<br>함께 본 글:${seen}` : ""}</p>`;
    }
    if (recipe.source) return `<p class="hint">출처: ${escapeHtml(recipe.source)}</p>`;
    return "";
}

// 레시피 확정: 기존에 확정한 레시피는 덮어쓰고, 새 레시피를 저장한 뒤 요리 모드로 이동
function confirmRecipe(recipeId) {
    localStorage.setItem(CONFIRMED_KEY, String(recipeId));
    location.href = `/cook/${recipeId}`;
}

async function showRecipeDetail(recipeId) {
    const modal = document.getElementById("recipe-modal");
    const body = document.getElementById("modal-body");

    modal.classList.remove("hidden");
    body.innerHTML = "불러오는 중...";

    try {
        const res = await fetch(`/recipes/${recipeId}`);
        if (!res.ok) {
            body.innerHTML = "레시피 정보를 불러오지 못했어요.";
            return;
        }
        const recipe = await res.json();

        const ingredientsHtml = renderIngredientsText(recipe.ingredients);
        const stepsHtml = renderStepsHtml(recipe);

        const currentConfirmed = localStorage.getItem(CONFIRMED_KEY);
        const isAlreadyConfirmed = currentConfirmed === String(recipe.id);
        const hasOtherConfirmed = currentConfirmed && !isAlreadyConfirmed;

        body.innerHTML = `
            ${recipe.image_url ? `<img src="${recipe.image_url}" class="modal-image" alt="${recipe.name}">` : ""}
            <h2>${recipe.name} ${recipe.cuisine ? `<span class="modal-cuisine">${recipe.cuisine}</span>` : ""}</h2>
            ${renderSourceHtml(recipe)}
            <h3>필요한 재료</h3>
            <p class="modal-ingredients">${ingredientsHtml || "정보 없음"}</p>
            <h3>만드는 법</h3>
            <div class="step-list">${stepsHtml}</div>
            ${hasOtherConfirmed ? `<p class="hint" style="margin-top:16px;">이미 확정한 레시피가 있어요. 확정하면 새 레시피로 바뀌어요.</p>` : ""}
            <button class="confirm-btn" onclick="confirmRecipe(${recipe.id})">${isAlreadyConfirmed ? "이 레시피 보러가기 →" : "이 레시피 확정하기 →"}</button>
        `;
    } catch (err) {
        body.innerHTML = "레시피 정보를 불러오는 중 오류가 발생했어요.";
    }
}

function closeRecipeModal() {
    document.getElementById("recipe-modal").classList.add("hidden");
}

document.getElementById("recipe-modal").addEventListener("click", (e) => {
    if (e.target.id === "recipe-modal") {
        closeRecipeModal();
    }
});

// ---------------------------------------------------------------------------
// AI 레시피 채팅 ("채소 안 들어간 요리 찾아줘", "부대찌개 레시피 알려줘" 등)
// - 질문은 서버 작업으로 처리 -> 보내자마자 다른 화면으로 가도 끝까지 진행
// - 대화 내용은 브라우저에 저장(ChatLog) -> 다시 들어와도 그대로 보임
// ---------------------------------------------------------------------------
const rcLog = document.getElementById("rc-log");

function rcScrollDown() {
    rcLog.scrollTop = rcLog.scrollHeight;
}

function rcAddBubble(role, text) {
    const div = document.createElement("div");
    div.className = `rc-bubble rc-${role}`;
    div.textContent = text; // textContent 사용: AI 답변에 HTML이 섞여도 안전
    rcLog.appendChild(div);
    rcScrollDown();
    return div;
}

// 저장된 형태의 레시피 카드 [{id, name, cuisine, ingredientsText}]
function rcAddCards(recipes) {
    recipes.forEach((r) => {
        const card = document.createElement("div");
        card.className = "recipe-item rc-card";
        card.addEventListener("click", () => showRecipeDetail(r.id));

        const title = document.createElement("h3");
        title.textContent = `${r.name}${r.cuisine ? ` (${r.cuisine})` : ""}`;

        const ing = document.createElement("p");
        ing.textContent = `재료: ${r.ingredientsText || "정보 없음"}`;

        card.append(title, ing);
        rcLog.appendChild(card);
    });
    rcScrollDown();
}

function rcRenderItem(item) {
    if (item.type === "bubble") rcAddBubble(item.role, item.text);
    else if (item.type === "cards") rcAddCards(item.recipes || []);
}

function rcRenderAll() {
    rcLog.innerHTML = "";
    ChatLog.load().forEach(rcRenderItem);
}

// 채팅 작업이 끝날 때까지 "답을 찾는 중" 말풍선을 보여주다가 결과로 바꿈
async function rcWaitJob(jobId) {
    const loading = rcAddBubble("bot", "💬 AI가 답을 찾는 중이에요");
    loading.classList.add("rc-loading");

    const result = await RecipeJobs.wait(jobId, (data) => {
        // DB에 없는 요리라서 외부에서 찾는 단계로 넘어가면 문구를 바꿔줌
        if (data.stage === "searching" && data.reply) {
            loading.textContent = `${data.reply}\n🔍 다른 곳에서 레시피를 찾아보는 중이에요`;
            rcScrollDown();
        }
    });

    loading.remove();
    ChatLog.addResult(result).forEach(rcRenderItem);
}

document.getElementById("rc-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = document.getElementById("rc-input");
    const sendBtn = document.getElementById("rc-send");
    const message = input.value.trim();
    if (!message) return;

    const history = ChatLog.history(); // 이번 질문을 넣기 전까지의 대화
    const userItem = { type: "bubble", role: "user", text: message };
    ChatLog.add(userItem);
    rcRenderItem(userItem);
    input.value = "";
    sendBtn.disabled = true;

    try {
        const job = await RecipeJobs.startChat(message, history);
        sendBtn.disabled = false; // 작업이 시작되면 바로 다음 질문도 보낼 수 있게
        if (job.status === "done") {
            ChatLog.addResult(job).forEach(rcRenderItem);
        } else {
            await rcWaitJob(job.job_id);
        }
    } catch (err) {
        console.error(err);
        const errItem = { type: "bubble", role: "bot", text: `⚠️ ${err.message || "서버와 통신 중 오류가 발생했어요."}` };
        ChatLog.add(errItem);
        rcRenderItem(errItem);
    } finally {
        sendBtn.disabled = false;
        input.focus();
    }
});

document.getElementById("rc-clear").addEventListener("click", () => {
    if (!confirm("AI와 나눈 대화를 지울까요?")) return;
    ChatLog.clear();
    rcRenderAll();
});

// 화면을 열면: 저장된 대화를 다시 그리고, 아직 답을 기다리는 질문이 있으면 이어서 기다림
rcRenderAll();
RecipeJobs.pending("chat").forEach((job) => rcWaitJob(job.id));

resumePendingSearches();
openRecipeFromUrl();