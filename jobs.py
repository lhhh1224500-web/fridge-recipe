"""
오래 걸리는 일(외부 레시피 찾기, AI 채팅)을 서버가 뒤에서 처리하는 '작업' 보관함.
화면은 작업 번호만 들고 있다가 진행 상황을 물어봄 -> 다른 화면으로 가도 일이 끊기지 않음.

작업 목록은 서버 메모리에 있어서, 서버를 껐다 켜면(코드 저장으로 자동 재시작 포함) 진행 중이던 작업은 사라짐.

작업 상태: "running" 진행 중 / "done" 끝남 / "cancelled" 사용자가 '그만 찾기'로 멈춤
멈춘 작업은 하던 일(웹 검색 등)이 끝나도 결과를 버림 -> 레시피를 저장하지 않음
"""
import time
import uuid
import logging
import threading

from fastapi import HTTPException

logger = logging.getLogger(__name__)

KEEP_SECONDS = 60 * 60  # 끝난 작업은 1시간 뒤 정리

_jobs: dict[str, dict] = {}
_lock = threading.Lock()


def _cleanup(now: float):
    old = [j for j, v in _jobs.items() if v.get("finished_at") and now - v["finished_at"] > KEEP_SECONDS]
    for jid in old:
        del _jobs[jid]


def create(kind: str, query: str, dedupe: bool = False, **fields) -> tuple[dict, bool]:
    """
    새 작업을 만듦. 반환: (작업 정보 복사본, 새로 만들었는지)
    dedupe=True 면 '같은 사람'이 같은 종류/같은 검색어로 찾는 중인 작업이 있을 때 그걸 돌려줌 (중복으로 찾지 않게)
    (다른 사람 작업은 같이 쓰지 않음 -> 한 사람이 '그만 찾기'를 눌러도 다른 사람 찾기는 계속됨)
    fields에 user_id를 넣어 두면 그 사람만 작업을 멈출 수 있음
    """
    now = time.time()
    with _lock:
        _cleanup(now)
        if dedupe:
            for job in _jobs.values():
                if (job["kind"] == kind and job["status"] == "running" and job["query"] == query
                        and job.get("user_id") == fields.get("user_id")):
                    return dict(job), False
        job = {"id": uuid.uuid4().hex[:12], "kind": kind, "query": query,
               "status": "running", "started_at": now, **fields}
        _jobs[job["id"]] = job
        return dict(job), True


def update(job_id: str, **fields):
    """진행 중에 바뀐 내용을 적어 둠 (예: AI 답변이 나와서 이제 외부 검색 단계)"""
    with _lock:
        if job_id in _jobs:
            _jobs[job_id].update(fields)


def get(job_id: str) -> dict | None:
    with _lock:
        return dict(_jobs[job_id]) if job_id in _jobs else None


def cancel(job_id: str) -> dict | None:
    """
    진행 중인 작업을 멈춤. 반환: 작업 정보 복사본 (없으면 None)
    이미 끝난 작업은 그대로 둠 (멈추기 직전에 다 찾았을 수 있음 -> 그 결과를 돌려줌)
    """
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return None
        if job["status"] == "running":
            job.update(status="cancelled", found=False, finished_at=time.time(),
                       message=f"'{job['query']}' 찾기를 멈췄어요.")
        return dict(job)


def is_cancelled(job_id: str) -> bool:
    """작업 중간중간 확인해서, 멈췄으면 더 진행하지 않음"""
    with _lock:
        job = _jobs.get(job_id)
        return bool(job) and job["status"] == "cancelled"


def run_in_background(job_id: str, work):
    """
    work()를 별도 스레드에서 실행하고, 돌려준 dict를 작업 결과로 저장.
    work() 안에서 에러가 나도 작업은 '끝남(실패)'으로 정리됨.
    그 사이 멈춘 작업이면 결과를 버림.
    """
    def runner():
        try:
            result = work() or {}
        except HTTPException as e:
            result = {"found": False, "message": str(e.detail)}
        except Exception as e:
            logger.exception(f"작업 실패 ({job_id})")
            result = {"found": False, "message": f"처리 중 오류가 났어요: {e}"}
        with _lock:
            job = _jobs.get(job_id)
            if job is not None and job["status"] == "running":
                job.update(result, status="done", finished_at=time.time())

    threading.Thread(target=runner, daemon=True).start()
