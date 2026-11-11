// 서버가 뒤에서 처리하는 작업 관리 (모든 화면에서 불러옴)
// - 작업 종류: "search" 레시피 이름으로 외부 찾기 / "chat" AI 채팅 질문
// - 브라우저는 작업 번호만 기억해 둠(localStorage). 어느 화면에 있든 2초마다 진행 상황을 물어봄
// - 진행 중이면 위쪽에 "🔍 찾는 중" 표시(+ 그만 버튼), 끝나면 알림
// - '그만 찾기'를 누르면 서버 작업을 멈춤 -> 찾은 레시피를 저장하지 않음 (RecipeJobs.cancel)
// - 레시피 화면처럼 결과를 직접 보여주는 곳은 RecipeJobs.wait(작업번호)로 결과를 받음
// - AI 채팅 내용(ChatLog)도 여기서 저장 -> 다른 화면에 있을 때 답이 와도 대화에 남음

// ---------------------------------------------------------------------------
// 브라우저 저장소 (막혀 있는 환경에서도 에러 없이 동작하게)
// ---------------------------------------------------------------------------
function readStore(key, fallback) {
    try {
        const value = JSON.parse(localStorage.getItem(key));
        return value === null || value === undefined ? fallback : value;
    } catch (err) {
        return fallback;
    }
}

function writeStore(key, value) {
    try {
        localStorage.setItem(key, JSON.stringify(value));
    } catch (err) {
        // 저장이 안 되는 환경이면 화면을 옮길 때 이어서 볼 수만 없음 (서버는 계속 처리함)
    }
}

// ---------------------------------------------------------------------------
// AI 채팅 기록
// 항목: {type: "bubble", role: "user"|"bot", text} / {type: "cards", recipes: [{id, name, cuisine, summary, ingredientsText}]}
// ---------------------------------------------------------------------------
const ChatLog = (() => {
    const KEY = "recipeChatLog";
    const MAX_ITEMS = 60;

    function load() {
        const items = readStore(KEY, []);
        return Array.isArray(items) ? items : [];
    }

    function add(...items) {
        writeStore(KEY, load().concat(items).slice(-MAX_ITEMS));
    }

    function clear() {
        writeStore(KEY, []);
    }

    // 서버에 같이 보낼 이전 대화 [{role: "user"|"assistant", content}]
    function history() {
        return load()
            .filter((i) => i.type === "bubble" && i.text)
            .map((i) => ({ role: i.role === "user" ? "user" : "assistant", content: i.text }));
    }

    function ingredientsText(recipe) {
        return (recipe.ingredients || [])
            .map((i) => {
                const measure = [i.amount, i.unit].filter(Boolean).join(" ");
                return `${i.ingredient.name}${measure ? ` ${measure}` : ""}`;
            })
            .join(", ");
    }

    // 채팅 작업 결과 -> 대화 항목들
    function resultItems(result) {
        if (result.cancelled) return [{ type: "bubble", role: "bot", text: `⏹ ${result.message || "찾기를 멈췄어요."}` }];
        const items = [];
        if (result.reply) items.push({ type: "bubble", role: "bot", text: result.reply });
        if (result.missing_dish && result.message) {
            items.push({ type: "bubble", role: "bot", text: `${result.found ? "✅" : "❌"} ${result.message}` });
        } else if (!result.reply && result.message) {
            items.push({ type: "bubble", role: "bot", text: `⚠️ ${result.message}` }); // 오류
        }
        if (result.recipes && result.recipes.length) {
            items.push({
                type: "cards",
                recipes: result.recipes.map((r) => ({
                    id: r.id,
                    name: r.name,
                    cuisine: r.cuisine,
                    summary: r.summary || null, // 한 줄 소개 (같은 이름의 레시피 구분용)
                    ingredientsText: ingredientsText(r),
                })),
            });
        }
        return items;
    }

    function addResult(result) {
        const items = resultItems(result);
        add(...items);
        return items;
    }

    return { load, add, clear, history, addResult };
})();

// ---------------------------------------------------------------------------
// 작업 관리
// ---------------------------------------------------------------------------
const RecipeJobs = (() => {
    const STORAGE_KEY = "recipeJobs";
    const POLL_MS = 2000;
    const MAX_AGE_MS = 15 * 60 * 1000; // 15분 넘게 안 끝난 작업은 포기

    const waiters = {}; // 작업번호 -> [{resolve, onUpdate}]
    let timer = null;

    // ---------- 브라우저에 작업 목록 저장 ----------
    function load() {
        const jobs = readStore(STORAGE_KEY, []);
        return Array.isArray(jobs) ? jobs : [];
    }

    function save(jobs) {
        writeStore(STORAGE_KEY, jobs);
    }

    function remember(job) {
        const jobs = load().filter((j) => j.id !== job.job_id);
        jobs.push({ id: job.job_id, kind: job.kind || "search", query: job.query, startedAt: Date.now() });
        save(jobs);
    }

    function forget(jobId) {
        save(load().filter((j) => j.id !== jobId));
    }

    // 서버가 요리 이름을 알아내면 위쪽 표시를 그 이름으로 바꿈
    function updateQuery(jobId, query) {
        const jobs = load();
        const job = jobs.find((j) => j.id === jobId);
        if (job && query && job.query !== query) {
            job.query = query;
            save(jobs);
            renderRunning();
        }
    }

    // ---------- 화면 표시 (찾는 중 표시 + 결과 알림) ----------
    // afterEl을 주면 그 바로 뒤에, 없으면 화면 맨 끝에 붙임
    function ensureBox(id, className, afterEl) {
        let el = document.getElementById(id);
        if (!el) {
            el = document.createElement("div");
            el.id = id;
            el.className = className;
            if (afterEl) afterEl.after(el);
            else document.body.appendChild(el);
        }
        return el;
    }

    // 위쪽 줄: 작업마다 "🔍 '김치찌개' 찾는 중 [그만]" (다른 화면에서도 멈출 수 있게)
    function renderRunning() {
        if (!document.body) return;
        const jobs = load();
        const bar = ensureBox("job-running-bar", "job-running-bar", document.querySelector(".topbar"));
        bar.innerHTML = "";
        if (jobs.length === 0) {
            bar.hidden = true;
            return;
        }
        bar.hidden = false;
        jobs.forEach((job) => {
            const row = document.createElement("div");
            row.className = "job-running-row";

            const text = document.createElement("span");
            text.className = "job-running-text";
            text.textContent = `🔍 '${job.query}' 찾는 중`; // textContent: 검색어에 HTML이 섞여도 안전
            row.appendChild(text);

            const stop = document.createElement("button");
            stop.type = "button";
            stop.className = "job-stop-btn";
            stop.textContent = "그만";
            stop.setAttribute("aria-label", `'${job.query}' 찾기 그만하기`);
            stop.addEventListener("click", () => {
                stop.disabled = true;
                cancel(job.id);
            });
            row.appendChild(stop);
            bar.appendChild(row);
        });
    }

    function toastText(result) {
        const isChat = result.kind === "chat";
        if (isChat && !result.missing_dish) {
            // 조건으로 찾는 질문 ("채소 안 들어간 요리") -> AI 답변 도착
            return result.reply ? `💬 AI 답변이 도착했어요: ${result.reply}` : `⚠️ ${result.message || "AI 답변을 받지 못했어요."}`;
        }
        const name = result.missing_dish || result.query;
        return result.found
            ? `✅ '${name}' 레시피를 찾았어요!`
            : `❌ ${result.message || `'${name}' 레시피를 찾을 수 없어요.`}`;
    }

    function toastLink(result) {
        if (result.recipes && result.recipes.length === 1) return `/recipes-page?recipe=${result.recipes[0].id}`;
        if (result.kind === "chat") return "/recipes-page"; // 대화에 결과가 남아 있음
        return null;
    }

    function showToast(result) {
        const area = ensureBox("job-toasts", "job-toasts");
        const toast = document.createElement("div");
        const ok = result.found || (result.kind === "chat" && !result.missing_dish && result.reply);
        toast.className = `job-toast ${ok ? "is-ok" : "is-fail"}`;

        const text = document.createElement("span");
        text.textContent = toastText(result);
        toast.appendChild(text);

        const href = toastLink(result);
        if (href) {
            const link = document.createElement("a");
            link.href = href;
            link.className = "job-toast-link";
            link.textContent = "보기";
            toast.appendChild(link);
        }

        const close = document.createElement("button");
        close.type = "button";
        close.className = "job-toast-close";
        close.setAttribute("aria-label", "알림 닫기");
        close.textContent = "×";
        close.addEventListener("click", () => toast.remove());
        toast.appendChild(close);

        area.appendChild(toast);
        setTimeout(() => toast.remove(), 15000);
    }

    // ---------- 작업이 끝났을 때 ----------
    function finish(job, result) {
        result = { kind: job.kind, query: job.query, ...result };
        forget(job.id);
        renderRunning();
        const list = waiters[job.id] || [];
        delete waiters[job.id];
        if (list.length) {
            list.forEach((w) => w.resolve(result)); // 이 화면이 직접 결과를 보여줌
            return;
        }
        // 직접 멈춘 거라 알림은 띄우지 않음. 채팅이면 대화에만 한 줄 남김 (대화 지우기로 멈춘 건 안 남김)
        if (result.cancelled) {
            if (job.kind === "chat" && !result.quiet) ChatLog.addResult(result);
            return;
        }
        // 다른 화면에 있을 때: 채팅이면 대화 기록에 남겨 두고, 알림으로 알려줌
        if (job.kind === "chat") ChatLog.addResult(result);
        showToast(result);
    }

    async function pollOnce() {
        const jobs = load();
        for (const job of jobs) {
            if (Date.now() - job.startedAt > MAX_AGE_MS) {
                finish(job, { found: false, message: `'${job.query}' 처리가 너무 오래 걸려서 멈췄어요.` });
                continue;
            }
            try {
                const res = await fetch(`/recipes/fetch-jobs/${job.id}`);
                if (res.status === 404) {
                    finish(job, {
                        found: false,
                        message: `서버가 다시 시작돼서 '${job.query}' 처리가 중단됐어요. 다시 시도해 주세요.`,
                    });
                    continue;
                }
                if (!res.ok) continue; // 잠깐 오류면 다음에 다시 물어봄
                const data = await res.json();
                if (data.status === "done") {
                    finish(job, data);
                } else if (data.status === "cancelled") {
                    // 다른 탭/화면에서 멈춘 경우
                    finish(job, { ...data, cancelled: true, message: data.message || `'${job.query}' 찾기를 멈췄어요.` });
                } else {
                    updateQuery(job.id, data.query);
                    (waiters[job.id] || []).forEach((w) => w.onUpdate && w.onUpdate(data));
                }
            } catch (err) {
                // 서버가 잠깐 안 될 때 (재시작 중 등) -> 다음에 다시 물어봄
            }
        }
        if (load().length === 0) stopPolling();
    }

    function startPolling() {
        renderRunning();
        if (!timer) timer = setInterval(pollOnce, POLL_MS);
    }

    function stopPolling() {
        clearInterval(timer);
        timer = null;
    }

    async function startJob(url, options, failMessage) {
        const res = await fetch(url, options);
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || `${failMessage} (${res.status})`);
        if (data.status !== "done") {
            remember(data);
            startPolling();
        }
        return data;
    }

    // ---------- 다른 스크립트에서 쓰는 함수 ----------
    // 레시피 이름으로 외부 찾기 시작 (이미 DB에 있었으면 바로 status "done")
    // another=true: 이미 저장된 레시피 말고 다른 레시피를 찾음
    function start(query, another = false) {
        const url = `/recipes/fetch-jobs?q=${encodeURIComponent(query)}${another ? "&another=true" : ""}`;
        return startJob(url, { method: "POST" }, "레시피 찾기를 시작하지 못했어요.");
    }

    // AI 채팅 질문 시작
    function startChat(message, history) {
        return startJob(
            "/recipe-chat/jobs",
            {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ message, history }),
            },
            "AI에게 질문을 보내지 못했어요."
        );
    }

    // '그만 찾기': 서버 작업을 멈추고, 기다리던 화면에는 {cancelled: true} 결과를 돌려줌
    // quiet=true: 대화 지우기처럼 멈췄다는 말도 남기지 않을 때
    // 멈추기 직전에 이미 다 찾았으면 서버가 그 결과(status "done")를 줌 -> 평소처럼 결과를 보여줌
    async function cancel(jobId, { quiet = false } = {}) {
        const job = load().find((j) => j.id === jobId) || { id: jobId, kind: "search", query: "" };
        let data = null;
        try {
            const res = await fetch(`/recipes/fetch-jobs/${jobId}/cancel`, { method: "POST" });
            if (res.ok) data = await res.json();
        } catch (err) {
            // 서버에 못 알려도 이 화면에서는 더 기다리지 않음
        }
        if (data && data.status === "done") {
            finish(job, data);
            return;
        }
        finish(job, {
            ...(data || {}),
            cancelled: true,
            quiet,
            found: false,
            message: (data && data.message) || `'${job.query}' 찾기를 멈췄어요.`,
        });
    }

    // 작업이 끝나면 결과를 돌려줌. onUpdate: 진행 중 바뀔 때마다 불림 (예: 채팅이 외부 찾기 단계로 넘어감)
    function wait(jobId, onUpdate) {
        return new Promise((resolve) => {
            (waiters[jobId] = waiters[jobId] || []).push({ resolve, onUpdate });
            startPolling();
        });
    }

    // 아직 끝나지 않은 작업 목록 [{id, kind, query, startedAt}]
    function pending(kind) {
        return load().filter((j) => !kind || (j.kind || "search") === kind);
    }

    // 화면이 열리면: 진행 중인 작업이 있으면 진행 상황 확인 시작
    document.addEventListener("DOMContentLoaded", () => {
        if (load().length) startPolling();
    });

    return { start, startChat, wait, cancel, pending, notify: showToast };
})();
