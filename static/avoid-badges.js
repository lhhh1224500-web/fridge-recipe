// 못 먹는 재료 표시 (모든 화면에서 불러옴)
// - 레시피 카드 (data-recipe-id가 있는 것): 제목 아래에 "🚫 새우" 같은 작은 표시
// - 레시피 상세 (data-avoid-detail="레시피번호" 자리): 경고 상자 + 참고용 안내
// - 판단은 서버(avoid.py)가 레시피 재료 목록으로 함 -> 화면은 결과만 그림
// - 카드가 나중에 생겨도(검색 결과, 채팅, 추천) 화면 변화를 지켜보다가 자동으로 붙임
const AvoidBadges = (() => {
    if (!window.APP_USER) return { refresh() {} }; // 로그인 안 했으면 등록한 재료가 없음

    const cache = new Map(); // 레시피 번호 -> 걸린 재료 목록
    let hasAvoids = null;    // 하나라도 등록했는지 (모르면 null)
    let disclaimer = "";
    let timer = null;
    let busy = false;

    const levelText = { allergy: "알레르기", dislike: "안 좋아함" };

    function unique(list) {
        return [...new Set(list)];
    }

    // 카드용 작은 표시 한 줄
    function makeBadges(hits) {
        const row = document.createElement("div");
        row.className = "avoid-badges";
        const groups = [
            ["is-allergy", "🚫", hits.filter((h) => h.level === "allergy" && h.certain)],
            ["is-maybe", "⚠️", hits.filter((h) => h.level === "allergy" && !h.certain)],
            ["is-dislike", "🙅", hits.filter((h) => h.level === "dislike")],
        ];
        groups.forEach(([cls, icon, list]) => {
            const names = unique(list.map((h) => h.ingredient));
            if (!names.length) return;
            const badge = document.createElement("span");
            badge.className = `avoid-badge ${cls}`;
            badge.textContent = `${icon} ${names.join(", ")}${cls === "is-maybe" ? " 확인" : ""}`;
            row.appendChild(badge);
        });
        return row;
    }

    // 상세 화면용 경고 상자
    function makeAlert(hits) {
        const box = document.createElement("div");
        const sure = hits.filter((h) => h.level === "allergy" && h.certain);
        const maybe = hits.filter((h) => h.level === "allergy" && !h.certain);
        const dislike = hits.filter((h) => h.level === "dislike");
        box.className = `avoid-alert ${sure.length ? "is-allergy" : maybe.length ? "is-maybe" : dislike.length ? "is-dislike" : "is-clear"}`;

        function line(text, cls) {
            const p = document.createElement("p");
            if (cls) p.className = cls;
            p.textContent = text;
            box.appendChild(p);
        }
        // "칵테일새우(새우·갑각류)" 처럼 레시피 재료 이름 + 내가 등록한 이름 (같은 재료는 한 번만)
        function describe(list) {
            const byIngredient = new Map();
            list.forEach((h) => {
                if (!byIngredient.has(h.ingredient)) byIngredient.set(h.ingredient, []);
                const terms = byIngredient.get(h.ingredient);
                if (h.term !== h.ingredient && !terms.includes(h.term)) terms.push(h.term);
            });
            return [...byIngredient]
                .map(([name, terms]) => (terms.length ? `${name}(${terms.join("·")})` : name))
                .join(", ");
        }

        if (sure.length) line(`🚫 알레르기 재료가 들어 있어요: ${describe(sure)}`, "avoid-alert-title");
        if (maybe.length) line(`⚠️ 알레르기 성분이 들어 있을 수 있어요: ${describe(maybe)}. 제품 성분표를 확인해 주세요.`);
        if (dislike.length) line(`🙅 안 좋아하는 재료: ${describe(dislike)}`);
        if (!hits.length) line("✅ 내가 등록한 못 먹는 재료는 재료 목록에 없어요.");
        line(disclaimer, "avoid-alert-note");
        return box;
    }

    function apply() {
        document.querySelectorAll("[data-recipe-id]:not([data-avoid-done])").forEach((card) => {
            const hits = cache.get(Number(card.dataset.recipeId));
            if (hits === undefined) return;
            card.dataset.avoidDone = "1";
            if (!hits.length) return;
            const title = card.querySelector("h3");
            const badges = makeBadges(hits);
            if (title) title.after(badges);
            else card.prepend(badges);
        });
        document.querySelectorAll("[data-avoid-detail]:not([data-avoid-done])").forEach((slot) => {
            const hits = cache.get(Number(slot.dataset.avoidDetail));
            if (hits === undefined) return;
            slot.dataset.avoidDone = "1";
            slot.innerHTML = "";
            if (hasAvoids) {
                slot.appendChild(makeAlert(hits));
            } else {
                // 아직 하나도 등록 안 함 -> 기능이 있다는 것만 살짝 알려줌
                const p = document.createElement("p");
                p.className = "avoid-setup-hint";
                p.innerHTML = '못 먹는 재료를 <a href="/me#avoids">내 정보</a>에 등록하면 여기서 알려 드려요.';
                slot.appendChild(p);
            }
        });
    }

    async function refresh() {
        if (busy) return;
        const ids = new Set();
        document.querySelectorAll("[data-recipe-id]:not([data-avoid-done]), [data-avoid-detail]:not([data-avoid-done])")
            .forEach((el) => {
                const id = Number(el.dataset.recipeId || el.dataset.avoidDetail);
                if (id > 0 && !cache.has(id)) ids.add(id);
            });
        if (ids.size === 0) {
            apply();
            return;
        }
        if (hasAvoids === false) {
            ids.forEach((id) => cache.set(id, [])); // 등록한 게 없으면 서버에 물을 필요 없음
            apply();
            return;
        }
        busy = true;
        try {
            const res = await fetch("/me/avoid-check", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ recipe_ids: [...ids].slice(0, 100) }),
            });
            if (!res.ok) return; // 로그인이 풀렸거나 잠깐 오류 -> 표시 없이 둠
            const data = await res.json();
            hasAvoids = data.has_avoids;
            disclaimer = data.disclaimer;
            Object.entries(data.hits).forEach(([id, hits]) => cache.set(Number(id), hits));
            ids.forEach((id) => { if (!cache.has(id)) cache.set(id, []); });
        } catch (err) {
            // 서버에 못 물으면 표시만 안 함 (레시피는 그대로 볼 수 있음)
        } finally {
            busy = false;
        }
        apply();
        schedule(); // 기다리는 동안 새로 생긴 카드
    }

    function schedule() {
        clearTimeout(timer);
        timer = setTimeout(refresh, 120);
    }

    document.addEventListener("DOMContentLoaded", () => {
        schedule();
        new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true });
    });

    return { refresh: schedule };
})();
