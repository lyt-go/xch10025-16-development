# 野生动物追踪与研究系统

生态学家、野外考察队员和数据分析师共同追踪野生动物活动轨迹，记录行为观测数据，分析种群迁徙规律后按研究周期汇总报告。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 物种登记 | `species_register` | 物种档案 | 物种名称、保护等级、分布区域 |
| 追踪设备 | `tracking_device` | 设备档案 | 设备编号、设备类型、佩戴对象 |
| 位置记录 | `location_record` | 位置数据 | 设备编号、经纬度、海拔高度 |
| 行为观测 | `behavior_observe` | 观测记录 | 观测对象、行为类型、起止时间 |
| 栖息地调查 | `habitat_survey` | 调查数据 | 调查区域、植被类型、水源距离 |
| 种群普查 | `population_census` | 普查记录 | 普查区域、目标物种、调查方法 |
| 迁徙路线 | `migration_track` | 迁徙路径 | 追踪个体、起点区域、途经区域 |
| 救护记录 | `rescue_record` | 救护档案 | 救护对象、发现地点、伤病情況 |
| 遗传样本 | `genetic_sample` | 样本档案 | 样本编号、来源个体、样本类型 |
| 巡护记录 | `patrol_record` | 巡护日志 | 巡护路线、巡护人员、发现情况 |
| 影像档案 | `photo_archive` | 影像记录 | 拍摄对象、拍摄地点、影像类型 |
| 研究成果 | `research_output` | 研究产出 | 成果标题、研究主题、作者团队 |
| 威胁评估 | `threat_assessment` | 评估报告 | 评估对象、威胁类别、威胁程度 |
| 装备管理 | `equipment_mgmt` | 装备档案 | 装备名称、装备类型、购入日期 |
| 公众宣教 | `public_education` | 宣教资料 | 资料名称、宣教主题、目标受众 |
| 合作项目 | `cooperation_project` | 项目档案 | 项目名称、合作机构、项目周期 |
| 数据分析 | `data_analysis` | 分析记录 | 分析主题、数据来源、分析方法 |
| 年度总结 | `annual_summary` | 总结报告 | 报告年份、覆盖物种、主要发现 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 路线范围协作（受限路线分区 / 细范围凭据）

迁徙路线模块新增“受限路线分区导出 + 按协作资格交付路线范围凭据”能力，
实现位于 `backend/app/services/route_scope.py`（`rs_*` 表，与业务库同 sqlite 文件）
与 `backend/app/routers/route_scope.py`；前端入口为侧边栏「路线范围协作」
（`frontend/src/views/RouteScopeView.vue`，路由 `/route-scope`）。

业务规则与题述情形一一对应：

- **范围分级**：本轮共同复核 `JR2026-CO-REVIEW` 绑定 `migration_track#1`（藏羚羊#A034）。
  北段（`north`）位置记录只可按分区分享（`partition_only`，分区 `N-P1/N-P2`），
  完整细范围含 3 个确切逐点（`FP-N-01..03`，关联 `location_record#1..3`）；
  南段（`south`）按各组原有许可（`original_permission`）照常提供。
- **资格与冲突**：甲组（`GA`，已预约 `RSV-JIA-20261125-01`）与乙组（`GB`，
  已完成独立现场核验 `FV-YI-20261201-07`）各持有效 `fine_scope` 凭据并同时申请；
  同一轮次完整细范围只允许**一份有效发放**（sqlite 部分唯一索引 + `BEGIN IMMEDIATE` 仲裁）。
  先完成领取的一组取得 `fine` 件，另一组的重试/领取只得到北段 `partition` 件；
  凭据仅含分区资格的申请（丙组）同样只拿北段分区。
- **生成 ≠ 到手，签收以文件为准**：领取只生成发放件（`issued`），下载仅记录
  `downloaded`；终端必须用实际收到文件的 `checksum`/`receipt_token` 调用签收核对，
  通过后才置 `signed`。工作台未收到签收不能把细范围重发给另一组。
- **精度—凭据—核对范围相符**：`逐点核对` 仅接受同申请、已 `signed`、精度 `fine`
  且点位在文件清单内的文件编号；分区件/未签收细件一律拒绝（`PRECISION_MISMATCH`、
  `FINE_NOT_RECEIVED`、`SCOPE_OUT_OF_RANGE` 等稳定错误码）。`分区核对` 接受已签收的
  `partition`/`fine` 文件。核对结果回写 `location_record` 行的 `scope_checks` 标记。
- **幂等**：领取/重试按申请号与 `idempotency_key` 去重；首笔响应丢失后的重试
  只返回同一份发放（同 `grant_no`、同 `issued_at`），并发下也只有一份有效细范围。
- **旧件保真**：早前合法取得的细件 `SCOPE-FINE-20260618-JIA-01` 固定保留
  `2026-06-18T10:05:00+08:00` 真实发放时间与 `fine` 精度及校验和，所有读取/下载
  均返回原记录；新发放一律使用新编号与当前时间，不存在回填或冒用旧件编号的路径。

主要接口（业务拒绝统一返回 HTTP 200 + `{ok:false,code,message}`）：

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/route-scope/state` | 回看轮次策略、组、凭据、申请结论、发放文件、签收、核对、审计（别名 `/api/migration_track/scope/state`） |
| `POST /api/route-scope/reset` | 恢复规范场景夹具，供两条分支分别核对 |
| `POST /api/route-scope/applications` | 登记协作申请（也可直接用夹具中的 `APP-JIA/APP-YI/APP-BING-CO-20261202-*`） |
| `POST /api/route-scope/claims` | 领取细范围（`application_no` 或 `group_code`；支持 `idempotency_key`） |
| `POST /api/route-scope/applications/{no}/retry` | 乙从原申请重试，幂等返回当前结论 |
| `POST /api/route-scope/partition-deliveries` | 导出/交付受限路线分区文件 |
| `GET /api/route-scope/files/{no}` 与 `/download?format=json|csv` | 范围凭据文件（含 checksum/令牌/真实发放时间）与 CSV |
| `GET /api/route-scope/partitions/export?group_code=甲组&format=csv` | 受限分区 CSV 导出 |
| `POST /api/route-scope/receipts/confirm` | 终端用收到的文件核对实际签收 |
| `POST /api/route-scope/checks` | 登记逐点/分区核对（联动位置记录） |
| `GET /api/route-scope/location-share?group_code=甲组&segment=north[&file_no=...]` | 北段分区聚合；持已签收细件才返回逐点 |
| `POST /api/location_record/{id}/actions` | 通用动作 `逐点核对`/`分区核对`，上下文放 `context` 或请求体顶层 |
| `POST /api/migration_track/{id}/actions` | 通用动作 `申请细范围`/`领取细件`/`重试细件领取`/`签收范围文件`/`导出受限路线分区` |
| `GET /api/migration_track/export?scope=partition&group_code=甲组` | 统一导出入口上的受限分区桥接 |

两条分支（甲已收细件 / 甲只收分区件）、并发幂等与旧件保真的端到端核对脚本：

```bash
cd backend
.venv/bin/python /workspace/verify/verify_scenario.py
```

脚本使用独立临时数据库，共 76 项断言，全部通过时退出码为 0。
