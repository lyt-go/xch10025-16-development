"""迁徙路线领域服务：位置记录→迁徙路线→年度总结，L1链关键节点。
跨模块约束：追踪个体→位置记录(设备编号关联)或→tracking_device(佩戴对象)。

路线范围协作扩展：迁徙路线工作台新增受限路线分区导出与范围凭据领取/签收/
重试动作，全部裁定逻辑委托 app.services.route_scope，本服务只做模块适配。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.route_scope import ScopeRuleError, route_scope_service
from app.store import store


class MigrationTrackService(BaseModuleService):
    MODULE = "migration_track"
    ENTITY = "迁徙路径"
    LIST_FIELDS = ["追踪个体", "起点区域", "途经区域", "终点区域", "迁徙距离", "记录人", "记录时段", "备注说明"]
    REQUIRED_FIELDS = ["追踪个体", "起点区域", "途经区域"]
    STATUS_ORDER = ["待绘制", "已绘制", "已验证", "待更新"]
    ACTION_RULES = {"绘制路线": "已绘制", "验证路线": "已验证", "更新路线": "待更新"}
    NEGATIVE_ACTIONS = []

    CROSS_VALIDATE = {}
    ACTION_HOLD = {
        "action": "验证路线",
        "source": "tracking_device",
        "match_field": "备注说明",
        "source_status": "已回收",
        "message": "关联追踪设备已回收，无法验证路线，请先检查设备状态",
    }

    # 路线范围协作动作（经通用动作接口调用时由上下文传递申请/文件/组信息）
    SCOPE_WORKFLOW_ACTIONS = {
        "申请细范围", "领取细件", "领取细范围",
        "重试细件领取", "重试领取", "重试细范围领取",
        "签收范围文件", "文件签收核对",
        "导出受限路线分区", "导出路线分区",
        "查询范围凭据", "范围凭据状态",
    }

    def run_action(
        self,
        entry_id: int,
        action: str,
        context: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        if action in self.SCOPE_WORKFLOW_ACTIONS:
            return self._run_scope_workflow(entry_id, action, context or {})
        return super().run_action(entry_id, action, context)

    def _run_scope_workflow(
        self,
        entry_id: int,
        action: str,
        ctx: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"

        try:
            if action in ("申请细范围", "领取细件", "领取细范围"):
                if ctx.get("application_no"):
                    outcome = route_scope_service.claim(
                        application_no=ctx["application_no"],
                        idempotency_key=ctx.get("idempotency_key"),
                    )
                else:
                    app = route_scope_service.find_or_create_application(
                        group_code=ctx.get("group_code") or ctx.get("group") or "GA",
                        round_key=ctx.get("round_key", "JR2026-CO-REVIEW"),
                        credential_no=ctx.get("credential_no"),
                        requested_precision=ctx.get("requested_precision", "fine"),
                    )
                    outcome = route_scope_service.claim(
                        application_no=app["application_no"],
                        idempotency_key=ctx.get("idempotency_key"),
                    )
            elif action in ("重试细件领取", "重试领取", "重试细范围领取"):
                if not ctx.get("application_no"):
                    return None, "重试细件领取必须在 context 中提供原申请编号 application_no"
                outcome = route_scope_service.retry_application(
                    ctx["application_no"], idempotency_key=ctx.get("idempotency_key"))
            elif action in ("签收范围文件", "文件签收核对"):
                outcome = route_scope_service.confirm_receipt(
                    file_no=ctx.get("file_no") or ctx.get("文件编号"),
                    checksum=ctx.get("checksum"),
                    receipt_token=ctx.get("receipt_token"),
                    file_content=ctx.get("file_content"),
                    group_code=ctx.get("group_code") or ctx.get("group"),
                    application_no=ctx.get("application_no"),
                    confirmed_by=ctx.get("confirmed_by"),
                )
            elif action in ("导出受限路线分区", "导出路线分区"):
                outcome = route_scope_service.deliver_partition(
                    group_code=ctx.get("group_code") or ctx.get("group") or "GA",
                    round_key=ctx.get("round_key", "JR2026-CO-REVIEW"),
                    credential_no=ctx.get("credential_no"),
                    application_no=ctx.get("application_no"),
                )
            else:
                # 查询范围凭据：返回工作台总览快照
                outcome = {"ok": True, "message": "路线范围协作状态已读取", "state": route_scope_service.state()}
        except ScopeRuleError as exc:
            return None, exc.message

        # 把协作结果挂到路线记录的瞬时返回上（不落库污染业务行）
        entry["scope_result"] = outcome
        return entry, outcome.get("message", "路线范围协作操作已完成")

    def _run_action(self, entry_id: int, action: str):
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        track_animal = str(entry.get("追踪个体", ""))

        # ACTION_HOLD 校验 (base已处理，此处补充)
        if action == "验证路线":
            # 验证有足够位置数据支撑
            animal_parts = track_animal.split("#")
            if len(animal_parts) >= 2:
                animal_code = animal_parts[1].strip()
                loc_rows = store.rows("location_record")
                position_count = sum(1 for r in loc_rows if animal_code in str(r.get("备注说明", "")))
                if position_count < 3:
                    return None, f"追踪个体{track_animal}仅有{position_count}条位置数据，需至少3条方可验证迁徙路线"

            dist = str(entry.get("迁徙距离", ""))
            if dist in ("—", "待计算", ""):
                return None, "请先填写迁徙距离再验证路线"

            # 检查关联设备状态
            devs = store.rows("tracking_device")
            animal_name = animal_parts[0].strip() if animal_parts else ""
            linked_devs = [d for d in devs
                           if animal_name in str(d.get("佩戴对象", "")) or animal_code in str(d.get("备注说明", ""))]
            if linked_devs and any(d.get("status") == "已回收" for d in linked_devs):
                return None, "关联追踪设备已回收，历史路线可验证但请将设备状态更新为「已回收」"

        if action == "绘制路线":
            if not entry.get("记录时段"):
                return None, "请先填写记录时段再绘制路线"
            if str(entry.get("迁徙距离", "")) in ("—", "待计算", ""):
                return None, "请估算或计算迁徙距离后再绘制路线"

        entry["status"] = target
        entry["pending"] = target != "已验证"
        entry["abnormal"] = target == "待更新"
        return entry, f"{self.ENTITY}已{action}"

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in self.REQUIRED_FIELDS if not str(values.get(f, "")).strip()]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []