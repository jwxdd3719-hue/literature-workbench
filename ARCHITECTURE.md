# RC19 架构与维护说明

## RC19 业务规则

### 翻译与终审

补译与审校报价、提交都经 `tex_tasks.selection_groups` 确定有效范围、模型快照和分组。提交时在写事务内重新读取片段并验证连接。人工校订、恢复记录及历史编辑共用 `PROTECTED_ORIGINS`，重译会排除这些段落。终审发送前和写回前都由 `tex_final_review.validate_dispatch` 重新核验原件、运行状态和授权范围。

任务详情在一次读取中复用暂存记录和问题清单。单独报价只查询未知用量数。段落级部分成功、分段缓存和整篇终审保留各自的错误恢复规则。

### PDF 排版

`pdf/layout.py` 提供分栏和按文本块分组的规则。先合并行内片段，再合并跨行标题。`pdf/tex_source.py` 对有标题和无标题表格复用单元格及问题提取。`pdf/translation_layout.py` 统一从标题向上或向下寻找表格横线，保留两种方向各自的距离阈值。历史文库中的公式和原文保护区域按页归并。

### 研究分析

`research_model.Gateway` 统一保存报价及校验绑定与费率。`checked_paper` 在调用前和结果写回前分别验证分类输入指纹和修订号。`research_meter` 在额度展示和预留时共用占用计算。实际预留仍在独立账本的立即事务中完成。

待审建议列表调用 `research_refusals.blocked_by_paper` 一次读取涉及论文的拒绝记录。递归追踪主题重定向时始终携带论文编号，避免一篇论文的拒绝影响其他论文。相关回归测试见 `tests/test_domain_regression.py`。

## 后端模块分工

| 入口 | 负责的工作 | 维护时需保留的行为 |
| --- | --- | --- |
| `desktop_server.py`、`main.py` | 桌面会话、文库应用与 HTTP 路由 | 换库后旧页面的写权限失效 |
| `contracts.py`、`errors.py` | 输入模型、结构化模型输出、业务错误 | ClosedModel 拒绝额外字段，Strict 还要求类型严格匹配。业务错误保留状态码和可重试标记 |
| `library.py`、`organization.py`、`collections.py` | 检索、分类与收藏夹 | 旧分类保护与人工修改版本检查 |
| `imports.py`、`exports.py`、`desktop_backup.py` | 文件暂存、导出快照与备份 | 恢复到新目录，导出重试使用原快照 |
| `citations.py`、`ref_audit.py`、`ref_rules.py` | 引文核验与书目修订 | Crossref 和 DataCite 共用 DoiClient 处理请求和失败，分别匹配文献。仅 Crossref 按响应头调节发送间隔 |
| `model_connections.py`、`model_client.py` | 版本化模型连接与调用 | 新主模型请求验证当前版本，历史绑定按已有版本解析 |
| `research.py`、`research_model.py` | 研究主题、授权与计费 | 外发前检查文库会话、模型、额度与共享账本 |
| `visual.py`、`tex_tasks.py`、`body_jobs.py` | 逐页翻译、TeX 任务和旧正文任务 | 各自保留报价、恢复、版本与授权规则。旧正文入口仍用于独立网页和历史数据 |
| `pdf/`、`pdf_reading.py` | 原文解析、坐标、版面和译文成品 | 不改变原页号、证据位置或文件指纹 |

## 数据库与任务

- 在 `app/db.py` 中，`connect` 的可选参数 `transaction` 支持 `immediate` 和 `deferred`。仅在原本进入连接就开启事务的位置指定它。需要先读取再决定是否写入的操作保留自己的事务边界。
- `app/worker_lifecycle.py` 中的 `FileWorker` 管理导入和导出线程的启动、唤醒与停止。各队列负责恢复与执行自己的任务。引文和研究任务通过 `poll_jobs` 按原有优先级调度。
- 已有事务内使用 `fetch_one`、`fetch_all`、`fetch_dicts` 或 `column`。只有确保有结果行的查询才使用 `scalar`。独立的单条语句可使用 `execute_once`，其连接在返回时已关闭。多个相互依赖的操作应共用调用方的连接。
- `app/job_requests.py` 复用重试校验、请求记录以及正文翻译、引文和导出任务的响应字段。翻译命令在写入事务内检查旧任务的操作限制。

## 桌面状态刷新

`/desktop/api/status` 默认仍返回完整状态。顶栏和退出检查使用 `?view=activity`，文献库刷新使用 `?view=library`。需要模型配置的页面继续获取完整状态。

## 历史架构说明（RC5）

采用本机模块化单体。WebView2 外壳持有多个子页面，FastAPI 监听本机回环地址，每个活动库对应一个业务应用。SQLite 和原目录中的 PDF、TeX 成品仍是持久数据源。没有增加常驻服务或数据库迁移。

## 写操作的边界

1. desktop_server.py 校验窗口 Cookie 和 Origin。每次 open 创建独立业务应用，复用 research.mount 生成的随机会话。desktop.html 和经典页 base.html 在渲染时绑定会话。独立网页没有该标记。
2. library-session.js 供桌面 request 和经典 fetchJSON 使用。直接排队的阅读位置 PUT 在入队时捕获请求头。桌面写入需携带 X-Library-Session。未开库的首次配置与选库不要求提供库标识。旧会话或缺失会话返回 409，不会自动重试。
3. 外壳写命令串行校验。Runtime 在任何切换等待结束后绑定实际应用，再次检查写请求，在请求完成前保留 inflight 计数。切库时外壳暂停交互，后端停止接收旧应用写入并等待其清空。A→B→A 会生成三个不同会话。
4. 备份、连接设置及失败后重开同库时，服务器才向原页面返回新的会话头。外壳按前一会话匹配各子页面，分发 workbench-session。研究导入预览清空，研究报价继续绑定原会话。TeX 报价摘要纳入库会话，并保留原文指纹、模型、任务代次与段落版本校验。换库需要整个页面重新载入。
5. SQLite 的备份副本经散列与完整性校验后只恢复到新目录。恢复副本撤销外发授权，未知费用留待核账。正式配置目录名和 Windows 凭据目标算法未变。

## 模块职责

| 模块 | 职责及边界 |
| --- | --- |
| main.py、desktop_server.py | 依赖装配、网页与桌面适配、窗口与库生命周期。保留既有 URL 与状态响应字段。 |
| worker_lifecycle.py | 每库实例锁、本地线程任务取消屏障、任务领取时的 SQLite 忙等待、工作线程排空。等待超过五秒记日志，仍等待本地操作完成。网络请求不使用领取重试机制。 |
| desktop_tasks.py | 将普通任务、Agent、TeX、参考审核、研究任务映射到共同分组。摘要独立于历史截断，保留各业务的恢复动作。任务列表、顶栏和退出确认共享分组规则。 |
| library.py、organization.py、review_tasks.py | 列表过滤、稳定排序、锚点排名、本页标签和初筛任务批取。列表读事务内组装同一快照。 |
| topic_cache.py | 每库生命周期内用独立只读连接比较 data_version。按有效筛选 SQL 与参数复用至多八组计数。版本不可确认时重新统计。 |
| research.py、research_local.py、research_review.py | 命令入口、冻结本地分析范围、生成与记录建议。按 32 篇分批提交，落库前复核来源、版本、案例和修订。已提交批次在取消后保留。 |
| tex_routes.py、tex_tasks.py、tex_usage.py | HTTP 输入和收费确认、持久任务与校订、只读用量汇总。运行时获取当前设置，避免绑定过期配置。 |
| pdf_reading.py、page_cache.py | 先定位并确认可用版本，再按文件、版本、文件属性、操作和页码读取。每个应用缓存至多 96 项、24 MiB 有效载荷。搜索不缓存，未命中仍走隔离子进程。 |
| studio.js、workspace-controls.js、research-drafts.js、tex-usage.js | 窗口及标签协调、分栏与筛选、当前窗口中按会话和节点隔离的属性草稿、用量渲染。草稿不会自动提交。 |
| release_info.py、verify_preview.py | 版本常量、源码构建标识与产物验证。指纹覆盖 app、migrations、windows、运行依赖清单、构建与验证脚本。Git 提交和源码 ZIP 哈希另覆盖测试及文档。 |

## 保留的业务边界

- 研究模型的共享和分库额度与 TeX 任务上限语义不同。统一收费需先确定币种、预留转实付、未知回执、跨库迁移和去重规则。本次保留原规则，推理 token 已在输出中计算。
- PDF 缓存仅在当前应用内复用。未持久化新缓存，也不缓存失败、搜索词和跨版本结果。外部程序刻意保持同一文件大小、修改时间和文件标识的原地篡改不属于缓存支持场景。
- 旧式译文进度筛选仍需计算完整候选集。任务详情与 TeX 运行面板仍可加载全量记录。后续拆分宜先锁定旧接口和修订保护测试。
- 本地批次可以取消并重新提交复用，尚无原地暂停。研究节点草稿保留在窗口会话中，不承担崩溃恢复职责。复杂全文校订与题录保留原保存协议。
