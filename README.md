# 网络舆情智能预警平台

采集多源舆情数据，用本地文本分类模型判断情感倾向与预警等级，低置信度转人工研判。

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
| 信息源管理 | `source` | 信息源 | 源名称、源类型、URL |
| 采集任务 | `crawl` | 采集任务 | 任务名称、信息源、关键词 |
| 舆情收录 | `inbox` | 舆情条目 | 标题、来源、URL |
| 情感模型 | `model` | 模型版本 | 模型名称、算法类型、训练样本数 |
| 情感分析 | `predict` | 分析结果 | 舆情编号、预测情感、置信度 |
| 预警规则 | `rule` | 预警规则 | 规则名称、触发条件、预警等级 |
| 预警事件 | `alert` | 预警事件 | 事件编号、舆情编号、预警等级 |
| 专题追踪 | `topic` | 专题 | 专题名称、关键词组合、创建日期 |
| 人工研判 | `review` | 研判记录 | 舆情编号、研判人、研判意见 |
| 复核任务 | `task` | 复核单 | 任务编号、舆情编号、复核原因 |
| 标签字典 | `label` | 标签 | 标签名称、标签类别、判定说明 |
| 关键词库 | `keyword` | 关键词 | 关键词、词性、权重 |
| 舆情报告 | `report` | 舆情报告 | 报告名称、报告周期、统计范围 |
| 趋势分析 | `trend` | 趋势数据 | 分析日期、话题名称、热度值 |
| 标注反馈 | `feedback` | 标注记录 | 舆情编号、原始预测、人工标注 |
| 模型重训 | `retrain` | 训练记录 | 训练编号、训练样本、训练日期 |
| 敏感词管理 | `sensitive` | 敏感词 | 敏感词、级别、启用日期 |
| 竞品分析 | `compete` | 竞品档案 | 竞品名称、监测关键词、最新动态 |
| 信源核验 | `verify` | 核验记录 | 信息源编号、核验日期、核验方式 |
| 监控面板 | `dashboard` | 统计指标 | 统计日期、指标名称、指标值 |

## 信息源分页恢复与交接班

`/source` 使用专用工作台（`frontend/src/views/SourceWorkbenchView.vue`），后端领域逻辑在
`backend/app/services/source_recovery.py`、路由在 `backend/app/routers/source_recovery.py`。

- **查询号与可恢复瀑布流**：`POST /api/source/recovery/queries`（body 可带 `conditions`、`size=200`、
  `fetch_first`）建立查询轮次并返回 `query_id`；`GET /api/source/recovery/queries/{qid}/pages/{page}`
  按该轮冻结的原排序分片取页。某页失败（如注入的 503）只记录该页失败，已成功页的行始终保留；
  用同一 `query_id` 重试失败页即可从断点继续，浏览器不会重新请求第 1 页。
- **故障演练**：`POST /api/source/recovery/faults` 登记按页触发的一次性故障
  （`{"page":2,"times":1,"status":503,"query_id":...}`），`DELETE /api/source/recovery/faults` 清除；
  页面上的“演练：第2页返回503”按钮会完整复现“首页已读 → 第2页 503 → 重试成功 → 第3页”。
- **跨页点选**：勾选集合保存在模块级状态（`frontend/src/composables/source-selection.ts`），
  翻页、追加、切换路由都不丢失；可把已选编号登记为接班收据或同步进交接清单。
- **交接工件分别上线**：`POST /api/source/handover/snapshots` 登记旧排序快照与首批可核验范围，
  `POST /api/source/handover/receipts` 登记接班端实际签过的集合；
  `POST /api/source/handover/continue`（或 `/handover/resume`）凭其中**任意一个**带可核验范围的
  工件、沿原 `query_id` 续出至少一段新的有效编号，不新开全表、不等待双方。
- **清单同步只认真实取得**：`POST /api/source/handover/checklist/sync` 只纳入该轮成功页、续读段或
  工件可核验集中确实存在的编号；失败页同步结果为 0 且标记 `page_status=failed`，不会被误判成查无来源；
  跨查询范围（如改查别的源名称）的编号返回 `409 SCOPE_MISMATCH`，不会混入新清单。
- **覆盖核对与移动项归属**：`GET /api/source/handover/reconcile?query_id=...`（别名 `/coverage`）
  汇总全部编号覆盖、接班签过集合、两处读数对齐情况，以及排序更正后的跨页移动项
  （未签项移入首页、已签项移向末页）由哪条记录补上（`filled_by` + 证据链）。
- 任意已登记编号仍可通过 `GET /api/source/{id}` 打开原件，不受当前筛选影响。
- 401 条来源的联调数据可用 `POST /api/source/recovery/scenario/sources`
  （`{"count":401,"reset":true}`）生成；验收测试见 `backend/tests/test_source_recovery.py`。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 工作台使用

分类器在本机用带标签的反馈样本构建 TF-IDF 向量，按余弦相似度寻找邻近样本。样本不足或类别分数接近时转人工复核，复核记录会进入后续预测。无需模型密钥。
