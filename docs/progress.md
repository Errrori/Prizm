# progress.md — 当前进度

> **格式契约（AI 必读，禁止修改本节）**
> - 用途：新会话的交接仪表盘，只描述"项目现在在哪"。
> - 写法：每次任务收尾**全文重写**，但必须保留下方固定章节结构，不许增删章节。
> - 篇幅：全文 ≤ 60 行。只写现状，不写历史（历史在 git log 里）。
> - 禁令：技术债细节不写在这里（只在"阻塞与风险"里引用 DEBT 编号）；
>   功能想法不写在这里（进 backlog.md）；禁止修改本格式契约。

---

## 当前阶段
MVP、150 题评测集、流式反馈、真实模型全量复跑、LangGraph 主链路、P0 拒答门禁、
会话持久化、LLM 结构化输出统一（JsonOutputParser + Pydantic）均已完成；411 项单测全绿。

## 已完成
- 任务 0-1/0-2：项目骨架、评测 JSONL/指标、10 题最小评测集
- 任务 1-1/1-2：配置 + CSV connector + DuckDB 只读引擎；LLM adapter + planner + orchestrator
- 任务 1-3/1-4：Chainlit 上传→提问→SQL/结果；按 provider 取 key、显式 api_base
- 任务 2-0/2-1/2-2：额度台账、P0 profiler、澄清门禁（异常场景召回 100%）
- 任务 3-1/3-2/4-1：P1 自修复（总尝试 ≤3）、评测执行入口、多轮上下文与历史摘要
- 任务 5-1/5-2：RAG 数据字典 + 50 条术语评测（引用溯源 50/50）
- 任务 6-1：P2 透明面板：Trace/TraceStep/ProfileReference、Chainlit 嵌套 Step + 侧栏面板
- 任务 7-1/8-1：Excel(.xlsx)/SQLite connector、多 sheet/多表选择；结构化 chart spec + PNG + LLM 结论
- 任务 9-1/10-1：真实模型评测、SQLite 额度台账、README/Dockerfile；评测集扩至 150 题并接通异常检出率
- 任务 11-1/11-2/14-1：流式过程反馈；真实模型 150 题复跑；LangGraph 主链路全量复跑指标一致
- 任务 12-1/13-1：失败归因与答案一致性提优（一次 98.0%）；LangChain/LangGraph 接入主链路
- 任务 15-1：澄清异常相关性升级（LLMRelevanceJudge，失败只收窄不放大）；DEBT-009 还清
- 任务 16-1：P0 拒答机制——四类拒答、确定性 precheck + LLMScopeJudge 失败放行、图节点 refusal_check、字典无命中转拒答、UI/eval 分支与 trace refused
- 任务 17-1：会话持久化——SQLite sessions/messages 表、SqliteSaver checkpointer、启动恢复最近 5 个会话、回放历史消息、恢复未完成澄清
- 任务 18-1：LLM 结构化输出统一——planner/clarify/refusal 复用 `llm/parsing`（JsonOutputParser 抽取 + Pydantic 校验），返回结构、prompt 与 LLMAdapter 协议不变

## 进行中
- 无

## 下一步
- 按 docs/deployment.md 执行 Phase 0/Phase 1（Demo 上线）；域名 `prizm-agent.online`、模型 `openai/qwen3.8-flash`（DashScope OpenAI 兼容端点）、邮箱登录+邀请码+DirectMail 激活/重置方案已定稿；服务器已配 swap/ufw/容器并验证真实模型问答
- 还 DEBT-029：合并图内重试与 Repairer 重复
- 还 DEBT-030/031：异常相关性结合真实 SQL、补拒答评测/规则
- 按需处理 DEBT-032/033/034/035：历史图表/面板回放、恢复列表用户隔离、会话库加密、checkpoint 清理

## 阻塞与风险
- 非阻塞：DEBT-029 图内重试与 Repairer 重复；checkpointer 持久化已落地
- 非阻塞：DEBT-032 历史消息不恢复图表与透明面板；DEBT-033 恢复列表无用户隔离；DEBT-034 会话库明文；DEBT-035 checkpoint 不随 TTL 清理
- 非阻塞：ord-021 偶发差值只返回单边值（DEBT-026）
- 非阻塞：DEBT-031 拒答语义判定失败放行、无独立拒答评测集
- 非阻塞：DEBT-023 LLM 结论未纳入评测；DEBT-022 图表 50 点上限、无多序列
- 非阻塞：DEBT-021 Excel/SQLite 仅单表；DEBT-019 RAG 模板问法；DEBT-016/017 路由与问答简化
- 非阻塞：DEBT-015 多轮未缓存可查询结果；DEBT-013 比对仍为启发式
- 非阻塞：DEBT-012 只读校验非完整 AST；DEBT-030 澄清相关性未结合真实 SQL；DEBT-010/011 澄清启发式与回退
- 非阻塞：DEBT-007/008 主键与脏数值启发式；DEBT-003 CSV 编码回退；DEBT-006 费用依赖 provider 字段

## 关键入口
- 需求：docs/requirements.md ｜ 架构：docs/architecture.md ｜ 部署：docs/deployment.md
- 技术债：docs/debts.md ｜ 待办：docs/backlog.md
- 测试：`uv run pytest`（本机 `.venv\Scripts\python.exe -m pytest`，当前 411 项）｜ 启动：`uv run chainlit run app/main.py`
- 容器：`docker build -t prizm .` 后 `docker run --rm -p 8000:8000 --env-file .env -v prizm-data:/data prizm`
- 会话持久化：`PRIZM_SESSION_DB_PATH`（默认 `.data/sessions.sqlite3`）、`PRIZM_CHECKPOINT_DB_PATH`（默认 `.data/checkpoints.sqlite3`）、`PRIZM_SESSION_TTL_DAYS`（默认 15）
- 评测：`uv run python -m eval.build_tasks`、`-m eval.run_eval --execute`、`-m eval.run_clarify`、`-m eval.run_rag`
- 失败归因：`python -m eval.run_eval --execute --ids "id1,id2" --diagnostics eval/outcomes/diag.jsonl`
