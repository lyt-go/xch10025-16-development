"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。"""
from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.schemas import ActionPayload, ActionResult, EntryPayload, PageResult
from app.services import service_for

router = APIRouter(prefix="/api", tags=["业务资源"])


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    return PageResult(items=items, total=total, page=page, size=size)


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)

    # 迁徙路线的“导出受限路线分区”复用统一导出入口：
    # /api/migration_track/export?scope=partition&group_code=甲组
    scope_mode = request.query_params.get("scope") or request.query_params.get("route_scope")
    if module == "migration_track" and scope_mode:
        from app.services.route_scope import ScopeRuleError, route_scope_service

        group_code = (
            request.query_params.get("group_code")
            or request.query_params.get("group")
            or request.query_params.get("协作组")
        )
        if not group_code:
            raise HTTPException(status_code=400, detail="受限路线分区导出必须提供 group_code（协作组）")
        round_key = request.query_params.get("round_key") or "JR2026-CO-REVIEW"
        is_fine = str(scope_mode).lower() in ("fine", "fine_scope", "细范围", "细件", "point", "逐点")
        try:
            if is_fine:
                # 细范围导出只渲染该组本轮已签收的细件，不借导出重复发放
                code = route_scope_service.normalize_group(group_code)
                grants = [
                    g for g in route_scope_service.list_grants(group_code=code, round_key=round_key,
                                                                precision="fine")
                    if g.get("status") == "signed"
                ]
                if not grants:
                    raise ScopeRuleError(
                        "FINE_NOT_RECEIVED",
                        "该协作组本轮尚无终端已签收的细范围文件，不能导出细件；请先完成领取与签收核对",
                    )
                doc = route_scope_service.build_file_document(grants[-1])
            else:
                outcome = route_scope_service.deliver_partition(
                    group_code=group_code,
                    round_key=round_key,
                    credential_no=request.query_params.get("credential_no"),
                    application_no=request.query_params.get("application_no"),
                )
                doc = outcome["file"]
            csv_text = route_scope_service.render_csv(doc)
        except ScopeRuleError as exc:
            raise HTTPException(status_code=409, detail={"code": exc.code, "message": exc.message}) from exc
        filename = f"route-scope-{doc['文件编号']}.csv"
        return StreamingResponse(
            iter([csv_text]), media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", *service.LIST_FIELDS, "status"])
    for item in items:
        values = [item.get("id"), *(item.get(field, "") for field in service.LIST_FIELDS),
                  item.get("status", "")]
        writer.writerow([
            "'" + str(value) if str(value or "").startswith(("=", "+", "-", "@")) else value
            for value in values
        ])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{module}.csv"'},
    )


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload) -> ActionResult:
    service = require_service(module)
    entry, missing = service.create_entry(payload.values)
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: int, payload: ActionPayload) -> ActionResult:
    service = require_service(module)
    context: dict[str, Any] = dict(payload.context or {})
    # 兼容把协作字段直接放在请求体顶层的调用方：顶层额外字段并入 context
    for key, value in payload.model_dump(exclude={"action", "remark", "context"}).items():
        if value is not None and key not in context:
            context[key] = value
    entry, message = service.run_action(
        entry_id, payload.action.strip(), context=context or None
    )
    return ActionResult(ok=entry is not None, message=message, entry=entry)
