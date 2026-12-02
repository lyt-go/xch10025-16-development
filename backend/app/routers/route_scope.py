"""路线范围协作接口：受限分区导出、资格申请、细范围领取、签收核对、核对提交。

主路径前缀 /api/route-scope；同时在 /api/migration_track/scope/* 与
/api/location_record/scope-* 下提供别名，便于沿用统一资源路由约定的
终端/测试脚本按业务模块访问。所有业务规则都在 app.services.route_scope。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Query
from fastapi.responses import JSONResponse, StreamingResponse

from app.services.route_scope import (
    DEFAULT_ROUND_KEY,
    ScopeRuleError,
    route_scope_service,
)

router = APIRouter(tags=["路线范围协作"])


def rule_error(exc: ScopeRuleError, status_code: int = 200) -> JSONResponse:
    """业务拒绝沿用仓库约定：HTTP 200 + {ok:false, code, message}。"""
    return JSONResponse(
        status_code=status_code,
        content={"ok": False, "code": exc.code, "message": exc.message, **exc.extra},
    )


def _body(body: dict[str, Any] | None, *keys: str) -> Any:
    body = body or {}
    for key in keys:
        value = body.get(key)
        if value is not None and str(value).strip() != "":
            return value
    return None


# ── 总览 / 重置 / 策略 ────────────────────────────────────────────────────
@router.get("/api/route-scope/state")
@router.get("/api/migration_track/scope/state")
def get_state() -> dict[str, Any]:
    """回看本轮全部申请、凭据、发放文件、签收与核对记录。"""
    return route_scope_service.state()


@router.post("/api/route-scope/reset")
@router.post("/api/migration_track/scope/reset")
def reset_fixture() -> dict[str, Any]:
    """恢复规范场景夹具（甲/乙/丙、两份申请、旧细件），供两条分支分别核对。"""
    return route_scope_service.reset_fixture()


@router.get("/api/route-scope/policy")
def get_policy() -> dict[str, Any]:
    return route_scope_service.policy()


@router.get("/api/route-scope/rounds/{round_key}")
def get_round(round_key: str) -> dict[str, Any]:
    catalog = route_scope_service.catalog(round_key)
    holder = route_scope_service.active_fine_grant(round_key)
    return {
        "ok": True,
        "round": catalog,
        "active_fine_holder": route_scope_service.grant_summary(holder) if holder else None,
    }


# ── 协作组与核对凭据 ─────────────────────────────────────────────────────
@router.post("/api/route-scope/groups")
def register_group(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        return route_scope_service.register_group(
            group_code=_body(body, "group_code", "group", "协作组", "组号"),
            group_name=_body(body, "group_name", "name", "组名"),
            aliases=body.get("aliases"),
            terminal=_body(body, "terminal", "终端"),
            south_permission=body.get("south_permission", "original"),
            reservation_no=_body(body, "reservation_no", "预约号"),
            field_verification_no=_body(body, "field_verification_no", "核验号"),
        )
    except ScopeRuleError as exc:
        return rule_error(exc)


@router.get("/api/route-scope/groups")
def list_groups() -> dict[str, Any]:
    return {"ok": True, "groups": route_scope_service.list_groups()}


@router.post("/api/route-scope/credentials")
def register_credential(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        return route_scope_service.register_credential(
            credential_no=_body(body, "credential_no", "credential", "凭据编号"),
            group_code=_body(body, "group_code", "group", "协作组", "协作组编号") or "",
            round_key=body.get("round_key", DEFAULT_ROUND_KEY),
            entitlement=_body(body, "entitlement", "precision", "资格精度") or "fine",
            status=body.get("status", "有效"),
            valid_until=_body(body, "valid_until", "有效期至"),
            note=_body(body, "note", "备注"),
        )
    except ScopeRuleError as exc:
        return rule_error(exc)


@router.get("/api/route-scope/credentials")
def list_credentials(group_code: str | None = Query(default=None)) -> dict[str, Any]:
    code = route_scope_service.normalize_group(group_code) if group_code else None
    return {"ok": True, "credentials": route_scope_service.list_credentials(code)}


# ── 协作申请 ──────────────────────────────────────────────────────────────
@router.post("/api/route-scope/applications")
@router.post("/api/migration_track/scope/applications")
def create_application(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        return route_scope_service.create_application(
            application_no=_body(body, "application_no", "application", "申请编号"),
            group_code=_body(body, "group_code", "group", "协作组", "协作组编号") or "",
            round_key=body.get("round_key", DEFAULT_ROUND_KEY),
            credential_no=_body(body, "credential_no", "credential", "凭据编号"),
            requested_precision=_body(body, "requested_precision", "precision", "申请精度") or "fine",
            reservation_no=_body(body, "reservation_no", "预约号"),
            field_verification_no=_body(body, "field_verification_no", "核验号"),
            note=_body(body, "note", "备注"),
            created_at=_body(body, "created_at"),
        )
    except ScopeRuleError as exc:
        return rule_error(exc)


@router.get("/api/route-scope/applications")
def list_applications(group_code: str | None = Query(default=None)) -> dict[str, Any]:
    code = route_scope_service.normalize_group(group_code) if group_code else None
    return {"ok": True, "applications": route_scope_service.list_applications(code)}


@router.get("/api/route-scope/applications/{application_no}")
def get_application(application_no: str) -> dict[str, Any]:
    for app in route_scope_service.list_applications():
        if app["application_no"] == application_no:
            return {"ok": True, "application": app}
    return JSONResponse(status_code=404, content={"ok": False, "code": "APPLICATION_NOT_FOUND",
                                                 "message": f"申请「{application_no}」不存在"})


# ── 细范围领取 / 冲突仲裁 / 幂等重试 ─────────────────────────────────────
@router.post("/api/route-scope/claims")
@router.post("/api/route-scope/claim")
@router.post("/api/migration_track/scope/claims")
@router.post("/api/migration_track/scope/claim")
def claim(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        return route_scope_service.claim(
            application_no=_body(body, "application_no", "application", "申请编号"),
            group_code=_body(body, "group_code", "group", "协作组", "协作组编号"),
            round_key=body.get("round_key", DEFAULT_ROUND_KEY),
            credential_no=_body(body, "credential_no", "credential", "凭据编号"),
            requested_precision=_body(body, "requested_precision", "precision", "申请精度") or "fine",
            idempotency_key=_body(body, "idempotency_key", "request_id", "request_id", "幂等键", "重试键"),
        )
    except ScopeRuleError as exc:
        return rule_error(exc)


@router.post("/api/route-scope/applications/{application_no}/retry")
@router.post("/api/migration_track/scope/applications/{application_no}/retry")
@router.post("/api/route-scope/retry")
def retry_claim(application_no: str | None = None,
                body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    no = application_no or _body(body, "application_no", "application", "申请编号")
    if not no:
        return rule_error(ScopeRuleError("APPLICATION_REQUIRED", "重试必须指定原申请编号 application_no"))
    try:
        return route_scope_service.retry_application(
            no,
            idempotency_key=_body(body, "idempotency_key", "request_id", "幂等键", "重试键"),
        )
    except ScopeRuleError as exc:
        return rule_error(exc)


# ── 发放文件（范围凭据）查询与下载 ────────────────────────────────────────
@router.get("/api/route-scope/grants")
def list_grants(
    group_code: str | None = Query(default=None),
    round_key: str | None = Query(default=None),
    precision: str | None = Query(default=None),
) -> dict[str, Any]:
    code = route_scope_service.normalize_group(group_code) if group_code else None
    grants = route_scope_service.list_grants(group_code=code, round_key=round_key, precision=precision)
    return {"ok": True, "grants": [route_scope_service.grant_summary(g) for g in grants]}


@router.get("/api/route-scope/grants/{grant_no}")
def get_grant(grant_no: str) -> dict[str, Any]:
    grant = route_scope_service.get_grant(grant_no)
    if grant is None:
        return JSONResponse(status_code=404, content={"ok": False, "code": "FILE_NOT_FOUND",
                                                      "message": f"发放文件「{grant_no}」不存在"})
    return {"ok": True, "grant": route_scope_service.grant_summary(grant),
            "file": route_scope_service.build_file_document(grant)}


@router.get("/api/route-scope/files/{file_no}")
def get_file(file_no: str) -> dict[str, Any]:
    try:
        return route_scope_service.get_file_document(file_no)
    except ScopeRuleError as exc:
        return JSONResponse(status_code=404, content={"ok": False, "code": exc.code, "message": exc.message})


@router.get("/api/route-scope/files/{file_no}/download")
def download_file(file_no: str, format: str = Query(default="json")) -> Any:
    try:
        doc = route_scope_service.get_file_document(file_no)
    except ScopeRuleError as exc:
        return JSONResponse(status_code=404, content={"ok": False, "code": exc.code, "message": exc.message})
    route_scope_service.record_download(file_no)
    if format.lower() in ("csv", "text/csv"):
        csv_text = route_scope_service.render_csv(doc)
        return StreamingResponse(
            iter([csv_text]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="route-scope-{file_no}.csv"'},
        )
    return JSONResponse(
        doc,
        headers={"Content-Disposition": f'attachment; filename="route-scope-{file_no}.json"'},
    )


# ── 受限路线分区导出/交付 ────────────────────────────────────────────────
@router.post("/api/route-scope/partition-deliveries")
@router.post("/api/route-scope/partitions/issue")
@router.post("/api/migration_track/scope/partitions/export")
def deliver_partition(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        return route_scope_service.deliver_partition(
            group_code=_body(body, "group_code", "group", "协作组", "协作组编号") or "",
            round_key=body.get("round_key", DEFAULT_ROUND_KEY),
            credential_no=_body(body, "credential_no", "credential", "凭据编号"),
            application_no=_body(body, "application_no", "application", "申请编号"),
        )
    except ScopeRuleError as exc:
        return rule_error(exc)


@router.get("/api/route-scope/partitions/export")
@router.get("/api/migration_track/scope/partitions/export")
def export_partitions(
    group_code: str = Query(..., description="协作组编号/名称（甲/甲组/GA 均可）"),
    round_key: str = Query(default=DEFAULT_ROUND_KEY),
    credential_no: str | None = Query(default=None),
    application_no: str | None = Query(default=None),
    format: str = Query(default="csv"),
) -> Any:
    try:
        outcome = route_scope_service.deliver_partition(
            group_code=group_code, round_key=round_key,
            credential_no=credential_no, application_no=application_no)
    except ScopeRuleError as exc:
        return rule_error(exc)
    doc = outcome["file"]
    if format.lower() in ("json",):
        return JSONResponse(
            doc,
            headers={"Content-Disposition": f'attachment; filename="route-partition-{doc["文件编号"]}.json"'},
        )
    csv_text = route_scope_service.render_csv(doc)
    return StreamingResponse(
        iter([csv_text]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="route-partition-{doc["文件编号"]}.csv"'},
    )


# ── 终端文件核对与签收 ───────────────────────────────────────────────────
@router.post("/api/route-scope/receipts/confirm")
@router.post("/api/route-scope/receipts")
@router.post("/api/migration_track/scope/receipts/confirm")
def confirm_receipt(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        return route_scope_service.confirm_receipt(
            file_no=_body(body, "file_no", "grant_no", "文件编号", "细件编号", "范围文件编号"),
            checksum=_body(body, "checksum", "校验和"),
            receipt_token=_body(body, "receipt_token", "签收令牌", "token"),
            file_content=body.get("file_content") or body.get("file"),
            group_code=_body(body, "group_code", "group", "协作组"),
            application_no=_body(body, "application_no", "application", "申请编号"),
            confirmed_by=_body(body, "confirmed_by", "签收人", "终端"),
            channel=body.get("channel", "terminal"),
        )
    except ScopeRuleError as exc:
        return rule_error(exc)


@router.get("/api/route-scope/receipts")
def list_receipts(grant_no: str | None = Query(default=None)) -> dict[str, Any]:
    return {"ok": True, "receipts": route_scope_service.list_receipts(grant_no)}


# ── 核对提交（逐点 / 分区），与位置记录联动 ─────────────────────────────
@router.post("/api/route-scope/checks")
@router.post("/api/location_record/scope-checks")
def submit_check(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        return route_scope_service.submit_check(
            check_type=_body(body, "check_type", "check", "核对类型") or "逐点核对",
            file_no=_body(body, "file_no", "grant_no", "文件编号", "细件编号", "范围文件编号"),
            application_no=_body(body, "application_no", "application", "申请编号"),
            group_code=_body(body, "group_code", "group", "协作组"),
            location_entry_ids=body.get("location_entry_ids", body.get("location_ids")),
            point_codes=body.get("point_codes", body.get("scope_codes")),
            remark=_body(body, "remark", "备注"),
            actor=_body(body, "actor", "核对人"),
        )
    except ScopeRuleError as exc:
        return rule_error(exc)


@router.get("/api/route-scope/checks")
def list_checks(group_code: str | None = Query(default=None),
                application_no: str | None = Query(default=None)) -> dict[str, Any]:
    code = route_scope_service.normalize_group(group_code) if group_code else None
    return {"ok": True, "checks": route_scope_service.list_checks(code, application_no)}


# ── 位置记录的分段分享视图（北段分区 / 细件逐点） ───────────────────────
@router.get("/api/route-scope/location-share")
@router.get("/api/location_record/scope-share")
def location_share(
    group_code: str = Query(..., description="协作组编号/名称"),
    segment: str = Query(default="north"),
    file_no: str | None = Query(default=None),
) -> Any:
    try:
        return route_scope_service.location_share(group_code=group_code, segment=segment, file_no=file_no)
    except ScopeRuleError as exc:
        return rule_error(exc)
