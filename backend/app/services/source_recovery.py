"""信息源分页读取中断后的恢复与交接班核对领域服务。

设计要点（对应值班场景的硬性约定）：

1. 每次查询生成一个“查询号”（query_id），查询条件与每页大小在该轮内固定，
   并冻结该轮的有序编号清单（原排序快照）。翻页/重试都携带同一查询号，
   失败页可以原样重试，绝不重新下载第一页。
2. 每页的每次读取都写入瀑布流 trace 与下载计数；503 故障由故障注册表
   （或测试钩子）按页注入，失败只记录该页失败，已成功页的编号始终保留。
3. 旧排序快照（snapshot）与接班收据（receipt）是可独立上线的工件：
   任一端带有可核验范围时，都能凭原查询号续出至少一段新的有效编号，
   不需要新开全表，也不需要等待另一端。
4. 交接清单同步只纳入“该轮确实取到”的编号（成功页 / 续读段 / 工件可核验集），
   坏页不会被当成“查无来源”，未恢复的编号不计入已核条数。
5. 核对接口汇总 401 个编号的覆盖、接班端实际签过的集合，以及跨页移动项
   由哪条记录补上（filled_by + 证据链），归属可从记录确定。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from typing import Any

from app.services.source import SourceService
from app.store import store

SOURCE_MODULE = "source"
DEFAULT_SIZE = 200
MAX_SEGMENT = 1000

source_service = SourceService()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


def checksum(ids: list[int]) -> str:
    return hashlib.sha256(json.dumps(ids, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


class PageReadError(Exception):
    """页面读取失败；status_code 会原样作为 HTTP 状态返回（如 503）。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        query_id: str | None = None,
        page: int | None = None,
        retryable: bool = True,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.query_id = query_id
        self.page = page
        self.retryable = retryable
        self.extra = extra or {}

    def to_detail(self) -> dict[str, Any]:
        detail = {
            "ok": False,
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.query_id is not None:
            detail["query_id"] = self.query_id
        if self.page is not None:
            detail["page"] = self.page
        detail.update(self.extra)
        return detail


class RecoveryRepository:
    """恢复工件的 SQLite 持久化（与主数据同一个库文件，可用环境变量隔离）。"""

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = str(path or os.environ.get("SOURCE_RECOVERY_DB") or store.path)
        with closing(self.connect()) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS source_recovery_state ("
                "kind TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL, "
                "updated_at TEXT NOT NULL, PRIMARY KEY (kind, key))"
            )
            db.commit()

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def put(self, kind: str, key: str, payload: dict[str, Any]) -> None:
        payload = dict(payload)
        payload.setdefault("updated_at", now_iso())
        encoded = json.dumps(payload, ensure_ascii=False)
        with closing(self.connect()) as db:
            db.execute(
                "INSERT INTO source_recovery_state(kind,key,payload,updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(kind,key) DO UPDATE SET "
                "payload=excluded.payload, updated_at=excluded.updated_at",
                (kind, key, encoded, payload["updated_at"]),
            )
            db.commit()

    def get(self, kind: str, key: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT payload FROM source_recovery_state WHERE kind=? AND key=?",
                (kind, key),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def list(self, kind: str) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT payload FROM source_recovery_state WHERE kind=? ORDER BY updated_at",
                (kind,),
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def delete(self, kind: str, key: str) -> None:
        with closing(self.connect()) as db:
            db.execute("DELETE FROM source_recovery_state WHERE kind=? AND key=?", (kind, key))
            db.commit()

    def clear(self, kind: str | None = None) -> None:
        with closing(self.connect()) as db:
            if kind:
                db.execute("DELETE FROM source_recovery_state WHERE kind=?", (kind,))
            else:
                db.execute("DELETE FROM source_recovery_state")
            db.commit()


def normalize_conditions(raw: dict[str, Any] | None) -> dict[str, Any]:
    """把请求里的查询条件归一化为 {keyword, status, filters}。

    既支持 {"conditions": {"源名称": "x"}}，也支持把业务字段直接放在顶层，
    还兼容 {"filters": {...}} 与 {"keyword": ..., "status": ...}。
    """
    raw = raw or {}
    nested: dict[str, Any] = {}
    for container_key in ("conditions", "query", "params", "filters"):
        container = raw.get(container_key)
        if isinstance(container, dict):
            nested.update(container)
    merged = dict(raw)
    merged.update(nested)

    filters: dict[str, str] = {}
    for field in SourceService.LIST_FIELDS:
        value = merged.get(field)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            filters[field] = text
    keyword = merged.get("keyword") or merged.get("关键词") or merged.get("q")
    status = merged.get("status") or merged.get("状态")
    return {
        "keyword": str(keyword).strip() if keyword is not None and str(keyword).strip() else None,
        "status": str(status).strip() if status is not None and str(status).strip() else None,
        "filters": filters,
    }


def scope_rows(conditions: dict[str, Any]) -> list[dict[str, Any]]:
    """按原查询条件取当前规范排序下的全部来源行（保持 store 中的顺序）。"""
    items, _total = source_service.list_entries(
        filters=conditions.get("filters") or {},
        keyword=conditions.get("keyword"),
        status=conditions.get("status"),
        page=1,
        size=1_000_000,
    )
    return items


def round_fetched_ids(round_data: dict[str, Any]) -> list[int]:
    """按页序拼接所有成功页的编号（冻结分片彼此不相交，重试不产生重复）。"""
    ids: list[int] = []
    for page_no in sorted(round_data.get("pages", {}), key=lambda x: int(x)):
        page = round_data["pages"][page_no]
        if page.get("status") == "ok":
            ids.extend(int(i) for i in page.get("ids", []))
    for seg in round_data.get("continuations", []):
        ids.extend(int(i) for i in seg.get("ids", []))
    return ids


def page_summary(round_data: dict[str, Any]) -> list[dict[str, Any]]:
    pages = []
    for page_no in range(1, int(round_data.get("page_count", 0)) + 1):
        rec = round_data.get("pages", {}).get(str(page_no))
        downloads = round_data.get("downloads", {}).get(str(page_no), {})
        pages.append(
            {
                "page": page_no,
                "status": rec.get("status", "pending") if rec else "pending",
                "attempts": rec.get("attempts", 0) if rec else 0,
                "count": len(rec.get("ids", [])) if rec else 0,
                "requests": downloads.get("requests", 0),
                "success": downloads.get("success", 0),
                "failed": downloads.get("failed", 0),
                "last_error": rec.get("last_error") if rec else None,
            }
        )
    return pages


class SourceRecoveryService:
    """查询轮次、故障注入、快照/收据、交接清单与覆盖核对。"""

    def __init__(self, repo: RecoveryRepository | None = None) -> None:
        self.repo = repo or RecoveryRepository()

    # ------------------------------------------------------------------ rounds
    def create_query(self, raw: dict[str, Any]) -> dict[str, Any]:
        raw = raw or {}
        conditions = normalize_conditions(raw.get("conditions") if "conditions" in raw else raw)
        try:
            size = int(raw.get("size", DEFAULT_SIZE))
        except (TypeError, ValueError):
            size = DEFAULT_SIZE
        size = max(1, min(size, 1000))

        requested_qid = raw.get("query_id") or raw.get("query_no") or raw.get("qid")
        qid = str(requested_qid).strip() if requested_qid else new_id("Q")

        existing = self.repo.get("round", qid)
        if existing is not None:
            if existing.get("conditions") != conditions:
                raise PageReadError(
                    409,
                    "QUERY_SCOPE_MISMATCH",
                    f"查询号 {qid} 已绑定其他查询条件，不能改用新条件续读",
                    query_id=qid,
                    extra={"existing_conditions": existing.get("conditions"), "conditions": conditions},
                )
            first_page = None
            if raw.get("fetch_first"):
                first_page = self.read_page(qid, 1)
            view = self.get_query(qid)  # type: ignore[assignment]
            if first_page is not None and view is not None:
                view["first_page"] = first_page
            return view

        rows = scope_rows(conditions)
        scope_ids = [int(row["id"]) for row in rows]
        total = len(scope_ids)
        round_data: dict[str, Any] = {
            "query_id": qid,
            "module": SOURCE_MODULE,
            "kind": "query_round",
            "conditions": conditions,
            "size": size,
            "total": total,
            "page_count": (total + size - 1) // size if total else 0,
            "scope_ids": scope_ids,
            "pages": {},
            "trace": [],
            "downloads": {},
            "continuations": [],
            "status": "active",
            "created_by": str(raw.get("created_by") or raw.get("actor") or "值班员"),
            "note": raw.get("note") or "",
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        self.repo.put("round", qid, round_data)
        first_page = None
        if raw.get("fetch_first") and round_data["page_count"] >= 1:
            first_page = self.read_page(qid, 1)
        view = self.get_query(qid)
        if first_page is not None and view is not None:
            # 带回第一页完整行，调用方无需再请求第 1 页（保证恢复瀑布中首页下载次数为零）。
            view["first_page"] = first_page
        return view  # type: ignore[return-value]

    def get_query(self, qid: str) -> dict[str, Any] | None:
        round_data = self.repo.get("round", str(qid))
        if round_data is None:
            return None
        return self._round_view(round_data)

    def require_query(self, qid: str) -> dict[str, Any]:
        round_data = self.repo.get("round", str(qid))
        if round_data is None:
            raise PageReadError(
                404, "QUERY_NOT_FOUND", f"查询号 {qid} 不存在，请先用原条件建立查询轮次", query_id=str(qid)
            )
        return round_data

    def list_queries(self) -> list[dict[str, Any]]:
        return [self._round_view(r) for r in self.repo.list("round")]

    def _round_view(self, round_data: dict[str, Any]) -> dict[str, Any]:
        fetched = round_fetched_ids(round_data)
        view = dict(round_data)
        view["fetched_ids"] = fetched
        view["fetched_count"] = len(fetched)
        view["read_count"] = len(set(fetched))
        view["pages_state"] = page_summary(round_data)
        view["page1_redownloads"] = max(
            0, int(round_data.get("downloads", {}).get("1", {}).get("requests", 0)) - 1
        )
        return view

    def _append_trace(
        self,
        round_data: dict[str, Any],
        *,
        page: int | None,
        ok: bool,
        status_code: int,
        count: int,
        kind: str = "page_read",
        attempt: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        seq = len(round_data.get("trace", [])) + 1
        event = {
            "seq": seq,
            "at": now_iso(),
            "kind": kind,
            "query_id": round_data["query_id"],
            "page": page,
            "attempt": attempt,
            "ok": ok,
            "status": status_code,
            "count": count,
        }
        if detail:
            event["detail"] = detail
        round_data.setdefault("trace", []).append(event)
        return event

    # ------------------------------------------------------------------ pages
    def read_page(self, qid: str, page: int) -> dict[str, Any]:
        round_data = self.require_query(qid)
        page = int(page)
        if page < 1:
            raise PageReadError(400, "BAD_PAGE", "页码必须从 1 开始", query_id=qid, page=page)
        page_count = int(round_data["page_count"])
        if page_count and page > page_count:
            raise PageReadError(
                404,
                "PAGE_OUT_OF_RANGE",
                f"第 {page} 页超出范围（共 {page_count} 页，{round_data['total']} 条）",
                query_id=qid,
                page=page,
                extra={"page_count": page_count, "total": round_data["total"]},
            )

        downloads = round_data.setdefault("downloads", {})
        slot = downloads.setdefault(str(page), {"requests": 0, "success": 0, "failed": 0})
        slot["requests"] += 1

        page_rec = round_data.setdefault("pages", {}).get(str(page))
        attempts = int(page_rec.get("attempts", 0)) + 1 if page_rec else 1
        if page_rec is None:
            page_rec = {"page": page, "status": "pending", "attempts": 0, "ids": []}
            round_data["pages"][str(page)] = page_rec
        page_rec["attempts"] = attempts

        fault = self._consume_fault(qid, page)
        if fault is not None:
            slot["failed"] += 1
            page_rec["status"] = "failed"
            page_rec["last_error"] = {
                "status": int(fault.get("status", 503)),
                "code": "PAGE_UNAVAILABLE",
                "message": fault.get("message", f"第 {page} 页暂时不可用（{fault.get('status', 503)}）"),
                "fault_id": fault["fault_id"],
            }
            page_rec["updated_at"] = now_iso()
            self._append_trace(
                round_data,
                page=page,
                ok=False,
                status_code=int(fault.get("status", 503)),
                count=0,
                attempt=attempts,
                detail={"fault_id": fault["fault_id"], "injected": True},
            )
            round_data["updated_at"] = now_iso()
            self.repo.put("round", qid, round_data)
            raise PageReadError(
                int(fault.get("status", 503)),
                "PAGE_UNAVAILABLE",
                fault.get("message", f"第 {page} 页读取失败，可使用原查询号从本页重试"),
                query_id=qid,
                page=page,
                extra={
                    "attempt": attempts,
                    "fault_id": fault["fault_id"],
                    "page_status": "failed",
                    "fetched_count": len(round_fetched_ids(round_data)),
                },
            )

        size = int(round_data["size"])
        scope_ids = list(round_data.get("scope_ids") or [])
        if scope_ids:
            seg_ids = [int(i) for i in scope_ids[(page - 1) * size: page * size]]
        else:
            rows = scope_rows(round_data["conditions"])
            seg_ids = [int(r["id"]) for r in rows[(page - 1) * size: page * size]]

        items = [row for row in (store.find(SOURCE_MODULE, i) for i in seg_ids) if row is not None]
        # 若个别编号的原件已被删除，仍以冻结编号为准返回可打开的记录；编号集合保持不变。
        found_ids = {int(row["id"]) for row in items}
        missing_records = [i for i in seg_ids if i not in found_ids]

        slot["success"] += 1
        page_rec["status"] = "ok"
        page_rec["ids"] = seg_ids
        page_rec["count"] = len(seg_ids)
        page_rec["last_error"] = None
        page_rec["first_ok_at"] = page_rec.get("first_ok_at") or now_iso()
        page_rec["updated_at"] = now_iso()
        self._append_trace(
            round_data, page=page, ok=True, status_code=200, count=len(seg_ids), attempt=attempts,
            detail={"missing_records": missing_records} if missing_records else None,
        )

        if page_count and all(
            round_data["pages"].get(str(p), {}).get("status") == "ok" for p in range(1, page_count + 1)
        ):
            round_data["status"] = "completed"
        round_data["updated_at"] = now_iso()
        self.repo.put("round", qid, round_data)

        return {
            "ok": True,
            "query_id": qid,
            "page": page,
            "size": size,
            "total": int(round_data["total"]),
            "page_count": page_count,
            "ids": seg_ids,
            "items": items,
            "count": len(seg_ids),
            "attempt": attempts,
            "page_status": "ok",
            "round": self._round_view(round_data),
        }

    def trace(self, qid: str) -> dict[str, Any]:
        round_data = self.require_query(qid)
        return {
            "query_id": qid,
            "trace": round_data.get("trace", []),
            "downloads": round_data.get("downloads", {}),
            "pages": page_summary(round_data),
            "page1_redownloads": max(
                0, int(round_data.get("downloads", {}).get("1", {}).get("requests", 0)) - 1
            ),
            "waterfall": [
                {
                    "seq": ev["seq"],
                    "page": ev.get("page"),
                    "ok": ev["ok"],
                    "status": ev["status"],
                    "attempt": ev.get("attempt"),
                    "count": ev["count"],
                    "at": ev["at"],
                }
                for ev in round_data.get("trace", [])
                if ev.get("kind") == "page_read"
            ],
        }

    # ------------------------------------------------------------------ faults
    def arm_fault(self, raw: dict[str, Any]) -> dict[str, Any]:
        raw = raw or {}
        try:
            page = int(raw.get("page", 2))
        except (TypeError, ValueError):
            page = 2
        try:
            status = int(raw.get("status", 503))
        except (TypeError, ValueError):
            status = 503
        try:
            times = int(raw.get("times", 1))
        except (TypeError, ValueError):
            times = 1
        rule = {
            "fault_id": new_id("FLT"),
            "module": raw.get("module", SOURCE_MODULE),
            "page": page,
            "status": status,
            "times": max(1, times),
            "remaining": max(1, times),
            "query_id": raw.get("query_id") or raw.get("qid") or "*",
            "message": raw.get("message") or f"模拟上游第 {page} 页临时不可用（HTTP {status}）",
            "active": True,
            "created_at": now_iso(),
        }
        self.repo.put("fault", rule["fault_id"], rule)
        return rule

    def list_faults(self) -> list[dict[str, Any]]:
        return self.repo.list("fault")

    def clear_faults(self, *, query_id: str | None = None, fault_id: str | None = None) -> dict[str, Any]:
        cleared = 0
        for rule in self.repo.list("fault"):
            if fault_id and rule.get("fault_id") != fault_id:
                continue
            if query_id and rule.get("query_id") not in (query_id, "*"):
                continue
            self.repo.delete("fault", rule["fault_id"])
            cleared += 1
        return {"ok": True, "cleared": cleared}

    def _consume_fault(self, qid: str, page: int) -> dict[str, Any] | None:
        for rule in self.repo.list("fault"):
            if not rule.get("active", True) or int(rule.get("remaining", 0)) <= 0:
                continue
            if rule.get("module", SOURCE_MODULE) != SOURCE_MODULE:
                continue
            if int(rule.get("page", -1)) != page:
                continue
            if rule.get("query_id", "*") not in ("*", None, qid):
                continue
            rule["remaining"] = int(rule["remaining"]) - 1
            if rule["remaining"] <= 0:
                rule["active"] = False
            rule["consumed_at"] = now_iso()
            self.repo.put("fault", rule["fault_id"], rule)
            return rule
        return None

    # ------------------------------------------------------------- artifacts
    def publish_snapshot(self, raw: dict[str, Any]) -> dict[str, Any]:
        raw = raw or {}
        qid = str(raw.get("query_id") or raw.get("query_no") or raw.get("qid") or "").strip()
        if not qid:
            raise PageReadError(400, "QUERY_ID_REQUIRED", "登记旧排序快照必须携带原查询号 query_id")

        order = self._id_list(raw.get("order") or raw.get("snapshot_order") or raw.get("ordered_ids"))
        verified = self._id_list(
            raw.get("verified_ids")
            or raw.get("range_ids")
            or raw.get("ids")
            or raw.get("checked_ids")
            or raw.get("first_batch")
        )
        ranges = self._normalize_ranges(raw.get("ranges"), order)
        if not verified:
            range_ids: list[int] = []
            for rng in ranges:
                range_ids.extend(rng.get("ids", []))
            verified = list(dict.fromkeys(range_ids))
        if not order and qid:
            round_data = self.repo.get("round", qid)
            if round_data is not None:
                order = [int(i) for i in round_data.get("scope_ids", [])]
        if not order and verified:
            order = list(verified)
        if not verified and order:
            size = int(raw.get("size", DEFAULT_SIZE) or DEFAULT_SIZE)
            verified_count = raw.get("verified_count") or raw.get("checked_count")
            if verified_count is not None:
                try:
                    verified = order[: max(0, int(verified_count))]
                except (TypeError, ValueError):
                    verified = []
            elif ranges:
                verified = []
                for rng in ranges:
                    if rng.get("ids"):
                        verified.extend(rng["ids"])
                    elif rng.get("page"):
                        p = int(rng["page"])
                        verified.extend(order[(p - 1) * size: p * size])
                    elif rng.get("start") is not None:
                        verified.extend(order[int(rng["start"]): int(rng.get("end", len(order)))])
                verified = list(dict.fromkeys(verified))

        snapshot = {
            "snapshot_id": raw.get("snapshot_id") or new_id("SNAP"),
            "kind": "order_snapshot",
            "query_id": qid,
            "publisher": str(raw.get("publisher") or raw.get("party") or "上一班"),
            "endpoint": raw.get("endpoint") or "old_shift",
            "size": int(raw.get("size", DEFAULT_SIZE) or DEFAULT_SIZE),
            "order": order,
            "verified_ids": verified,
            "ranges": ranges,
            "count": len(order),
            "verified_count": len(verified),
            "checksum": checksum(order or verified),
            "note": raw.get("note") or "",
            "created_at": now_iso(),
        }
        self.repo.put("snapshot", snapshot["snapshot_id"], snapshot)
        self._audit(qid, "snapshot_published", artifact_id=snapshot["snapshot_id"], count=len(verified))
        return snapshot

    def register_receipt(self, raw: dict[str, Any]) -> dict[str, Any]:
        raw = raw or {}
        qid = str(raw.get("query_id") or raw.get("query_no") or raw.get("qid") or "").strip()
        if not qid:
            raise PageReadError(400, "QUERY_ID_REQUIRED", "登记接班收据必须携带原查询号 query_id")
        signed = self._id_list(
            raw.get("signed_ids") or raw.get("sign_ids") or raw.get("ids") or raw.get("checked_ids")
        )
        ranges = self._normalize_ranges(raw.get("ranges"), None)
        if not signed:
            for rng in ranges:
                signed.extend(rng.get("ids", []))
            signed = list(dict.fromkeys(signed))
        receipt = {
            "receipt_id": raw.get("receipt_id") or new_id("RCPT"),
            "kind": "handover_receipt",
            "query_id": qid,
            "signer": str(raw.get("signer") or raw.get("actor") or raw.get("operator") or "接班端"),
            "endpoint": raw.get("endpoint") or "successor",
            "signed_ids": signed,
            "ranges": ranges,
            "count": len(signed),
            "checksum": checksum(signed),
            "snapshot_id": raw.get("snapshot_id"),
            "note": raw.get("note") or "",
            "created_at": now_iso(),
        }
        self.repo.put("receipt", receipt["receipt_id"], receipt)
        self._audit(qid, "receipt_registered", artifact_id=receipt["receipt_id"], count=len(signed))
        return receipt

    def list_snapshots(self, qid: str | None = None) -> list[dict[str, Any]]:
        items = self.repo.list("snapshot")
        return [s for s in items if not qid or s.get("query_id") == qid]

    def list_receipts(self, qid: str | None = None) -> list[dict[str, Any]]:
        items = self.repo.list("receipt")
        return [r for r in items if not qid or r.get("query_id") == qid]

    def _audit(self, qid: str, kind: str, **detail: Any) -> None:
        round_data = self.repo.get("round", qid)
        if round_data is None:
            return
        self._append_trace(round_data, page=None, ok=True, status_code=200, count=int(detail.get("count", 0) or 0),
                           kind=kind, detail=detail)
        round_data["updated_at"] = now_iso()
        self.repo.put("round", qid, round_data)

    @staticmethod
    def _id_list(value: Any) -> list[int]:
        if not value:
            return []
        if isinstance(value, (int, str)):
            value = [value]
        result: list[int] = []
        for item in value:
            if isinstance(item, dict):
                item = item.get("id") or item.get("编号")
            try:
                result.append(int(item))
            except (TypeError, ValueError):
                continue
        return list(dict.fromkeys(result))

    def _normalize_ranges(self, ranges: Any, order: list[int] | None) -> list[dict[str, Any]]:
        if not isinstance(ranges, list):
            return []
        normalized: list[dict[str, Any]] = []
        size = DEFAULT_SIZE
        for idx, rng in enumerate(ranges):
            if not isinstance(rng, dict):
                continue
            ids = self._id_list(rng.get("ids") or rng.get("id_list"))
            page = rng.get("page")
            start = rng.get("start")
            end = rng.get("end")
            if not ids and order is not None and page is not None:
                p = int(page)
                ids = [int(i) for i in order[(p - 1) * size: p * size]]
            elif not ids and order is not None and start is not None:
                ids = [int(i) for i in order[int(start): int(end if end is not None else len(order))]]
            normalized.append(
                {
                    "index": rng.get("index", idx + 1),
                    "page": int(page) if page is not None else None,
                    "start": int(start) if start is not None else None,
                    "end": int(end) if end is not None else None,
                    "ids": ids,
                    "count": len(ids),
                }
            )
        return normalized

    # ------------------------------------------------------------- continuation
    def continue_from_artifact(self, raw: dict[str, Any]) -> dict[str, Any]:
        raw = raw or {}
        qid = str(raw.get("query_id") or raw.get("query_no") or raw.get("qid") or "").strip()

        snapshot = self._resolve_snapshot(raw, qid)
        receipt = self._resolve_receipt(raw, qid)
        inline = raw.get("artifact")
        if isinstance(inline, dict):
            kind = str(inline.get("kind") or inline.get("type") or "")
            if "receipt" in kind or inline.get("signed_ids") is not None and "order" not in inline:
                receipt = receipt or self._inline_receipt(inline, qid)
            else:
                snapshot = snapshot or self._inline_snapshot(inline, qid)

        if snapshot is None and receipt is None:
            raise PageReadError(
                400,
                "NO_VERIFIABLE_RANGE",
                "续读需要至少一个带有可核验范围的旧快照或接班收据（snapshot_id / receipt_id / artifact）",
                query_id=qid or None,
            )

        source_kind = "snapshot" if snapshot is not None else "receipt"
        artifact = snapshot if snapshot is not None else receipt
        if not qid:
            qid = str(artifact.get("query_id") or "").strip()
        if not qid:
            raise PageReadError(400, "QUERY_ID_REQUIRED", "工件缺少原查询号，无法在原查询下续读")

        round_data = self.repo.get("round", qid)
        conditions = None
        if round_data is not None:
            conditions = round_data.get("conditions")
        else:
            conditions = normalize_conditions(raw.get("conditions") or artifact.get("conditions") or {})
            round_data = {
                "query_id": qid,
                "module": SOURCE_MODULE,
                "kind": "query_round",
                "conditions": conditions,
                "size": int(raw.get("segment_size") or artifact.get("size") or DEFAULT_SIZE),
                "total": 0,
                "page_count": 0,
                "scope_ids": [],
                "pages": {},
                "trace": [],
                "downloads": {},
                "continuations": [],
                "status": "active",
                "created_by": "handover-resume",
                "note": "由交接工件续读时补建的原查询轮次",
                "created_at": now_iso(),
                "updated_at": now_iso(),
            }

        try:
            segment_size = int(raw.get("segment_size") or raw.get("size") or round_data.get("size") or DEFAULT_SIZE)
        except (TypeError, ValueError):
            segment_size = DEFAULT_SIZE
        segment_size = max(1, min(segment_size, MAX_SEGMENT))

        # 原查询的有序编号宇宙：
        # - 凭旧快照续读时，以快照自带的原排序为准（它就是该查询号的排序凭据）；
        # - 其他情况优先轮次冻结顺序，其次当前规范顺序。
        universe = [int(i) for i in (round_data.get("scope_ids") or [])]
        if source_kind == "snapshot" and snapshot is not None and snapshot.get("order"):
            universe = [int(i) for i in snapshot["order"]]
        elif not universe and snapshot is not None and snapshot.get("order"):
            universe = [int(i) for i in snapshot["order"]]
        if not universe:
            universe = [int(r["id"]) for r in scope_rows(conditions)]
        if not round_data.get("scope_ids") or (
            source_kind == "snapshot" and snapshot is not None and snapshot.get("order")
        ):
            # 轮次冻结顺序与所凭快照一致时无需改写；快照顺序是更权威的原排序凭据。
            round_data["scope_ids"] = list(universe)
            round_data["total"] = len(universe)
            round_data["page_count"] = (len(universe) + int(round_data.get("size", DEFAULT_SIZE)) - 1) // int(
                round_data.get("size", DEFAULT_SIZE)
            )

        already = set(round_fetched_ids(round_data))
        verifiable = set()
        if snapshot is not None:
            verifiable.update(int(i) for i in snapshot.get("verified_ids", []))
            for rng in snapshot.get("ranges", []):
                verifiable.update(int(i) for i in rng.get("ids", []))
        if receipt is not None:
            verifiable.update(int(i) for i in receipt.get("signed_ids", []))
        # 续读段只取“新的有效编号”：不在本轮已取集合、也不在所凭工件的可核验集合中。
        candidates = [i for i in universe if i not in already and i not in verifiable]
        seg_ids = candidates[:segment_size]
        if not seg_ids:
            # 全部编号都已被可核验范围覆盖：仍返回空段并明确说明，而不是新开全表。
            seg_ids = []

        items = [row for row in (store.find(SOURCE_MODULE, i) for i in seg_ids) if row is not None]
        segment_index = len(round_data.get("continuations", [])) + 1
        segment = {
            "index": segment_index,
            "source": source_kind,
            "artifact_id": artifact.get("snapshot_id") or artifact.get("receipt_id"),
            "ids": seg_ids,
            "count": len(seg_ids),
            "delivered_at": now_iso(),
        }
        round_data.setdefault("continuations", []).append(segment)
        self._append_trace(
            round_data,
            page=None,
            ok=True,
            status_code=200,
            count=len(seg_ids),
            kind="continuation",
            detail={"source": source_kind, "artifact_id": segment["artifact_id"], "segment_index": segment_index},
        )
        round_data["updated_at"] = now_iso()
        self.repo.put("round", qid, round_data)

        all_delivered = round_fetched_ids(round_data)
        remaining = [i for i in universe if i not in set(all_delivered)]
        return {
            "ok": True,
            "query_id": qid,
            "resumed_from": source_kind,
            "artifact_id": segment["artifact_id"],
            "segment": {"index": segment_index, "ids": seg_ids, "items": items, "count": len(seg_ids)},
            "segment_size": segment_size,
            "delivered_count": len(set(all_delivered)),
            "scope_total": len(universe),
            "remaining_count": len(set(remaining)),
            "reused_query": True,
            "new_round_opened": False,
            "message": (
                f"凭{('旧排序快照' if source_kind == 'snapshot' else '接班收据')}"
                f"在原查询 {qid} 下续出 {len(seg_ids)} 个新编号，未重读第一页"
            ),
        }

    def _resolve_snapshot(self, raw: dict[str, Any], qid: str) -> dict[str, Any] | None:
        sid = raw.get("snapshot_id") or raw.get("snapshot")
        if sid:
            snap = self.repo.get("snapshot", str(sid))
            if snap is None:
                raise PageReadError(404, "SNAPSHOT_NOT_FOUND", f"旧快照 {sid} 不存在")
            return snap
        if raw.get("use_snapshot") or raw.get("from_snapshot"):
            snaps = self.list_snapshots(qid or None)
            return snaps[-1] if snaps else None
        return None

    def _resolve_receipt(self, raw: dict[str, Any], qid: str) -> dict[str, Any] | None:
        rid = raw.get("receipt_id") or raw.get("receipt")
        if rid:
            rcpt = self.repo.get("receipt", str(rid))
            if rcpt is None:
                raise PageReadError(404, "RECEIPT_NOT_FOUND", f"接班收据 {rid} 不存在")
            return rcpt
        if raw.get("use_receipt") or raw.get("from_receipt"):
            receipts = self.list_receipts(qid or None)
            return receipts[-1] if receipts else None
        return None

    def _inline_snapshot(self, inline: dict[str, Any], qid: str) -> dict[str, Any]:
        payload = dict(inline)
        payload.setdefault("query_id", qid)
        return self.publish_snapshot(payload)

    def _inline_receipt(self, inline: dict[str, Any], qid: str) -> dict[str, Any]:
        payload = dict(inline)
        payload.setdefault("query_id", qid)
        return self.register_receipt(payload)

    # ------------------------------------------------------------- checklist
    def sync_checklist(self, raw: dict[str, Any]) -> dict[str, Any]:
        raw = raw or {}
        qid = str(raw.get("query_id") or raw.get("query_no") or raw.get("qid") or "").strip()
        if not qid:
            raise PageReadError(400, "QUERY_ID_REQUIRED", "同步交接清单必须携带原查询号 query_id")
        round_data = self.repo.get("round", qid)
        if round_data is None:
            raise PageReadError(404, "QUERY_NOT_FOUND", f"查询号 {qid} 不存在，无法同步交接清单")

        source = str(raw.get("source") or "round").strip()
        actor = str(raw.get("actor") or raw.get("by") or "值班员")
        explicit = self._id_list(raw.get("ids")) if raw.get("ids") is not None else None

        # 该轮真实取得的编号 -> 证据（成功页 / 续读段）。
        acquired: dict[int, list[dict[str, Any]]] = {}
        for page_no, rec in round_data.get("pages", {}).items():
            if rec.get("status") == "ok":
                for i in rec.get("ids", []):
                    acquired.setdefault(int(i), []).append(
                        {"source": "round_page", "page": int(page_no), "attempt": rec.get("attempts")}
                    )
        for seg in round_data.get("continuations", []):
            for i in seg.get("ids", []):
                acquired.setdefault(int(i), []).append(
                    {"source": "continuation", "artifact_id": seg.get("artifact_id"), "segment": seg.get("index")}
                )

        page_status: dict[str, Any] | None = None
        evidence_source = source
        artifact_ref: str | None = None

        if source in ("round", "selection", "page", "waterfall"):
            if source == "page" or (raw.get("page") is not None and source == "round"):
                page_no = int(raw.get("page", 1))
                rec = round_data.get("pages", {}).get(str(page_no))
                page_status = {
                    "page": page_no,
                    "status": rec.get("status", "pending") if rec else "missing",
                    "attempts": rec.get("attempts", 0) if rec else 0,
                }
                if rec is None or rec.get("status") != "ok":
                    ids: list[int] = []
                    evidence_source = "page"
                else:
                    ids = [int(i) for i in rec.get("ids", [])]
                    evidence_source = "page"
            elif explicit is None:
                ids = list(acquired.keys())
            else:
                ids = explicit
            # 先做查询范围校验：别的源名称/别的查询号的续读范围不得混入当前清单。
            scope_set = {int(i) for i in round_data.get("scope_ids", [])}
            out_of_scope = [i for i in ids if scope_set and i not in scope_set]
            if out_of_scope:
                raise PageReadError(
                    409,
                    "SCOPE_MISMATCH",
                    "编号属于其他查询范围，不能混入当前查询的交接清单；请使用原查询号续读",
                    query_id=qid,
                    extra={"out_of_scope_ids": out_of_scope},
                )
            if explicit is not None and source != "page":
                not_acquired = [i for i in ids if i not in acquired]
                if not_acquired:
                    raise PageReadError(
                        409,
                        "NOT_ACQUIRED",
                        "以下编号不在该轮已成功读取的记录中，不能同步进交接清单（坏页不得计为查无来源）",
                        query_id=qid,
                        extra={"not_acquired_ids": not_acquired},
                    )
        elif source == "snapshot":
            snap = self._resolve_snapshot(raw, qid)
            if snap is None:
                snaps = self.list_snapshots(qid)
                snap = snaps[-1] if snaps else None
            if snap is None:
                raise PageReadError(404, "SNAPSHOT_NOT_FOUND", "同步快照需要 snapshot_id，且该查询号下还没有登记快照")
            artifact_ref = snap["snapshot_id"]
            ids = explicit if explicit is not None else [int(i) for i in snap.get("verified_ids", [])]
            verifiable = {int(i) for i in snap.get("verified_ids", [])}
            for rng in snap.get("ranges", []):
                verifiable.update(int(i) for i in rng.get("ids", []))
            bad = [i for i in ids if i not in verifiable]
            if bad:
                raise PageReadError(409, "NOT_IN_SNAPSHOT_RANGE", "编号不在快照可核验范围内", extra={"ids": bad})
        elif source == "receipt":
            rcpt = self._resolve_receipt(raw, qid)
            if rcpt is None:
                receipts = self.list_receipts(qid)
                rcpt = receipts[-1] if receipts else None
            if rcpt is None:
                raise PageReadError(404, "RECEIPT_NOT_FOUND", "同步收据需要 receipt_id，且该查询号下还没有登记收据")
            artifact_ref = rcpt["receipt_id"]
            ids = explicit if explicit is not None else [int(i) for i in rcpt.get("signed_ids", [])]
            signed = {int(i) for i in rcpt.get("signed_ids", [])}
            bad = [i for i in ids if i not in signed]
            if bad:
                raise PageReadError(409, "NOT_SIGNED", "编号不在接班收据签过的集合中", extra={"ids": bad})
        else:
            raise PageReadError(400, "UNKNOWN_SYNC_SOURCE", f"不支持的同步来源：{source}")

        checklist = self.repo.get("checklist", qid) or {
            "query_id": qid,
            "items": {},
            "created_at": now_iso(),
        }
        items_map = checklist.setdefault("items", {})
        added: list[int] = []
        already: list[int] = []
        ts = now_iso()
        for raw_id in ids:
            i = int(raw_id)
            key = str(i)
            row = store.find(SOURCE_MODULE, i)
            evidence = {
                "source": evidence_source,
                "ref": artifact_ref,
                "page": (page_status or {}).get("page") if evidence_source == "page" else None,
                "actor": actor,
                "at": ts,
            }
            evidence = {k: v for k, v in evidence.items() if v is not None}
            if key not in items_map:
                items_map[key] = {
                    "id": i,
                    "name": row.get("源名称") if row else None,
                    "status": row.get("status") if row else None,
                    "provenance": [],
                    "created_at": ts,
                }
                added.append(i)
            item = items_map[key]
            if row is not None:
                item["name"] = row.get("源名称")
                item["status"] = row.get("status")
            if evidence not in item.setdefault("provenance", []):
                item["provenance"].append(evidence)
            if i not in added:
                already.append(i)

        checklist["updated_at"] = ts
        checklist["verified_count"] = len(items_map)
        self.repo.put("checklist", qid, checklist)
        self._audit(qid, "checklist_synced", count=len(added), source=evidence_source)

        return {
            "ok": True,
            "query_id": qid,
            "source": evidence_source,
            "added": added,
            "already": already,
            "rejected": [],
            "page_status": page_status,
            "verified_count": len(items_map),
            "read_count": len(set(round_fetched_ids(round_data))),
            "scope_total": int(round_data.get("total", 0)),
            "pages": page_summary(round_data),
            "message": self._sync_message(evidence_source, page_status, len(added), len(items_map)),
        }

    @staticmethod
    def _sync_message(source: str, page_status: dict[str, Any] | None, added: int, total: int) -> str:
        if source == "page" and page_status and page_status.get("status") != "ok":
            return f"第 {page_status.get('page')} 页尚未成功读取（{page_status.get('status')}），本轮未纳入任何编号；坏页不等于查无来源，恢复后可重试同步"
        if added:
            return f"已把本轮确实取到的 {added} 个编号纳入交接清单，清单共 {total} 个已核编号"
        return f"没有新编号需要纳入，交接清单当前共 {total} 个已核编号"

    def get_checklist(self, qid: str) -> dict[str, Any]:
        checklist = self.repo.get("checklist", str(qid))
        if checklist is None:
            round_data = self.repo.get("round", str(qid))
            return {
                "query_id": str(qid),
                "verified_count": 0,
                "items": [],
                "by_provenance": {},
                "exists": False,
                "read_count": len(set(round_fetched_ids(round_data))) if round_data else 0,
            }
        items = sorted(checklist.get("items", {}).values(), key=lambda x: int(x["id"]))
        by_prov: dict[str, int] = {}
        for item in items:
            sources = {p.get("source") for p in item.get("provenance", [])}
            for src in sources:
                by_prov[src or "unknown"] = by_prov.get(src or "unknown", 0) + 1
        round_data = self.repo.get("round", str(qid))
        return {
            "query_id": str(qid),
            "exists": True,
            "verified_count": len(items),
            "items": items,
            "by_provenance": by_prov,
            "updated_at": checklist.get("updated_at"),
            "read_count": len(set(round_fetched_ids(round_data))) if round_data else 0,
        }

    # ------------------------------------------------------------- reconcile
    def reconcile(self, qid: str) -> dict[str, Any]:
        qid = str(qid)
        round_data = self.repo.get("round", qid)
        snapshots = self.list_snapshots(qid)
        receipts = self.list_receipts(qid)
        checklist = self.repo.get("checklist", qid) or {"items": {}}

        size = int(round_data.get("size", DEFAULT_SIZE)) if round_data else DEFAULT_SIZE

        # 原排序：轮次冻结顺序即原查询快照；若另有登记的旧快照且带完整 order，以旧快照为准。
        old_order = [int(i) for i in (round_data.get("scope_ids") if round_data else [])]
        full_snapshots = [s for s in snapshots if s.get("order")]
        if full_snapshots:
            old_order = [int(i) for i in full_snapshots[-1]["order"]]
        old_page_of = {iid: (idx // size) + 1 for idx, iid in enumerate(old_order)}

        conditions = round_data.get("conditions") if round_data else (
            snapshots[-1].get("conditions") if snapshots else None
        ) or {}
        live_rows = scope_rows(conditions) if conditions else []
        live_order = [int(r["id"]) for r in live_rows]
        live_page_of = {iid: (idx // size) + 1 for idx, iid in enumerate(live_order)}
        live_name = {int(r["id"]): r.get("源名称") for r in live_rows}
        live_status = {int(r["id"]): r.get("status") for r in live_rows}

        round_ids = set()
        round_page_of: dict[int, list[int]] = {}
        if round_data:
            for page_no, rec in round_data.get("pages", {}).items():
                if rec.get("status") == "ok":
                    for i in rec.get("ids", []):
                        i = int(i)
                        round_ids.add(i)
                        round_page_of.setdefault(i, []).append(int(page_no))
            for seg in round_data.get("continuations", []):
                for i in seg.get("ids", []):
                    round_ids.add(int(i))

        snapshot_verified: set[int] = set()
        snapshot_order_set: set[int] = set(old_order)
        for snap in snapshots:
            snapshot_verified.update(int(i) for i in snap.get("verified_ids", []))
            for rng in snap.get("ranges", []):
                snapshot_verified.update(int(i) for i in rng.get("ids", []))

        signed_ids: set[int] = set()
        receipt_refs: dict[int, list[str]] = {}
        for rcpt in receipts:
            rid = rcpt["receipt_id"]
            for i in rcpt.get("signed_ids", []):
                i = int(i)
                signed_ids.add(i)
                receipt_refs.setdefault(i, []).append(rid)

        checklist_ids = {int(k) for k in checklist.get("items", {}).keys()}

        expected = list(dict.fromkeys(old_order + live_order + sorted(round_ids)))
        expected_set = set(expected)

        def attribution_for(i: int) -> tuple[str | None, str, list[dict[str, Any]]]:
            evidence: list[dict[str, Any]] = []
            if i in signed_ids:
                evidence.append({"by": "receipt", "refs": receipt_refs.get(i, [])})
                return "receipt", "接班端（接班收据实际签过）", evidence
            if i in round_ids:
                evidence.append({"by": "round", "pages": round_page_of.get(i, [])})
                return "round", "本轮恢复读取（同一查询号成功页）", evidence
            if i in snapshot_verified:
                evidence.append({"by": "snapshot", "snapshots": [s["snapshot_id"] for s in snapshots if i in set(s.get("verified_ids", []))]})
                return "snapshot", "上一班（旧排序快照可核验范围）", evidence
            if i in checklist_ids:
                evidence.append({"by": "checklist", "query_id": qid})
                return "checklist", "交接清单已纳入", evidence
            return None, "尚未覆盖（未恢复）", evidence

        coverage_items = []
        attribution: dict[str, Any] = {}
        moved_items = []
        appearance: dict[int, int] = {}
        if round_data:
            for rec in round_data.get("pages", {}).values():
                if rec.get("status") == "ok":
                    for i in rec.get("ids", []):
                        appearance[int(i)] = appearance.get(int(i), 0) + 1

        for i in expected:
            filled_by, party, evidence = attribution_for(i)
            in_old_page = old_page_of.get(i)
            in_new_page = live_page_of.get(i)
            moved = bool(in_old_page and in_new_page and in_old_page != in_new_page)
            item = {
                "id": i,
                "name": live_name.get(i),
                "status": live_status.get(i),
                "in_old_order": i in snapshot_order_set or bool(round_data),
                "old_page": in_old_page,
                "live_page": in_new_page,
                "in_round": i in round_ids,
                "round_pages": round_page_of.get(i, []),
                "in_snapshot_range": i in snapshot_verified,
                "in_receipt_signed": i in signed_ids,
                "receipt_refs": receipt_refs.get(i, []),
                "in_checklist": i in checklist_ids,
                "signed": i in signed_ids,
                "covered": filled_by is not None,
                "filled_by": filled_by,
                "filled_by_party": party,
                "evidence": evidence,
                "moved_across_pages": moved,
            }
            coverage_items.append(item)
            attribution[str(i)] = {"filled_by": filled_by, "party": party, "evidence": evidence, "moved": moved}
            if moved:
                if in_new_page == 1 and (in_old_page or 99) > 1:
                    move_type = "into_first_page"
                elif in_new_page and in_new_page >= max(live_page_of.values(), default=1) and in_old_page and in_old_page < in_new_page:
                    move_type = "toward_last_page"
                else:
                    move_type = "cross_page"
                moved_items.append(
                    {
                        "id": i,
                        "name": live_name.get(i),
                        "old_page": in_old_page,
                        "new_page": in_new_page,
                        "move_type": move_type,
                        "signed": i in signed_ids,
                        "unsigned": i not in signed_ids,
                        "filled_by": filled_by,
                        "filled_by_party": party,
                        "evidence": evidence,
                    }
                )

        covered_ids = {i for i in expected if attribution[str(i)]["filled_by"] is not None}
        missing_ids = [i for i in expected if i not in covered_ids]
        duplicate_ids = sorted(i for i, n in appearance.items() if n > 1)

        # 两处读数对齐：实际读到（轮次成功页+续读段）与清单已核；
        # 清单编号必须有真实取得/签核证据，尚未恢复的编号不得计入已核条数。
        read_count = len(round_ids)
        checklist_verified = len(checklist_ids & expected_set)
        evidence_backed = round_ids | snapshot_verified | signed_ids | checklist_ids
        checklist_without_evidence = sorted(checklist_ids - evidence_backed)
        readings_aligned = not checklist_without_evidence and checklist_verified <= len(evidence_backed)
        report = {
            "ok": True,
            "query_id": qid,
            "scope_total": int(round_data.get("total", len(expected))) if round_data else len(expected),
            "expected_count": len(expected),
            "coverage": coverage_items,
            "attribution": attribution,
            "moved_items": moved_items,
            "counts": {
                "expected": len(expected),
                "covered": len(covered_ids),
                "missing": len(missing_ids),
                "missing_ids": missing_ids,
                "round_read": read_count,
                "round_unique": len(set(round_ids)),
                "receipt_signed": len(signed_ids),
                "snapshot_verifiable": len(snapshot_verified),
                "checklist_verified": checklist_verified,
                "checklist_without_evidence": checklist_without_evidence,
                "duplicate_in_round_pages": duplicate_ids,
                "moved": len(moved_items),
            },
            "readings": {
                "read_count": read_count,
                "verified_count": checklist_verified,
                "signed_count": len(signed_ids),
                "aligned": readings_aligned,
                "unrecovered_not_counted": len(missing_ids),
            },
            "readings_aligned": readings_aligned,
            "read_count": read_count,
            "verified_count": checklist_verified,
            "fully_covered": not missing_ids and not duplicate_ids,
            "signed_set": sorted(signed_ids),
            "waterfall": self.trace(qid) if round_data else None,
        }
        return report

    # ------------------------------------------------------------- scenario
    def ensure_scenario_sources(self, raw: dict[str, Any]) -> dict[str, Any]:
        """生成确定性的信息源演练数据（供 401 条场景与前端联调）。"""
        raw = raw or {}
        count = int(raw.get("count", 401))
        count = max(1, min(count, 2000))
        prefix = str(raw.get("prefix") or "恢复演练来源")
        reset = bool(raw.get("reset", False))
        with store.edit(SOURCE_MODULE):
            rows = store.rows(SOURCE_MODULE)
            if reset:
                rows.clear()
                start = 1
            else:
                existing_ids = {int(r.get("id", 0)) for r in rows}
                start = 1
                for i in range(1, count + 1):
                    if i not in existing_ids:
                        rows.append(self._scenario_row(i, prefix))
                rows.sort(key=lambda r: int(r["id"]))
                return {"ok": True, "count": len(rows), "ids": [int(r["id"]) for r in rows]}
            for i in range(start, count + 1):
                rows.append(self._scenario_row(i, prefix))
        return {"ok": True, "count": count, "ids": list(range(1, count + 1))}

    @staticmethod
    def _scenario_row(i: int, prefix: str) -> dict[str, Any]:
        confirmed = i % 4 != 0
        return {
            "id": i,
            "status": "已确认" if confirmed else "待确认",
            "pending": not confirmed,
            "abnormal": False,
            "源名称": f"{prefix}-{i:04d}",
            "源类型": "演练信息源",
            "URL": f"https://source.example.cn/{i:04d}",
            "采集频率": "每20分钟" if i % 2 else "每小时",
            "负责人": "值班员",
            "是否启用": "是" if i % 5 else "否",
            "备注": f"分页恢复演练编号 {i:04d}",
        }


source_recovery = SourceRecoveryService()
