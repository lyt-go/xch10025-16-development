"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。

route_scope 的具体路径（/api/route-scope/* 与 /api/migration_track/scope/*）
必须先于通用资源路由 /api/{module}/{entry_id} 注册，避免
/api/route-scope/state 这类单段路径被通用详情路由按 int entry_id 截获。
"""
from __future__ import annotations

from app.routers import route_scope, resource, cross_module

ROUTERS = [route_scope, resource, cross_module]
