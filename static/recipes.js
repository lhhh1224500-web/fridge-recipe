// 레시피 검색/추천 페이지 스크립트

const CONFIRMED_KEY = "confirmedRecipeId";

// 로그인한 사람 (base.html이 넣어 줌). 로그인 안 했으면 null
function currentUser() {
    return window.APP_USER || null;
}

// "로그인하면 ~할 수 있어요" 안내 줄 (로그인 링크 포함)
function makeLoginNeeded(text) {
    const p = document.createElement("p");
    p.className = "login-needed";
    const link = document.createElement("a");
    link.href = `/login?next=${encodeURIComponent(location.pathname)}`;
    link.textContent = "로그인";
    p.append(link, `하면 ${text}`);
    return p;
}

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
// 외부(식약처 -> TheMealDB)에서 레시피 찾아오기 (검색과 AI 채팅이 같이 씀)
// 서버가 뒤에서 찾기 때문에 다른 화면으로 가도 계속 찾음 (search-jobs.js)
// ---------------------------------------------------------------------------

// "⏹ 그만 찾기" 버튼: 누르면 서버 작업을 멈춤 -> 기다리던 곳은 {cancelled: true} 결과를 받음
function makeStopButton(jobId) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "stop-search-btn";
    btn.textContent = "⏹ 그만 찾기";
    btn.addEventListener("click", () => {
        btn.disabled = true;
        btn.textContent = "멈추는 중";
        RecipeJobs.cancel(jobId);
    });
    return btn;
}

// 검색 결과 카드 (레시피 이름에 HTML이 섞여도 안전하게 textContent 사용)
function makeRecipeCard(r) {
    const card = document.createElement("div");
    card.className = "recipe-item";
    card.dataset.recipeId = r.id; // 레시피를 지우면 화면에서도 같이 없애려고
    card.addEventListener("click", () => showRecipeDetail(r.id));

    const title = document.createElement("h3");
    title.textContent = `${r.name}${r.cuisine ? ` (${r.cuisine})` : ""}`;
    card.appendChild(title);

    // 한 줄 소개: 같은 이름의 레시피가 여러 개일 때 구분용
    if (r.summary) {
        const summary = document.createElement("p");
        summary.className = "recipe-summary";
        summary.textContent = r.summary;
        card.appendChild(summary);
    }

    const ing = document.createElement("p");
    ing.textContent = `필요한 재료: ${renderIngredientsText(r.ingredients) || "정보 없음"}`;
    card.appendChild(ing);
    return card;
}

// "🔄 다른 레시피 찾기" 버튼: 저장된 레시피가 마음에 안 들 때 다른 레시피를 새로 찾아옴
function makeAnotherButton(container, query) {
    if (!currentUser()) return makeLoginNeeded("다른 레시피를 찾아올 수 있어요."); // AI 요금이 들어서 로그인한 사람만
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "another-btn";
    btn.textContent = `🔄 다른 '${query}' 레시피 찾기`;
    btn.addEventListener("click", () => {
        btn.remove(); // 한 번 누르면 찾는 동안은 숨김 (결과 아래에 다시 생김)
        showExternalSearch(container, query, { another: true });
    });
    return btn;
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
// another: true면 이미 저장된 레시피 말고 다른 레시피를 찾음
async function showExternalSearch(container, query, { missLine, jobId, similar = [], another = false } = {}) {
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

    // 외부에서 찾기는 AI 요금이 들어서 로그인한 사람만 (진행 중인 작업을 이어 보는 건 괜찮음)
    if (!currentUser() && !jobId) {
        status.appendChild(makeLoginNeeded("인터넷에서 찾아서 저장해 드려요."));
        return;
    }

    const loading = addStatusLine(
        status,
        another
            ? `🔍 저장된 것과 다른 '${query}' 레시피를 찾아보는 중이에요`
            : `🔍 '${query}' 레시피를 다른 곳에서 찾아보는 중이에요`,
        "loading"
    );
    const tip = addStatusLine(
        status,
        "식품안전나라 → TheMealDB → 인터넷 순서로 찾아요. 1분 정도 걸릴 수 있어요. 다른 화면으로 가도 계속 찾고, 다 찾으면 알려 드려요.",
        "tip"
    );

    let result;
    let stopBtn = null;
    try {
        if (!jobId) {
            // another=true: 이미 저장된 레시피 말고 다른 레시피를 찾음
            const job = await RecipeJobs.start(query, another);
            if (job.status === "done") result = job; // 이미 저장돼 있던 경우
            else jobId = job.job_id;
        }
        if (!result) {
            stopBtn = makeStopButton(jobId); // 잘못 찾는 것 같으면 멈출 수 있게
            status.appendChild(stopBtn);
            result = await RecipeJobs.wait(jobId);
        }
    } catch (err) {
        loading.remove();
        tip.remove();
        stopBtn?.remove();
        addStatusLine(status, `⚠️ ${err.message || "레시피를 찾는 중 오류가 났어요."}`, "fail");
        return;
    }

    // 그 사이 새로 검색해서 이 묶음이 화면에서 지워졌으면 알림으로 대신 알려줌 (직접 멈춘 건 알릴 필요 없음)
    if (!status.isConnected) {
        if (!result.cancelled) RecipeJobs.notify(result);
        return;
    }

    loading.remove();
    tip.remove();
    stopBtn?.remove();
    if (result.cancelled) {
        addStatusLine(status, `⏹ ${result.message || "찾기를 멈췄어요."} 찾은 레시피는 저장하지 않아요.`, "miss");
    } else if (result.found) {
        addStatusLine(status, `✅ ${result.message}`, "ok");
        result.recipes.forEach((r) => found.appendChild(makeRecipeCard(r)));
        found.appendChild(makeAnotherButton(found, query)); // 이것도 마음에 안 들면 또 찾을 수 있게
    } else {
        addStatusLine(status, `❌ ${result.message}`, "fail");
    }
}

// ---------------------------------------------------------------------------
// 레시피 이름으로 검색 ("부대찌개", "부대찌개 레시피 알려줘" 둘 다 됨)
// 1) 우리 DB 검색 -> 있으면 바로 보여줌
// 2) 없으면 "없어요" + "찾는 중..." 표시 후 서버가 외부에서 찾아서 저장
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
            container.appendChild(makeAnotherButton(container, data.query));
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

// 화면에 다시 들어왔을 때: 아직 찾는 중인 작업이 있으면 이어서 보여줌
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

document.getElementById("recommend-btn")?.addEventListener("click", async () => {
    const res = await fetch("/recipes/");
    const container = document.getElementById("recommend-results");
    container.innerHTML = "";

    if (!res.ok) {
        const err = await res.json();
        container.innerHTML = `<p class="hint">${err.detail}</p>`;
        return;
    }

    const matches = await res.json();
    // 알레르기 재료가 확실히 들어 있어서 추천에서 뺀 레시피 수 (내 정보 탭의 못 먹는 재료)
    const excluded = Number(res.headers.get("X-Avoid-Excluded") || 0);
    const excludedHtml = excluded
        ? `<p class="hint avoid-excluded">🚫 알레르기 재료가 든 레시피 ${excluded}개는 추천에서 뺐어요. <a href="/me#avoids">못 먹는 재료 보기</a></p>`
        : "";

    if (matches.length === 0) {
        container.innerHTML = `<p class="hint">추천할 만한 레시피가 없어요.</p>${excludedHtml}`;
        return;
    }

    // 레시피 이름/재료 이름은 escapeHtml로 (HTML이 섞여 있어도 안전하게)
    container.innerHTML = excludedHtml + matches.map((m) => {
        const missingHtml = m.missing_ingredients.length
            ? `<p class="missing">부족한 재료: ${escapeHtml(m.missing_ingredients.join(", "))}</p>`
            : `<p class="ok">모든 재료를 가지고 있어요!</p>`;
        return `
            <div class="recipe-item" data-recipe-id="${m.recipe.id}" onclick="showRecipeDetail(${m.recipe.id})">
                <h3>${escapeHtml(m.recipe.name)}</h3>
                <p>매칭: ${m.matched_count} / ${m.total_count}</p>
                ${missingHtml}
            </div>
        `;
    }).join("");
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

// ---------------------------------------------------------------------------
// 레시피 삭제: 그 레시피를 찾아온 사람 또는 관리자만
// ---------------------------------------------------------------------------
function canDeleteRecipe(recipe) {
    const user = currentUser();
    if (!user) return false;
    return Boolean(user.is_admin) || (recipe.created_by != null && recipe.created_by === user.id);
}

async function deleteRecipe(recipeId) {
    if (!confirm("이 레시피를 지울까요?\n다른 사람에게서도 사라져요.")) return;
    const msg = document.getElementById("recipe-delete-msg");
    try {
        const res = await fetch(`/recipes/${recipeId}`, { method: "DELETE" });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || `지우지 못했어요. (${res.status})`);
    } catch (err) {
        if (msg) msg.textContent = `⚠️ ${err.message}`;
        return;
    }
    closeRecipeModal();
    // 화면에 보이던 카드도 없앰 (검색 결과, 추천, 채팅 카드)
    document.querySelectorAll(`[data-recipe-id="${recipeId}"]`).forEach((el) => el.remove());
    try {
        if (localStorage.getItem(CONFIRMED_KEY) === String(recipeId)) localStorage.removeItem(CONFIRMED_KEY);
    } catch (err) {}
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
            ${recipe.summary ? `<p class="recipe-summary">${escapeHtml(recipe.summary)}</p>` : ""}
            <div data-avoid-detail="${recipe.id}"></div>
            ${renderSourceHtml(recipe)}
            <h3>필요한 재료</h3>
            <p class="modal-ingredients">${ingredientsHtml || "정보 없음"}</p>
            <h3>만드는 법</h3>
            <div class="step-list">${stepsHtml}</div>
            ${hasOtherConfirmed ? `<p class="hint" style="margin-top:16px;">이미 확정한 레시피가 있어요. 확정하면 새 레시피로 바뀌어요.</p>` : ""}
            <button class="confirm-btn" onclick="confirmRecipe(${recipe.id})">${isAlreadyConfirmed ? "이 레시피 보러가기 →" : "이 레시피 확정하기 →"}</button>
            ${canDeleteRecipe(recipe) ? `
                <button type="button" class="recipe-delete-btn" onclick="deleteRecipe(${recipe.id})">🗑 이 레시피 삭제</button>
                <p id="recipe-delete-msg" class="status-line status-fail"></p>` : ""}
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

// 저장된 형태의 레시피 카드 [{id, name, cuisine, summary, ingredientsText}]
function rcAddCards(recipes) {
    recipes.forEach((r) => {
        const card = document.createElement("div");
        card.className = "recipe-item rc-card";
        card.dataset.recipeId = r.id;
        card.addEventListener("click", () => showRecipeDetail(r.id));

        const title = document.createElement("h3");
        title.textContent = `${r.name}${r.cuisine ? ` (${r.cuisine})` : ""}`;
        card.appendChild(title);

        if (r.summary) {
            const summary = document.createElement("p");
            summary.className = "recipe-summary";
            summary.textContent = r.summary;
            card.appendChild(summary);
        }

        const ing = document.createElement("p");
        ing.textContent = `재료: ${r.ingredientsText || "정보 없음"}`;
        card.appendChild(ing);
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

// 채팅 작업이 끝날 때까지 "답을 찾는 중" 말풍선(+ 그만 찾기 버튼)을 보여주다가 결과로 바꿈
async function rcWaitJob(jobId) {
    const loading = rcAddBubble("bot", "💬 AI가 답을 찾는 중이에요");
    loading.classList.add("rc-loading");
    const stopBtn = makeStopButton(jobId);
    stopBtn.classList.add("rc-stop");
    loading.after(stopBtn); // 말풍선 글자가 바뀌어도 버튼은 그대로 남게 말풍선 밖에 둠
    rcScrollDown();

    const result = await RecipeJobs.wait(jobId, (data) => {
        // DB에 없는 요리라서 외부에서 찾는 단계로 넘어가면 문구를 바꿔줌
        if (data.stage === "searching" && data.reply) {
            loading.textContent = `${data.reply}\n🔍 다른 곳에서 레시피를 찾아보는 중이에요`;
            rcScrollDown();
        }
    });

    loading.remove();
    stopBtn.remove();
    if (result.cancelled && result.quiet) return; // 대화 지우기로 멈춤 -> 아무것도 남기지 않음
    ChatLog.addResult(result).forEach(rcRenderItem);
}

// 로그인 안 했으면 채팅 칸이 없음 -> 아래 채팅 코드는 건너뜀
document.getElementById("rc-form")?.addEventListener("submit", async (e) => {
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

// 대화 지우기: 대화에서 찾는 중이던 것도 같이 멈춤 (찾은 레시피가 저장되거나 지운 대화에 다시 나타나지 않게)
document.getElementById("rc-clear")?.addEventListener("click", async () => {
    const running = RecipeJobs.pending("chat");
    const question = running.length
        ? "AI와 나눈 대화를 지울까요? 대화에서 찾는 중인 레시피도 그만 찾아요."
        : "AI와 나눈 대화를 지울까요?";
    if (!confirm(question)) return;
    await Promise.all(running.map((job) => RecipeJobs.cancel(job.id, { quiet: true })));
    ChatLog.clear();
    rcRenderAll();
});

// 화면을 열면: 저장된 대화를 다시 그리고, 아직 답을 기다리는 질문이 있으면 이어서 기다림
if (rcLog) {
    rcRenderAll();
    RecipeJobs.pending("chat").forEach((job) => rcWaitJob(job.id));
}

resumePendingSearches();
openRecipeFromUrl();
