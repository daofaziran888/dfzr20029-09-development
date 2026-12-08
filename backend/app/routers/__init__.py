"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import source_recovery
from app.routers import resource
from app.routers import sentiment_api

# 信息源恢复路由带有 /api/source/recovery|handover 等多段固定路径，
# 先于通用资源路由注册，避免被 /api/{module}/{entry_id} 的参数匹配抢先。
ROUTERS = [source_recovery, resource, sentiment_api]
