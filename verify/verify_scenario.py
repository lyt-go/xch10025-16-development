#!/usr/bin/env python3
"""路线范围协作场景的完整核对脚本（两条分支 + 幂等 + 并发 + 旧件保真）。

用法：
    cd /workspace/backend && .venv/bin/python /workspace/verify/verify_scenario.py

使用独立临时数据库，不污染 runtime/ 下的默认库。全部断言失败时进程退出码非 0。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TMP = tempfile.mkdtemp(prefix="rs-verify-")
os.environ["WORKBENCH_DB"] = str(Path(TMP) / "wb.sqlite3")
os.environ["ROUTE_SCOPE_DB"] = str(Path(TMP) / "rs.sqlite3")
sys.path.insert(0, "/workspace/backend")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.services.route_scope import route_scope_service as rs  # noqa: E402
from app.store import store  # noqa: E402

client = TestClient(app)

FAILS: list[str] = []
PASSES = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSES
    if cond:
        PASSES += 1
        print(f"  PASS  {name}")
    else:
        FAILS.append(f"{name} :: {detail}")
        print(f"  FAIL  {name} :: {detail}")


def post(path: str, payload: dict | None = None):
    r = client.post(path, json=payload or {})
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {"_raw": r.text, "_status": r.status_code}


def get(path: str):
    r = client.get(path)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {"_raw": r.text, "_status": r.status_code}


def reset():
    code, data = post("/api/route-scope/reset", {})
    assert code == 200 and data.get("ok") is True, data
    return data


def current_fine_grants():
    return rs.list_grants(round_key="JR2026-CO-REVIEW", precision="fine")


def grant_by_no(no: str):
    return rs.get_grant(no)


# ── 分支一：甲终端确实收到完整细件（签收回传丢失后用文件对账） ────────────
def branch_a_received() -> None:
    print("\n================ 分支一：甲已收到细件 ================")
    reset()

    app_a = "APP-JIA-CO-20261202-01"
    app_b = "APP-YI-CO-20261202-02"

    # 1) 甲凭预约申请并领取细范围；首笔请求带幂等键（模拟响应丢失）
    code, r1 = post("/api/route-scope/claims", {
        "application_no": app_a, "idempotency_key": "A-CLAIM-LOST-001"})
    check("甲首次领取 HTTP200 且 ok", code == 200 and r1.get("ok") is True, str(r1)[:300])
    check("甲领取结果为 fine_allocated", r1.get("code") == "fine_allocated", r1.get("code"))
    fs_a = r1["grant"]["grant_no"]
    check("甲取得细件编号且精度 fine", r1["file"]["precision"] == "fine" and fs_a.startswith("SCOPE-FINE-"), fs_a)
    check("细件含北段3个逐点", len(r1["file"]["范围内容"]["segments"][0]["fine_points"]) == 3,
          str(r1["file"]["范围内容"]["segments"][0].keys()))
    issued_a = r1["file"]["issued_at"]
    check("新细件发放时间为当前真实时间(2026-12-02)", issued_a.startswith("2026-12-02"), issued_a)
    check("细件携带校验和与签收令牌", bool(r1["file"].get("checksum")) and r1["file"].get("receipt_token", "").startswith("RSCP-"),
          str(r1["file"].get("checksum")))

    # 2) 首笔响应丢失：用同一申请 + 同一幂等键重试 → 同一份发放
    code, r2 = post("/api/route-scope/claims", {
        "application_no": app_a, "idempotency_key": "A-CLAIM-LOST-001"})
    check("同键重试返回同一细件", r2.get("ok") and r2["grant"]["grant_no"] == fs_a,
          f"{r2.get('grant',{}).get('grant_no')} != {fs_a}")
    check("重试标记 replayed/idempotent_replay", r2.get("replayed") is True and r2.get("code") == "idempotent_replay",
          f"replayed={r2.get('replayed')} code={r2.get('code')}")

    # 3) 仅按原申请号重试（不带键）也幂等
    code, r3 = post(f"/api/route-scope/applications/{app_a}/retry", {})
    check("原申请重试仍返回同一细件", r3.get("grant", {}).get("grant_no") == fs_a, str(r3)[:200])
    check("本轮有效细范围发放只有一份", len(current_fine_grants()) == 1,
          str([(g["grant_no"], g["status"]) for g in current_fine_grants()]))
    check("甲申请的 claim 发放只有一条",
          len([g for g in rs.list_grants() if g.get("application_no") == app_a and g.get("source") == "claim"]) == 1)

    # 4) 甲终端下载完整细件（文件字节实际到达终端；工作台只记录下载）
    r = client.get(f"/api/route-scope/files/{fs_a}/download")
    check("细件下载 200 JSON", r.status_code == 200 and "application/json" in r.headers.get("content-type", ""),
          f"{r.status_code} {r.text[:120]}")
    dl_doc = r.json()
    check("下载文件校验和与发放一致", dl_doc["checksum"] == rs.get_grant(fs_a)["checksum"])
    g_after_dl = grant_by_no(fs_a)
    check("下载后状态为 downloaded（生成≠签收）", g_after_dl["status"] == "downloaded", g_after_dl["status"])
    check("下载计数=1", g_after_dl["download_count"] == 1, str(g_after_dl["download_count"]))

    r_csv = client.get(f"/api/route-scope/files/{fs_a}/download?format=csv")
    check("细件 CSV 导出含逐点行", r_csv.status_code == 200 and "逐点" in r_csv.text and "FP-N-03" in r_csv.text,
          r_csv.text[:120])

    # 5) 早前丢失的签收回传：终端用收到的文件核对并补登签收
    code, rc = post("/api/route-scope/receipts/confirm", {
        "file_no": fs_a, "checksum": dl_doc["checksum"], "confirmed_by": "甲终端"})
    check("文件核对签收成功", code == 200 and rc.get("ok") is True and rc["receipt"]["receipt_no"].startswith("RCV-"),
          str(rc)[:300])
    check("签收后细件状态 signed", grant_by_no(fs_a)["status"] == "signed")
    receipt_no_a = rc["receipt"]["receipt_no"]

    # 重复签收幂等
    code, rc2 = post("/api/route-scope/receipts/confirm", {
        "file_no": fs_a, "checksum": dl_doc["checksum"]})
    check("重复签收返回原签收记录", rc2.get("replayed") is True and rc2["receipt"]["receipt_no"] == receipt_no_a,
          str(rc2)[:200])

    # 伪造校验和必须被拒（文件不符不能签收）
    code, bad = post("/api/route-scope/receipts/confirm",
                     {"file_no": fs_a, "checksum": "0" * 64})
    check("篡改/错误校验和被拒绝", bad.get("ok") is False and bad.get("code") == "RECEIPT_PROOF_MISMATCH",
          str(bad)[:200])

    # 6) 甲进入位置记录提交逐点复核（专用核对接口，关联位置 1/2/3）
    code, chk = post("/api/route-scope/checks", {
        "check_type": "逐点核对", "file_no": fs_a, "application_no": app_a,
        "group_code": "甲组", "location_entry_ids": [1, 2, 3], "actor": "甲协作员"})
    check("甲逐点核对提交成功", chk.get("ok") is True and chk["check"]["check_type"] == "逐点核对", str(chk)[:300])
    check("逐点核对回写位置记录 [1,2,3]", chk.get("annotated_location_ids") == [1, 2, 3],
          str(chk.get("annotated_location_ids")))
    loc1 = next(r for r in store.rows("location_record") if r["id"] == 1)
    check("位置记录1被标记 scope_point_verified", loc1.get("scope_point_verified") is True
          and any(c["check_no"] == chk["check"]["check_no"] for c in loc1.get("scope_checks", [])))

    # 6b) 经通用动作接口在位置记录行上提交逐点（context 携带细件编号）
    code, act = post("/api/location_record/1/actions", {
        "action": "逐点核对",
        "context": {"file_no": fs_a, "application_no": app_a, "group_code": "甲"}})
    check("通用位置动作「逐点核对」成功", code == 200 and act.get("ok") is True, str(act)[:300])

    # 6c) 甲对范围外位置（丹顶鹤点 id=7）做逐点 → 范围不符拒绝
    code, act_out = post("/api/location_record/7/actions", {
        "action": "逐点核对",
        "context": {"file_no": fs_a, "application_no": app_a, "group_code": "GA"}})
    check("范围外位置逐点被拒绝", act_out.get("ok") is False and "范围" in act_out.get("message", ""),
          str(act_out)[:200])

    # 7) 乙从原申请重试细件领取 → 冲突仲裁，只取得北段分区
    code, rb = post(f"/api/route-scope/applications/{app_b}/retry", {})
    check("乙重试返回 ok", rb.get("ok") is True, str(rb)[:300])
    check("乙重试结果为 partition_conflict", rb.get("code") == "partition_conflict", rb.get("code"))
    pb_b = rb["grant"]["grant_no"]
    check("乙取得的是分区文件（非细件）", rb["file"]["precision"] == "partition"
          and pb_b.startswith("SCOPE-PART-"), pb_b)
    check("冲突消息指明细范围归属甲", fs_a in rb["message"] and "甲" in rb["message"], rb.get("message", ""))
    check("乙没有任何 fine 发放", not [g for g in rs.list_grants(group_code="GB", round_key="JR2026-CO-REVIEW", precision="fine")])

    # 乙再次重试 → 同一份分区发放（不新增）
    code, rb2 = post(f"/api/route-scope/applications/{app_b}/retry", {"idempotency_key": "B-RETRY-1"})
    check("乙二次重试幂等返回同一分区件", rb2["grant"]["grant_no"] == pb_b and rb2.get("replayed") is True,
          f"{rb2.get('grant',{}).get('grant_no')} vs {pb_b}")
    check("乙申请 claim 发放只有一条",
          len([g for g in rs.list_grants() if g.get("application_no") == app_b and g.get("source") == "claim"]) == 1)

    # 8) 乙签收分区件并办理分区核对
    b_doc = get(f"/api/route-scope/files/{pb_b}")[1]
    # get() 对 JSON 可用；下载用 client
    bdl = client.get(f"/api/route-scope/files/{pb_b}/download").json()
    code, brc = post("/api/route-scope/receipts/confirm",
                     {"file_no": pb_b, "checksum": bdl["checksum"], "confirmed_by": "乙终端"})
    check("乙分区件签收成功", brc.get("ok") is True, str(brc)[:200])
    code, bchk = post("/api/route-scope/checks", {
        "check_type": "分区核对", "file_no": pb_b, "application_no": app_b, "group_code": "乙组"})
    check("乙分区核对提交成功", bchk.get("ok") is True and bchk["check"]["check_type"] == "分区核对", str(bchk)[:200])

    # 9) 乙用分区件编号办逐点 → 精度不符拒绝
    code, bpoint = post("/api/route-scope/checks", {
        "check_type": "逐点核对", "file_no": pb_b, "application_no": app_b, "group_code": "GB"})
    check("乙用分区件办逐点被拒(PRECISION_MISMATCH)",
          bpoint.get("ok") is False and bpoint.get("code") == "PRECISION_MISMATCH", str(bpoint)[:200])

    # 9b) 乙试图拿甲的细件编号办核对（组/申请不绑定）→ 拒绝
    code, steal = post("/api/route-scope/checks", {
        "check_type": "逐点核对", "file_no": fs_a, "application_no": app_b, "group_code": "GB"})
    check("乙不能用甲申请上的细件编号", steal.get("ok") is False, str(steal)[:200])

    # 10) 丙组凭据无细范围资格 → 只拿北段分区，且分区件不含逐点
    app_c = "APP-BING-CO-20261202-03"
    code, rc = post(f"/api/route-scope/applications/{app_c}/retry", {})
    check("丙领取结果 partition_entitlement", rc.get("code") == "partition_entitlement", rc.get("code"))
    pc = rc["file"]
    north = pc["范围内容"]["segments"][0]
    check("丙分区件北段无逐点清单", north["fine_points"] == [] and len(north["partition_items"]) == 2,
          str(north.keys()))
    south = pc["范围内容"]["segments"][1]
    check("南段按原许可仍包含分区资料", len(south["partition_items"]) == 2, str(south))

    # 11) 位置分享视图：默认分区聚合；持甲已签收细件可看逐点
    code, ls0 = get("/api/route-scope/location-share?group_code=甲组&segment=north")
    check("北段默认分区视图 mode=partition", ls0.get("mode") == "partition"
          and ls0["zones"][0]["location_count"] == 3 and ls0["exact_points"] is None, str(ls0)[:300])
    code, ls1 = get(f"/api/route-scope/location-share?group_code=GA&segment=north&file_no={fs_a}")
    check("持已签收细件可取北段逐点(3点)", ls1.get("mode") == "point" and len(ls1["exact_points"]) == 3
          and ls1["exact_points"][0]["location_row"]["设备编号"] == "GPS-CLA-001", str(ls1)[:300])
    code, ls2 = get(f"/api/route-scope/location-share?group_code=GB&segment=north&file_no={pb_b}")
    check("分区件不能读取逐点", ls2.get("ok") is False and ls2.get("code") == "PRECISION_MISMATCH", str(ls2)[:200])

    # 12) 通用迁徙路线动作适配器（重试）
    code, act = post("/api/migration_track/1/actions", {
        "action": "重试细件领取", "context": {"application_no": app_b}})
    check("迁徙路线通用动作重试乙申请 ok", act.get("ok") is True
          and act["entry"]["scope_result"]["grant"]["grant_no"] == pb_b, str(act)[:300])

    # 13) 旧件保真：时间/精度/校验和不被后续操作改变
    old_no = "SCOPE-FINE-20260618-JIA-01"
    old = grant_by_no(old_no)
    check("旧细件保留真实发放时间 2026-06-18", old["issued_at"] == "2026-06-18T10:05:00+08:00", old["issued_at"])
    check("旧细件精度仍为 fine 且已签收", old["precision"] == "fine" and old["status"] == "signed")
    code, olddoc = get(f"/api/route-scope/files/{old_no}")
    check("旧件文档时间精度不变", olddoc["发放时间"] == "2026-06-18T10:05:00+08:00" and olddoc["precision"] == "fine")
    old_csv = client.get(f"/api/route-scope/files/{old_no}/download?format=csv").text
    check("旧件 CSV 仍带旧发放时间", "2026-06-18T10:05:00+08:00" in old_csv and "FP-N-01" in old_csv)
    check("本轮+旧轮细范围发放总数=2（旧件1 + 甲1）",
          len([g for g in rs.list_grants(precision="fine")]) == 2,
          str([(g["grant_no"], g["round_key"]) for g in rs.list_grants(precision="fine")]))

    # 14) 经统一导出入口的分区导出桥接
    r = client.get("/api/migration_track/export?scope=partition&group_code=乙组")
    check("通用 export 桥接导出乙分区 CSV", r.status_code == 200 and "分区" in r.text and pb_b in r.text,
          f"{r.status_code} {r.text[:150]}")


# ── 分支二：甲实际上只收到分区件 ──────────────────────────────────────────
def branch_a_partition_only() -> None:
    print("\n================ 分支二：甲只收到分区件 ================")
    reset()

    app_a = "APP-JIA-CO-20261202-01"
    app_b = "APP-YI-CO-20261202-02"

    # 甲的细范围领取在服务端生成了细件（名额被甲占用），但甲终端实际只拿到分区件
    code, ca = post("/api/route-scope/claims", {"application_no": app_a, "idempotency_key": "A2-CLAIM"})
    fs_a = ca["grant"]["grant_no"]
    check("甲申请生成细件记录", ca.get("code") == "fine_allocated" and fs_a.startswith("SCOPE-FINE-"), str(ca)[:200])
    check("细件此时仅 issued（无签收）", grant_by_no(fs_a)["status"] == "issued")

    # 甲终端实际导出并签收的是分区文件
    code, dp = post("/api/route-scope/partition-deliveries", {"group_code": "甲组"})
    check("甲取得分区交付件", dp.get("ok") and dp["file"]["precision"] == "partition", str(dp)[:200])
    pa_a = dp["grant"]["grant_no"]
    pdoc = client.get(f"/api/route-scope/files/{pa_a}/download").json()
    code, rcp = post("/api/route-scope/receipts/confirm",
                     {"file_no": pa_a, "checksum": pdoc["checksum"], "confirmed_by": "甲终端"})
    check("甲实际签收的是分区件", rcp.get("ok") and rcp["verified_precision"] == "partition", str(rcp)[:200])
    check("甲分区件状态 signed", grant_by_no(pa_a)["status"] == "signed")

    # 甲不能用同一个申请上的细件编号办理逐点（细件未实际签收）
    code, deny1 = post("/api/route-scope/checks", {
        "check_type": "逐点核对", "file_no": fs_a, "application_no": app_a, "group_code": "甲"})
    check("甲用同申请细件编号办逐点被拒(FINE_NOT_RECEIVED)",
          deny1.get("ok") is False and deny1.get("code") == "FINE_NOT_RECEIVED", str(deny1)[:300])
    check("拒绝理由点明生成≠收到签收", "生成" in deny1.get("message", "") and "签收" in deny1.get("message", ""),
          deny1.get("message", ""))

    # 经位置记录通用动作同样被拒
    code, deny2 = post("/api/location_record/1/actions", {
        "action": "逐点核对",
        "context": {"file_no": fs_a, "application_no": app_a, "group_code": "GA"}})
    check("位置记录动作中细件逐点同样被拒", deny2.get("ok") is False, str(deny2)[:200])

    # 用分区件编号办逐点 → 精度不符
    code, deny3 = post("/api/route-scope/checks", {
        "check_type": "逐点核对", "file_no": pa_a, "application_no": app_a, "group_code": "GA"})
    check("甲用分区件办逐点被拒(PRECISION_MISMATCH)",
          deny3.get("ok") is False and deny3.get("code") == "PRECISION_MISMATCH", str(deny3)[:200])

    # 甲可凭实际签收的分区件办理分区核对
    code, okp = post("/api/route-scope/checks", {
        "check_type": "分区核对", "file_no": pa_a, "application_no": app_a, "group_code": "甲组"})
    check("甲分区核对可提交", okp.get("ok") is True, str(okp)[:200])

    # 乙从原申请重试：工作台未收到甲细件签收，但不能因此把细范围重发给乙
    code, rb = post(f"/api/route-scope/applications/{app_b}/retry", {})
    check("乙重试成功", rb.get("ok") is True, str(rb)[:200])
    check("乙重试结果仍是 partition_conflict（不补发细件）",
          rb.get("code") == "partition_conflict" and rb["file"]["precision"] == "partition",
          f"code={rb.get('code')} precision={rb.get('file',{}).get('precision')}")
    pb_b = rb["grant"]["grant_no"]
    check("本轮仍只有甲那一份细范围发放（哪怕其未签收）",
          len(current_fine_grants()) == 1 and current_fine_grants()[0]["grant_no"] == fs_a,
          str([(g["grant_no"], g["status"]) for g in current_fine_grants()]))
    check("乙拿到的是北段分区件", pb_b.startswith("SCOPE-PART-"))

    # 乙幂等重试不产生新发放
    code, rb2 = post(f"/api/route-scope/applications/{app_b}/retry", {})
    check("乙再重试返回同一分区件", rb2["grant"]["grant_no"] == pb_b and rb2.get("replayed") is True)
    check("全库本轮 fine claim 发放仅 1 份",
          len([g for g in rs.list_grants(round_key="JR2026-CO-REVIEW", precision="fine",
                                          ) if g.get("source") == "claim"]) == 1)

    # 乙签收分区并可分区核对；乙逐点被拒
    bdl = client.get(f"/api/route-scope/files/{pb_b}/download").json()
    post("/api/route-scope/receipts/confirm", {"file_no": pb_b, "checksum": bdl["checksum"]})
    code, bchk = post("/api/route-scope/checks",
                      {"check_type": "分区核对", "file_no": pb_b, "group_code": "乙组"})
    check("乙分区核对成功", bchk.get("ok") is True, str(bchk)[:200])
    code, bp = post("/api/route-scope/checks",
                    {"check_type": "逐点核对", "file_no": pb_b, "group_code": "GB"})
    check("乙逐点被拒", bp.get("ok") is False and bp.get("code") == "PRECISION_MISMATCH", str(bp)[:200])

    # 状态回看：甲乙各自申请的结论清晰可查
    st = get("/api/route-scope/state")[1]
    outcomes = {a["application_no"]: (a.get("claim_outcome") or {}).get("result") for a in st["applications"]}
    check("甲申请结论 fine_allocated（发放记录）", outcomes[app_a] == "fine_allocated", str(outcomes))
    check("乙申请结论 partition_conflict", outcomes[app_b] == "partition_conflict", str(outcomes))
    check("分支二成功核对均为分区核对（甲、乙各一），无任何成功逐点",
          [(c["group_code"], c["check_type"]) for c in st["checks"]].count(("GA", "分区核对")) == 1
          and [(c["group_code"], c["check_type"]) for c in st["checks"]].count(("GB", "分区核对")) == 1
          and all(c["check_type_code"] != "fine" for c in st["checks"]),
          str([(c["group_code"], c["check_type"]) for c in st["checks"]]))


# ── 并发与首笔丢失幂等（服务层直接压测 SQLite 唯一约束） ──────────────────
def concurrency_idempotency() -> None:
    print("\n================ 并发领取 / 响应丢失幂等 ================")
    reset()

    # 同一申请 10 个并发领取（同一幂等键）→ 只生成一份
    def claim_same(_):
        try:
            return rs.claim(application_no="APP-JIA-CO-20261202-01",
                            idempotency_key="CONC-SAME-KEY")
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": repr(exc)}

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(claim_same, range(10)))
    nos = {r.get("grant", {}).get("grant_no") for r in results if r.get("ok")}
    check("并发同申请同键全部成功且编号唯一", len(nos) == 1 and all(r.get("ok") for r in results),
          f"nos={nos} results={[(r.get('code'), r.get('replayed'), r.get('error')) for r in results]}")
    check("并发后甲申请 claim 发放仅 1 条",
          len([g for g in rs.list_grants()
               if g.get("application_no") == "APP-JIA-CO-20261202-01" and g.get("source") == "claim"]) == 1)

    # 甲乙两个申请同时领取（无键）→ 恰好一份 fine，另一份 partition
    reset()
    def claim_a(_):
        return rs.claim(application_no="APP-JIA-CO-20261202-01")
    def claim_b(_):
        return rs.claim(application_no="APP-YI-CO-20261202-02")
    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(claim_a, 0)
        fb = pool.submit(claim_b, 0)
        ra, rb = fa.result(), fb.result()
    fine_round = current_fine_grants()
    check("并发仲裁后本轮恰好一份细范围", len(fine_round) == 1, str([(g["grant_no"], g["group_code"]) for g in fine_round]))
    precs = sorted([ra["file"]["precision"], rb["file"]["precision"]])
    check("两个申请一个 fine 一个 partition", precs == ["fine", "partition"], str(precs))
    check("失败方 code 为 conflict/entitlement",
          (ra["code"] if ra["file"]["precision"] == "partition" else rb["code"]) == "partition_conflict")

    # 全新申请 + 客户端重试键：首笔“响应丢失”后用新键重试但同申请 → 仍一份
    created = rs.create_application(group_code="GC", requested_precision="partition_only",
                                   credential_no="CRED-BING-PART-2026")
    app_c2 = created["application"]["application_no"]
    o1 = rs.claim(application_no=app_c2, idempotency_key="C2-K1")
    o2 = rs.claim(application_no=app_c2, idempotency_key="C2-K2")  # 键不同但申请相同
    check("同申请不同幂等键重试仍返回首份", o1["grant"]["grant_no"] == o2["grant"]["grant_no"]
          and o2.get("replayed") is True)


def main() -> int:
    branch_a_received()
    branch_a_partition_only()
    concurrency_idempotency()
    print(f"\n================ 结果：{PASSES} 通过 / {len(FAILS)} 失败 ================")
    for f in FAILS:
        print("FAILED:", f)
    print("临时数据库目录:", TMP)
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
