"""位置记录领域服务：设备→位置数据，是L1链中间节点，清洗后供迁徙路线绘制和数据分析使用。
跨模块约束：设备编号→tracking_device(设备编号，已部署/信号正常)。

路线范围协作扩展：北段位置记录改为只可按分区分享；「逐点核对」必须凭
终端已签收、精度为 fine 且属于同一申请的细范围文件编号；「分区核对」
凭已签收的分区/细范围文件办理。规则统一在 route_scope 服务中裁定。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.route_scope import ScopeRuleError, route_scope_service
from app.store import store


class LocationRecordService(BaseModuleService):
    MODULE = "location_record"
    ENTITY = "位置数据"
    LIST_FIELDS = ["设备编号", "经纬度", "海拔高度", "移动速度", "温度读数", "记录时间", "数据来源", "备注说明"]
    REQUIRED_FIELDS = ["设备编号", "经纬度", "海拔高度"]
    STATUS_ORDER = ["已接收", "已清洗", "已标注", "异常数据"]
    ACTION_RULES = {"清洗数据": "已清洗", "标注异常": "已标注", "重采样数据": "异常数据"}
    NEGATIVE_ACTIONS = ["重采样数据"]

    # 路线范围核对动作：不改变位置记录的清洗状态，而是回写核对凭据引用
    SCOPE_CHECK_ACTIONS = {"逐点核对": "point", "逐点复核": "point", "分区核对": "partition", "分区复核": "partition"}

    CROSS_VALIDATE = {
        "设备编号": ("tracking_device", "设备编号", ["已部署", "信号正常"]),
    }

    def run_action(
        self,
        entry_id: int,
        action: str,
        context: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        if action in self.SCOPE_CHECK_ACTIONS:
            return self._run_scope_check(entry_id, action, context or {})
        return super().run_action(entry_id, action, context)

    def _run_scope_check(
        self,
        entry_id: int,
        action: str,
        context: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"

        ctx = dict(context)
        # 通用动作挂在具体位置行上：默认把该行纳入本次核对范围
        ids = list(ctx.get("location_entry_ids") or ctx.get("location_ids") or [])
        try:
            id_list = [int(i) for i in ids]
        except (TypeError, ValueError):
            id_list = []
        if entry_id not in id_list:
            id_list.append(entry_id)

        try:
            result = route_scope_service.submit_check(
                check_type=action,
                file_no=ctx.get("file_no") or ctx.get("grant_no")
                or ctx.get("文件编号") or ctx.get("细件编号") or ctx.get("范围文件编号"),
                application_no=ctx.get("application_no") or ctx.get("申请编号"),
                group_code=ctx.get("group_code") or ctx.get("group") or ctx.get("协作组"),
                location_entry_ids=id_list,
                point_codes=ctx.get("point_codes") or ctx.get("scope_codes"),
                remark=ctx.get("remark"),
                actor=ctx.get("actor") or ctx.get("核对人"),
            )
        except ScopeRuleError as exc:
            return None, exc.message

        updated = self.get_entry(entry_id) or entry
        check = result["check"]
        updated["last_scope_check_no"] = check["check_no"]
        updated["last_scope_check_type"] = check["check_type"]
        return updated, result["message"]

    def _run_action(self, entry_id: int, action: str):
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        dev_code = str(entry.get("设备编号", ""))
        speed_raw = str(entry.get("移动速度", "0")).replace("km/h", "").strip()

        if action == "清洗数据":
            # 速度合理性检查
            try:
                speed_val = float(speed_raw)
            except ValueError:
                entry["status"] = "异常数据"
                entry["pending"] = False
                entry["abnormal"] = True
                return entry, "移动速度格式异常，已自动标记为异常数据"
            if speed_val > 80:
                return None, f"移动速度{speed_val}km/h异常（超过80km/h），请标注异常或人工核验后重新清洗"
            if speed_val < 0:
                return None, f"移动速度{speed_val}km/h为负值异常，请检查数据源"

        if action == "标注异常":
            if not str(entry.get("备注说明", "")).strip():
                return None, "标注异常时必须填写异常说明到备注字段"

        if action == "重采样数据":
            # 重采样归为异常数据
            entry["abnormal"] = True
            entry["pending"] = False

        entry["status"] = target
        entry["pending"] = target not in ("已标注", "异常数据")
        return entry, f"{self.ENTITY}已{action}"

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in self.REQUIRED_FIELDS if not str(values.get(f, "")).strip()]
        if missing:
            return None, missing
        validation_errors = self._run_cross_validation(values)
        if validation_errors:
            return None, validation_errors
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []