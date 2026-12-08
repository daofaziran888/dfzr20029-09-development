"""信息源分页中断恢复 / 交接班核对的验收测试。

这些用例逐条对应任务约定：
- 401 条来源、size=200 时第 2 页首次 503，重试同一查询号只补第 2 页；
- 失败后已读的首批 200 行保留，已读条数不等于全表总数；
- 恢复后 401 个编号各出现一次，第 1 页重新下载次数为 0，2/3 页同属一轮；
- 同步交接清单只纳入确实取到的编号，坏页不产生“查无来源”；
- 旧快照 / 接班收据分别先上线时，任一端都能凭原查询号续出新编号；
- 排序更正后的跨页移动项（未签移到首页、已签移向末页）归属可从记录确定；
- 改查别的源名称后旧续读范围不混入新清单，登记号仍可打开原件。
"""
from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.source_recovery import RecoveryRepository, source_recovery
from app.store import store


def make_sources(n: int = 401, prefix: str = "恢复演练来源") -> list[dict]:
    rows = []
    for i in range(1, n + 1):
        rows.append(
            {
                "id": i,
                "status": "已确认" if i % 4 != 0 else "待确认",
                "pending": i % 4 == 0,
                "abnormal": False,
                "源名称": f"{prefix}-{i:04d}",
                "源类型": "演练信息源",
                "URL": f"https://source.example.cn/{i:04d}",
                "采集频率": "每20分钟",
                "负责人": "值班员",
                "是否启用": "是" if i % 5 else "否",
                "备注": f"分页恢复演练编号 {i:04d}",
            }
        )
    return rows


@pytest.fixture
def client(tmp_path, monkeypatch):
    # 恢复工件状态隔离到临时库，不污染开发库中其它测试的记录。
    monkeypatch.setattr(source_recovery, "repo", RecoveryRepository(path=tmp_path / "recovery.sqlite3"))
    return TestClient(app)


@pytest.fixture
def source_401():
    original = copy.deepcopy(store.rows("source"))
    with store.edit("source"):
        rows = store.rows("source")
        rows[:] = make_sources(401)
    try:
        yield
    finally:
        with store.edit("source"):
            rows = store.rows("source")
            rows[:] = copy.deepcopy(original)


def create_round(client: TestClient, **payload):
    body = {"size": 200}
    body.update(payload)
    resp = client.post("/api/source/recovery/queries", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestResumableWaterfall:
    def test_page2_503_then_retry_same_query_without_redownloading_page1(self, client, source_401):
        q = create_round(client, fetch_first=True)
        qid = q["query_id"]
        assert q["total"] == 401
        assert q["page_count"] == 3
        assert q["pages"]["1"]["ids"] == list(range(1, 201))

        # 第一次读取第二页：临时 503（只触发一次）。
        arm = client.post("/api/source/recovery/faults",
                          json={"page": 2, "times": 1, "status": 503, "query_id": qid})
        assert arm.status_code == 200
        failed = client.get(f"/api/source/recovery/queries/{qid}/pages/2")
        assert failed.status_code == 503
        detail = failed.json()["detail"]
        assert detail["code"] == "PAGE_UNAVAILABLE"
        assert detail["page"] == 2
        assert detail["query_id"] == qid
        assert detail["retryable"] is True
        # 失败响应里携带的已读条数是首批 200，而不是全表 401。
        assert detail["fetched_count"] == 200

        # 轮次状态：第 2 页失败、已读仍为 200。
        state = client.get(f"/api/source/recovery/queries/{qid}").json()
        assert state["total"] == 401
        assert state["fetched_count"] == 200
        p2 = next(p for p in state["pages_state"] if p["page"] == 2)
        assert p2["status"] == "failed"
        assert p2["attempts"] == 1

        # 故障已一次性消费；在原条件、原查询号下重试一次第 2 页。
        retry = client.get(f"/api/source/recovery/queries/{qid}/pages/2")
        assert retry.status_code == 200, retry.text
        assert retry.json()["ids"] == list(range(201, 401))
        assert retry.json()["attempt"] == 2

        # 第三页可追到同一轮查询。
        p3 = client.get(f"/api/source/recovery/queries/{qid}/pages/3")
        assert p3.status_code == 200
        assert p3.json()["ids"] == [401]
        assert p3.json()["query_id"] == qid

        trace = client.get(f"/api/source/recovery/queries/{qid}/trace").json()
        downloads = trace["downloads"]
        assert downloads["1"]["requests"] == 1
        assert downloads["1"]["success"] == 1
        assert downloads["2"]["requests"] == 2
        assert downloads["2"]["failed"] == 1
        assert downloads["2"]["success"] == 1
        assert downloads["3"]["requests"] == 1
        assert trace["page1_redownloads"] == 0
        assert [(e["page"], e["ok"], e["attempt"]) for e in trace["waterfall"]] == [
            (1, True, 1), (2, False, 1), (2, True, 2), (3, True, 1)
        ]
        assert all(e["query_id"] == qid for e in trace["trace"])

        # 恢复后 401 个编号各出现一次。
        state = client.get(f"/api/source/recovery/queries/{qid}").json()
        all_ids = []
        for page_no in ("1", "2", "3"):
            all_ids.extend(state["pages"][page_no]["ids"])
        assert len(all_ids) == 401
        assert len(set(all_ids)) == 401
        assert sorted(all_ids) == list(range(1, 402))
        assert state["status"] == "completed"

    def test_failure_keeps_first_batch_and_does_not_report_total_as_read(self, client, source_401):
        q = create_round(client)  # 不自动读首页，逐页驱动
        qid = q["query_id"]
        p1 = client.get(f"/api/source/recovery/queries/{qid}/pages/1")
        assert p1.status_code == 200 and len(p1.json()["ids"]) == 200

        client.post("/api/source/recovery/faults", json={"page": 2, "times": 1, "query_id": qid})
        failed = client.get(f"/api/source/recovery/queries/{qid}/pages/2")
        assert failed.status_code == 503

        state = client.get(f"/api/source/recovery/queries/{qid}").json()
        assert state["fetched_count"] == 200
        assert state["total"] == 401
        # 已读到的首批记录仍可核对（每行原件可打开）。
        first_id = state["pages"]["1"]["ids"][0]
        assert client.get(f"/api/source/{first_id}").status_code == 200


class TestHandoverChecklistSync:
    def test_sync_during_failure_only_includes_acquired_ids(self, client, source_401):
        q = create_round(client, fetch_first=True)
        qid = q["query_id"]
        client.post("/api/source/recovery/faults", json={"page": 2, "times": 1, "query_id": qid})
        assert client.get(f"/api/source/recovery/queries/{qid}/pages/2").status_code == 503

        # 同步本轮确实取到的编号：只有首批 200。
        sync = client.post("/api/source/handover/checklist/sync", json={"query_id": qid})
        assert sync.status_code == 200, sync.text
        body = sync.json()
        assert body["verified_count"] == 200
        assert sorted(body["added"]) == list(range(1, 201))
        assert body["read_count"] == 200

        # 单独同步坏页：不纳入任何编号，且明确标记页面失败（不是“查无来源”）。
        sync_page2 = client.post(
            "/api/source/handover/checklist/sync",
            json={"query_id": qid, "source": "page", "page": 2},
        )
        assert sync_page2.status_code == 200
        sp = sync_page2.json()
        assert sp["added"] == []
        assert sp["page_status"]["status"] == "failed"
        assert sp["verified_count"] == 200
        assert "未纳入任何编号" in sp["message"]

        checklist = client.get(f"/api/source/handover/checklist/{qid}").json()
        assert checklist["verified_count"] == 200
        checklist_ids = {item["id"] for item in checklist["items"]}
        assert checklist_ids == set(range(1, 201))
        assert 201 not in checklist_ids and 401 not in checklist_ids

        rec = client.get("/api/source/handover/reconcile", params={"query_id": qid}).json()
        assert rec["counts"]["expected"] == 401
        assert rec["counts"]["covered"] == 200
        assert rec["counts"]["missing_ids"] == list(range(201, 402))
        assert rec["read_count"] == 200
        assert rec["verified_count"] == 200
        assert rec["readings"]["aligned"] is True
        assert rec["readings"]["unrecovered_not_counted"] == 201

    def test_sync_after_full_recovery_covers_all_once(self, client, source_401):
        q = create_round(client, fetch_first=True)
        qid = q["query_id"]
        client.post("/api/source/recovery/faults", json={"page": 2, "times": 1, "query_id": qid})
        assert client.get(f"/api/source/recovery/queries/{qid}/pages/2").status_code == 503
        assert client.get(f"/api/source/recovery/queries/{qid}/pages/2").status_code == 200
        assert client.get(f"/api/source/recovery/queries/{qid}/pages/3").status_code == 200

        sync = client.post("/api/source/handover/checklist/sync", json={"query_id": qid})
        assert sync.json()["verified_count"] == 401
        rec = client.get("/api/source/handover/reconcile", params={"query_id": qid}).json()
        assert rec["fully_covered"] is True
        assert rec["counts"]["duplicate_in_round_pages"] == []
        assert rec["counts"]["missing"] == 0
        assert rec["readings"]["aligned"] is True

    def test_sync_rejects_ids_not_acquired_by_round(self, client, source_401):
        q = create_round(client, fetch_first=True)  # 只有第 1 页 200 个
        qid = q["query_id"]
        resp = client.post(
            "/api/source/handover/checklist/sync",
            json={"query_id": qid, "source": "selection", "ids": [1, 201, 202]},
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "NOT_ACQUIRED"
        checklist = client.get(f"/api/source/handover/checklist/{qid}").json()
        assert checklist["verified_count"] == 0


class TestArtifactIndependentContinuation:
    def test_snapshot_alone_continues_new_segment_with_original_query(self, client, source_401):
        q = create_round(client)
        qid = q["query_id"]
        snap = client.post(
            "/api/source/handover/snapshots",
            json={"query_id": qid, "order": list(range(1, 402)),
                  "verified_ids": list(range(1, 201)), "publisher": "上一班"},
        ).json()
        cont = client.post(
            "/api/source/handover/continue",
            json={"query_id": qid, "snapshot_id": snap["snapshot_id"], "segment_size": 200},
        )
        assert cont.status_code == 200, cont.text
        body = cont.json()
        assert body["query_id"] == qid  # 使用原查询号，未新开轮次
        assert body["new_round_opened"] is False
        assert body["reused_query"] is True
        assert body["resumed_from"] == "snapshot"
        seg_ids = body["segment"]["ids"]
        assert len(seg_ids) >= 1
        assert seg_ids == list(range(201, 401))
        assert set(seg_ids).isdisjoint(set(range(1, 201)))
        # 续出的每个编号都是可打开的有效登记来源。
        for sid in seg_ids[:5] + seg_ids[-1:]:
            assert client.get(f"/api/source/{sid}").status_code == 200

    def test_receipt_alone_continues_new_segment(self, client, source_401):
        q = create_round(client)
        qid = q["query_id"]
        rcpt = client.post(
            "/api/source/handover/receipts",
            json={"query_id": qid, "signed_ids": list(range(1, 201)), "signer": "接班端"},
        ).json()
        # 走同义路径 /handover/resume 与 receipt_id。
        cont = client.post(
            "/api/source/handover/resume",
            json={"query_id": qid, "receipt_id": rcpt["receipt_id"], "segment_size": 200},
        )
        assert cont.status_code == 200, cont.text
        body = cont.json()
        assert body["resumed_from"] == "receipt"
        assert body["query_id"] == qid
        seg_ids = body["segment"]["ids"]
        assert len(seg_ids) == 200
        assert set(seg_ids).isdisjoint(set(range(1, 201)))
        assert all(client.get(f"/api/source/{i}").status_code == 200 for i in seg_ids[:3])

    def test_inline_artifact_and_alias_query_routes(self, client, source_401):
        # 顶层 /api/source/queries 别名建轮。
        resp = client.post("/api/source/queries", json={"size": 200})
        assert resp.status_code == 200
        qid = resp.json()["query_id"]
        cont = client.post(
            f"/api/source/queries/{qid}/continue",
            json={"artifact": {"kind": "order_snapshot", "order": list(range(1, 402)),
                               "verified_ids": list(range(1, 201))}},
        )
        assert cont.status_code == 200, cont.text
        assert cont.json()["segment"]["count"] == 200

    def test_continue_requires_a_verifiable_artifact(self, client, source_401):
        q = create_round(client)
        resp = client.post("/api/source/handover/continue", json={"query_id": q["query_id"]})
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == "NO_VERIFIABLE_RANGE"


class TestCrossPageMovedAttribution:
    def test_moved_unsigned_to_first_and_signed_to_last_attributed_from_records(self, client, source_401):
        # 前 200 个为已签集合（上一班首批核对并交给接班端）。
        with store.edit("source"):
            rows = store.rows("source")
            for row in rows:
                row["status"] = "已确认" if int(row["id"]) <= 200 else "草稿"
                row["pending"] = int(row["id"]) > 200

        q = create_round(client)  # 建轮时顺序仍为 1..401，冻结为原排序
        qid = q["query_id"]
        snap = client.post(
            "/api/source/handover/snapshots",
            json={"query_id": qid, "order": list(range(1, 402)),
                  "verified_ids": list(range(1, 201)), "publisher": "上一班"},
        ).json()
        receipt = client.post(
            "/api/source/handover/receipts",
            json={"query_id": qid, "signed_ids": list(range(1, 201)), "signer": "接班员"},
        ).json()

        # 排序更正：未签项 X=250 移到首页；已签项 Y=7 移向末页。
        with store.edit("source"):
            rows = store.rows("source")
            by_id = {int(r["id"]): r for r in rows}
            corrected = [by_id[250]] + [by_id[i] for i in range(1, 402) if i not in (7, 250)] + [by_id[7]]
            rows[:] = corrected
        assert store.rows("source")[0]["id"] == 250
        assert store.rows("source")[-1]["id"] == 7

        # 恢复坏页：第 1 页（原顺序首批，含已签的 7）已读；第 2 页先 503 再重试成功
        # （原顺序第 2 页含被移到新首页的未签项 250）；第 3 页收尾。
        p1 = client.get(f"/api/source/recovery/queries/{qid}/pages/1")
        assert p1.status_code == 200 and 7 in p1.json()["ids"] and 250 not in p1.json()["ids"]
        client.post("/api/source/recovery/faults", json={"page": 2, "times": 1, "query_id": qid})
        assert client.get(f"/api/source/recovery/queries/{qid}/pages/2").status_code == 503
        p2 = client.get(f"/api/source/recovery/queries/{qid}/pages/2").json()
        assert 250 in p2["ids"]
        p3 = client.get(f"/api/source/recovery/queries/{qid}/pages/3").json()
        recovered = p1.json()["ids"] + p2["ids"] + p3["ids"]
        assert sorted(recovered) == list(range(1, 402))

        client.post("/api/source/handover/checklist/sync", json={"query_id": qid})
        rec = client.get("/api/source/handover/reconcile", params={"query_id": qid}).json()

        assert rec["counts"]["expected"] == 401
        assert rec["counts"]["covered"] == 401
        assert rec["counts"]["missing"] == 0
        assert rec["counts"]["receipt_signed"] == 200
        assert rec["signed_set"] == list(range(1, 201))
        assert rec["readings"]["aligned"] is True

        moved_by_id = {m["id"]: m for m in rec["moved_items"]}
        # 未签跨页项 250：由本轮恢复的第 2 页补上，证据可查。
        assert 250 in moved_by_id
        x = moved_by_id[250]
        assert x["unsigned"] is True and x["signed"] is False
        assert x["old_page"] == 2 and x["new_page"] == 1
        assert x["move_type"] == "into_first_page"
        assert x["filled_by"] == "round"
        assert x["evidence"][0]["by"] == "round"
        assert 2 in x["evidence"][0]["pages"]
        assert rec["attribution"]["250"]["filled_by"] == "round"

        # 已签跨页项 7：由接班端实际签过的收据补上，收据编号可从记录确定。
        assert 7 in moved_by_id
        y = moved_by_id[7]
        assert y["signed"] is True
        assert y["old_page"] == 1 and y["new_page"] == 3
        assert y["move_type"] == "toward_last_page"
        assert y["filled_by"] == "receipt"
        assert y["evidence"][0]["refs"] == [receipt["receipt_id"]]
        assert rec["attribution"]["7"]["filled_by"] == "receipt"
        assert rec["coverage"][[c["id"] for c in rec["coverage"]].index(7)]["receipt_refs"] == [receipt["receipt_id"]]

        # 快照工件本身也留存了原排序与首批范围。
        snaps = client.get(f"/api/source/handover/snapshots", params={"query_id": qid}).json()["items"]
        assert snaps[0]["checksum"] == snap["checksum"]
        assert len(snaps[0]["order"]) == 401


class TestScopeIsolation:
    def test_changing_source_name_starts_new_scope_and_old_range_does_not_mix(self, client, source_401):
        with store.edit("source"):
            rows = store.rows("source")
            for row in rows[:60]:
                row["源名称"] = f"异名甲-{int(row['id']):04d}"
            for row in rows[60:120]:
                row["源名称"] = f"异名乙-{int(row['id']):04d}"

        qa = create_round(client, conditions={"源名称": "异名甲"}, fetch_first=True)
        qb = create_round(client, conditions={"源名称": "异名乙"}, fetch_first=True)
        qa_id, qb_id = qa["query_id"], qb["query_id"]
        assert qa_id != qb_id
        assert qa["total"] == 60 and qb["total"] == 60
        assert set(qa["scope_ids"]).isdisjoint(set(qb["scope_ids"]))
        for sid in qa["pages"]["1"]["ids"]:
            assert "异名甲" in store.find("source", sid)["源名称"]
        for sid in qb["pages"]["1"]["ids"]:
            assert "异名乙" in store.find("source", sid)["源名称"]

        # 把旧范围（甲）的编号同步进新清单（乙）必须被范围校验拒绝，清单保持空。
        foreign_ids = qa["scope_ids"][:3]
        mix = client.post(
            "/api/source/handover/checklist/sync",
            json={"query_id": qb_id, "source": "selection", "ids": foreign_ids},
        )
        assert mix.status_code == 409
        assert mix.json()["detail"]["code"] == "SCOPE_MISMATCH"
        assert set(mix.json()["detail"]["out_of_scope_ids"]) == set(foreign_ids)
        checklist_b = client.get(f"/api/source/handover/checklist/{qb_id}").json()
        assert checklist_b["verified_count"] == 0

        # 新清单只纳入乙范围本轮取到的编号。
        sync_b = client.post("/api/source/handover/checklist/sync", json={"query_id": qb_id})
        assert sync_b.status_code == 200
        assert sync_b.json()["verified_count"] == 60
        assert set(sync_b.json()["added"]) == set(qb["scope_ids"])

        # 旧查询号的续读范围仍属于甲，互不影响。
        state_a = client.get(f"/api/source/recovery/queries/{qa_id}").json()
        assert state_a["total"] == 60

        # 已有登记号仍可通过通用原件接口打开。
        open_resp = client.get(f"/api/source/{foreign_ids[0]}")
        assert open_resp.status_code == 200
        assert "异名甲" in open_resp.json()["源名称"]
        assert client.get("/api/source/999999").status_code == 404

    def test_generic_list_query_id_integration_and_plain_list(self, client, source_401):
        q = create_round(client, fetch_first=True)  # 建轮时已读第 1 页 200 条
        qid = q["query_id"]
        client.post("/api/source/recovery/faults", json={"page": 2, "times": 1, "query_id": qid})
        failed = client.get("/api/source", params={"page": 2, "size": 200, "query_id": qid})
        assert failed.status_code == 503
        ok = client.get("/api/source", params={"page": 2, "size": 200, "query_id": qid})
        assert ok.status_code == 200
        data = ok.json()
        assert data["query_id"] == qid
        assert len(data["items"]) == 200
        assert data["fetched_count"] == 400

        # 不带 query_id 的普通分页与单条原件接口保持原有契约。
        plain = client.get("/api/source", params={"page": 1, "size": 5})
        assert plain.status_code == 200
        assert plain.json()["total"] == 401
        assert len(plain.json()["items"]) == 5
        assert client.get("/api/source/1").status_code == 200


class TestFaultControl:
    def test_default_fault_and_clear(self, client, source_401):
        rule = client.post("/api/source/recovery/faults", json={}).json()
        assert rule["page"] == 2 and rule["status"] == 503 and rule["times"] == 1
        listed = client.get("/api/source/recovery/faults").json()["items"]
        assert any(r["fault_id"] == rule["fault_id"] for r in listed)
        cleared = client.delete("/api/source/recovery/faults").json()
        assert cleared["cleared"] >= 1
        assert client.get("/api/source/recovery/faults").json()["items"] == []


class TestResumeAndAliases:
    def test_resume_endpoint_continues_from_first_failed_page(self, client, source_401):
        q = create_round(client, fetch_first=True)
        qid = q["query_id"]
        # 单数故障别名也能注入。
        arm = client.post("/api/source/recovery/fault", json={"page": 2, "times": 1, "query_id": qid})
        assert arm.status_code == 200

        first_resume = client.get(f"/api/source/recovery/queries/{qid}/resume")
        assert first_resume.status_code == 503
        assert first_resume.json()["detail"]["page"] == 2

        second_resume = client.get(f"/api/source/recovery/queries/{qid}/resume")
        assert second_resume.status_code == 200
        assert second_resume.json()["resumed_page"] == 2
        assert second_resume.json()["ids"] == list(range(201, 401))

        third_resume = client.post(f"/api/source/recovery/queries/{qid}/resume")
        assert third_resume.status_code == 200
        assert third_resume.json()["resumed_page"] == 3
        assert third_resume.json()["ids"] == [401]

        done = client.get(f"/api/source/recovery/queries/{qid}/resume")
        assert done.status_code == 200
        assert done.json()["resumed_page"] is None

        # coverage 别名与 reconcile 等价。
        cov = client.get("/api/source/handover/coverage", params={"query_id": qid})
        assert cov.status_code == 200
        assert cov.json()["counts"]["round_read"] == 401

    def test_singular_artifact_aliases_and_top_level_query_route(self, client, source_401):
        q = client.post("/api/source/query-rounds", json={"size": 200})
        assert q.status_code == 200
        qid = q.json()["query_id"]
        snap = client.post("/api/source/handover/snapshot",
                           json={"query_id": qid, "order": list(range(1, 402)), "verified_ids": list(range(1, 201))})
        assert snap.status_code == 200
        rcpt = client.post("/api/source/handover/receipt",
                           json={"query_id": qid, "signed_ids": list(range(1, 201))})
        assert rcpt.status_code == 200
        sync = client.post(
            "/api/source/handover/checklist",
            json={"query_id": qid, "source": "receipt", "receipt_id": rcpt.json()["receipt_id"]},
        )
        assert sync.status_code == 200
        assert sync.json()["verified_count"] == 200
