"""信息源分页恢复与交接班接口。

路径以 /api/source/recovery/*（查询轮次、瀑布流、故障注入）和
/api/source/handover/*（快照、接班收据、续读、交接清单、覆盖核对）为主，
同时提供少量同义路径，方便不同调用方按“查询号/续读/交接”的自然命名接入。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

from app.services.source_recovery import PageReadError, source_recovery

router = APIRouter(prefix="/api/source", tags=["信息源分页恢复与交接"])


def _raise(exc: PageReadError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=exc.to_detail()) from exc


# ---------------------------------------------------------------- 查询轮次
@router.post("/recovery/queries")
@router.post("/recovery/query")
@router.post("/recovery/rounds")
@router.post("/queries")
@router.post("/query-rounds")
def create_query(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """建立（或按原查询号复用）一个可恢复的分页查询轮次。"""
    try:
        return source_recovery.create_query(payload)
    except PageReadError as exc:
        _raise(exc)


@router.get("/recovery/queries/{qid}")
@router.get("/recovery/query/{qid}")
@router.get("/recovery/rounds/{qid}")
@router.get("/queries/{qid}")
@router.get("/query-rounds/{qid}")
def get_query(qid: str) -> dict[str, Any]:
    data = source_recovery.get_query(qid)
    if data is None:
        raise HTTPException(status_code=404, detail={"ok": False, "code": "QUERY_NOT_FOUND", "message": f"查询号 {qid} 不存在"})
    return data


@router.get("/recovery/queries/{qid}/pages/{page}")
@router.get("/recovery/query/{qid}/page/{page}")
@router.get("/queries/{qid}/pages/{page}")
def read_page_get(qid: str, page: int) -> dict[str, Any]:
    """读取轮次中的某一页；失败时返回与故障一致的 503 结构化错误，可原样重试。"""
    try:
        return source_recovery.read_page(qid, page)
    except PageReadError as exc:
        _raise(exc)


@router.post("/recovery/queries/{qid}/pages/{page}")
@router.post("/recovery/query/{qid}/page/{page}")
@router.post("/queries/{qid}/pages/{page}")
def read_page_post(qid: str, page: int, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """以 POST 方式重试/读取某一页（请求体可携带 {force: true} 等扩展）。"""
    try:
        return source_recovery.read_page(qid, page)
    except PageReadError as exc:
        _raise(exc)


@router.get("/recovery/queries/{qid}/trace")
@router.get("/recovery/queries/{qid}/waterfall")
@router.get("/recovery/query/{qid}/trace")
@router.get("/queries/{qid}/trace")
def query_trace(qid: str) -> dict[str, Any]:
    try:
        return source_recovery.trace(qid)
    except PageReadError as exc:
        _raise(exc)


@router.get("/recovery/queries/{qid}/resume")
@router.post("/recovery/queries/{qid}/resume")
@router.get("/queries/{qid}/resume")
def resume_round(qid: str) -> dict[str, Any]:
    """从该轮第一个未成功页（失败/待读）接着取，始终使用原查询号。"""
    round_data = source_recovery.get_query(qid)
    if round_data is None:
        raise HTTPException(status_code=404, detail={"ok": False, "code": "QUERY_NOT_FOUND", "message": f"查询号 {qid} 不存在"})
    target = next(
        (page["page"] for page in round_data.get("pages_state", []) if page["status"] in ("failed", "pending", "missing")),
        None,
    )
    if target is None:
        return {"ok": True, "query_id": qid, "resumed_page": None, "message": "该轮所有页均已成功读取", "round": round_data}
    try:
        result = source_recovery.read_page(qid, target)
    except PageReadError as exc:
        _raise(exc)
    result["resumed_page"] = target
    return result


# ---------------------------------------------------------------- 故障注入
@router.post("/recovery/faults")
@router.post("/recovery/fault")
@router.post("/recovery/inject-failure")
def arm_fault(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """登记一次按页触发的临时故障（默认第 2 页、503、只触发一次）。"""
    return source_recovery.arm_fault(payload)


@router.get("/recovery/faults")
def list_faults() -> dict[str, Any]:
    return {"items": source_recovery.list_faults()}


@router.delete("/recovery/faults")
def clear_faults(
    query_id: str | None = Query(default=None),
    fault_id: str | None = Query(default=None),
) -> dict[str, Any]:
    return source_recovery.clear_faults(query_id=query_id, fault_id=fault_id)


# ---------------------------------------------------------------- 场景数据
@router.post("/recovery/scenario/sources")
def scenario_sources(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """生成确定性的 401 条信息源演练数据（测试与联调用，不影响其他模块）。"""
    return source_recovery.ensure_scenario_sources(payload)


# ---------------------------------------------------------------- 旧快照
@router.post("/handover/snapshots")
@router.post("/handover/snapshot")
def publish_snapshot(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """登记上一班的原排序快照及其首批可核验编号范围。"""
    try:
        return source_recovery.publish_snapshot(payload)
    except PageReadError as exc:
        _raise(exc)


@router.get("/handover/snapshots")
def list_snapshots(query_id: str | None = Query(default=None)) -> dict[str, Any]:
    return {"items": source_recovery.list_snapshots(query_id)}


@router.get("/handover/snapshots/{snapshot_id}")
def get_snapshot(snapshot_id: str) -> dict[str, Any]:
    for snap in source_recovery.list_snapshots():
        if snap["snapshot_id"] == snapshot_id:
            return snap
    raise HTTPException(status_code=404, detail={"ok": False, "code": "SNAPSHOT_NOT_FOUND", "message": f"快照 {snapshot_id} 不存在"})


# ---------------------------------------------------------------- 接班收据
@router.post("/handover/receipts")
@router.post("/handover/receipt")
def register_receipt(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """登记独立接班端实际签过的编号集合（接班收据）。"""
    try:
        return source_recovery.register_receipt(payload)
    except PageReadError as exc:
        _raise(exc)


@router.post("/handover/sign")
def sign_sources(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """接班人带着跨页点选的来源办理签核：把所选编号写入接班收据。"""
    payload = dict(payload)
    payload.setdefault("kind", "handover_receipt")
    try:
        return source_recovery.register_receipt(payload)
    except PageReadError as exc:
        _raise(exc)


@router.get("/handover/receipts")
def list_receipts(query_id: str | None = Query(default=None)) -> dict[str, Any]:
    return {"items": source_recovery.list_receipts(query_id)}


@router.get("/handover/receipts/{receipt_id}")
def get_receipt(receipt_id: str) -> dict[str, Any]:
    for rcpt in source_recovery.list_receipts():
        if rcpt["receipt_id"] == receipt_id:
            return rcpt
    raise HTTPException(status_code=404, detail={"ok": False, "code": "RECEIPT_NOT_FOUND", "message": f"收据 {receipt_id} 不存在"})


# ---------------------------------------------------------------- 凭工件续读
@router.post("/handover/continue")
@router.post("/handover/resume")
@router.post("/recovery/continue")
@router.post("/recovery/resume")
def continue_handover(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """凭先上线的旧快照或接班收据，在原查询号下续出至少一段新的有效编号。"""
    try:
        return source_recovery.continue_from_artifact(payload)
    except PageReadError as exc:
        _raise(exc)


@router.post("/handover/queries/{qid}/continue")
@router.post("/queries/{qid}/continue")
def continue_query(qid: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    payload = dict(payload)
    payload["query_id"] = qid
    try:
        return source_recovery.continue_from_artifact(payload)
    except PageReadError as exc:
        _raise(exc)


# ---------------------------------------------------------------- 交接清单
@router.post("/handover/checklist/sync")
@router.post("/handover/checklists/sync")
@router.post("/handover/checklist")
def sync_checklist(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """把该轮确实取到的编号同步进交接清单；坏页不产生编号，也不会被判成查无来源。"""
    try:
        return source_recovery.sync_checklist(payload)
    except PageReadError as exc:
        _raise(exc)


@router.get("/handover/checklist/{qid}")
@router.get("/handover/checklists/{qid}")
def get_checklist(qid: str) -> dict[str, Any]:
    return source_recovery.get_checklist(qid)


# ---------------------------------------------------------------- 覆盖核对
@router.get("/handover/reconcile")
@router.get("/handover/reconciliation")
@router.get("/handover/coverage")
def reconcile(query_id: str = Query(..., alias="query_id")) -> dict[str, Any]:
    """核对全部编号覆盖、接班签过集合与跨页移动项的补上方归属。"""
    try:
        return source_recovery.reconcile(query_id)
    except PageReadError as exc:
        _raise(exc)
