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
会话持久化、LLM 结构化输出统一、部署 Phase 0/1，以及 Phase 2 认证与多租户代码已完成；
自定义登录页与单页分步注册（确认邀请码→获取/重发验证码→完成注册）已补齐；Phase 1/Phase 2 服务器上线验收待执行；468 项单测全绿。

## 已完成
- 任务 0-1/0-2：项目骨架、评测 JSONL/指标、10 题最小评测集
- 任务 1-1/1-2：配置 + CSV connector + DuckDB 只读引擎；LLM adapter + planner + orchestrator
- 任务 1-3/1-4：Chainlit 上传→提问→SQL/结果；按 provider 取 key、显式 api_base
- 任务 2-0/2-1/2-2：额度台账、P0 profiler、澄清门禁（异常场景召回 100%）
- 任务 3-1/3-2/4-1：P1 自修复（总尝试 ≤3）、评测执行入口、多轮上下文与历史摘要
- 任务 5-1/5-2/6-1：RAG 数据字典 + 50 条术语评测（引用溯源 50/50）；透明面板与嵌套 Step
- 任务 7-1/8-1/9-1/10-1：Excel/SQLite、多表选择、chart spec + PNG + LLM 结论；真实模型评测、SQLite 额度台账、150 题评测集
- 任务 11-1/11-2/13-1/14-1：流式过程反馈、LangGraph 接入主链路（interrupt/checkpointer/custom stream）
- 任务 12-1/15-1/16-1/17-1/18-1：失败归因提优、澄清相关性 LLM 判定、P0 拒答、会话持久化、结构化输出统一
- 任务 19-1：部署 Phase 1 代码——并发限制、上传上限校验、过期清理、`deploy/` 模板、欢迎页敏感数据提示、上传路径后缀规整
- 任务 20-1：认证存储与配置底座——`auth/` SQLite（users/invite_codes/verification_codes/mail_usage）、bcrypt、邀请码/激活码/重置令牌、配置项
- 任务 20-2：DirectMail SMTP 发送、邮件总额度/冷却/每日上限、脱敏日志、`scripts/manage_invites.py`
- 任务 20-3：Chainlit password auth（需配置 `CHAINLIT_AUTH_SECRET`）、注册/激活/忘记密码/重置 HTML 路由（优先于 Chainlit SPA catch-all）、IP 滑窗限流、登录页敏感数据提示
- 任务 20-4：多租户隔离——`owner_id` 迁移与会话过滤、归属校验、上传文件按 owner/session 隔离、checkpoint owner 前缀清理（DEBT-033 还清）
- 任务 20-5：按用户每日 token 配额（`SqliteUserUsageLedger` + `CombinedUsageLedger`）接入 app 与 Docker 默认路径
- 任务 20-6：自定义 `/login` 页统一登录/注册/找回导航并区分未激活提示（DEBT-036 还清）；注册页单页分步（确认邀请码→获取/重发验证码→四项齐全才消耗邀请码创建 active 用户，移除旧 `/activate`）（DEBT-037 还清）

## 进行中
- 无
## 下一步
- Phase 1 服务器更新验收：`git pull` → 重建镜像/容器 → 更新 `/data/chainlit.md` → 配 cron 清理/备份 → 按 docs/deployment.md 第 7 节验收
- Phase 2 服务器上线验收：配置 `PRIZM_AUTH_DB_PATH=/data/auth.sqlite3` 与 DirectMail `PRIZM_SMTP_*` → 清空 `/data` 测试数据 → 管理员生成邀请码 → 按 docs/deployment.md 第 7 节验收；上线后移除 Nginx Basic Auth
- 还 DEBT-029：合并图内重试与 Repairer 重复
- 还 DEBT-030/031：异常相关性结合真实 SQL、补拒答评测/规则

## 阻塞与风险
- 非阻塞：DEBT-029 图内重试与 Repairer 重复；DEBT-030 澄清相关性未结合真实 SQL；DEBT-031 拒答语义判定失败放行；DEBT-026 差值题单边值
- 非阻塞：DEBT-032 历史消息不恢复图表与透明面板；DEBT-034 会话/auth 库明文（已接受，访问控制保护）
- 非阻塞：DEBT-003/008/010/012/022 等真实用户上线前风险项待评估（触发条件已命中，见 debts.md）
- 非阻塞：DEBT-023 LLM 结论未纳入评测；DEBT-022 图表 50 点上限、无多序列
- 非阻塞：DEBT-021 Excel/SQLite 仅单表；DEBT-019 RAG 模板问法；DEBT-016/017 路由与问答简化
- 非阻塞：DEBT-015 多轮未缓存可查询结果；DEBT-013 比对仍为启发式；DEBT-010/011 澄清启发式与回退；DEBT-007/008 主键与脏数值启发式；DEBT-003 CSV 编码回退；DEBT-006 费用依赖 provider 字段

## 关键入口
- 需求：docs/requirements.md ｜ 架构：docs/architecture.md ｜ 部署：docs/deployment.md
- 技术债：docs/debts.md ｜ 待办：docs/backlog.md
- 测试：`uv run pytest`（本机 `.venv\Scripts\python.exe -m pytest`，当前 468 项）｜ 启动：`uv run chainlit run app/main.py`
- 容器：`bash deploy/docker-run.sh`；部署配置：`deploy/`（nginx / compose / cleanup.sh / backup.sh / crontab.example）
- 会话持久化：`PRIZM_SESSION_DB_PATH`、`PRIZM_CHECKPOINT_DB_PATH`、`PRIZM_SESSION_TTL_DAYS`
- 认证配置：`PRIZM_AUTH_DB_PATH`、`PRIZM_INVITE_REQUIRED`、`PRIZM_USER_DAILY_TOKEN_BUDGET`、`PRIZM_SMTP_*`、`PRIZM_MAIL_TOTAL_LIMIT`
- 邀请码管理：`python scripts/manage_invites.py generate/list/revoke`
- 在线限制：`PRIZM_MAX_CONCURRENT_ANALYSES`（默认 2）、`PRIZM_UPLOAD_MAX_MB`（默认 20）
- 清理入口：`python -m prizm.session.cleanup`
- 评测：`uv run python -m eval.build_tasks`、`-m eval.run_eval --execute`、`-m eval.run_clarify`、`-m eval.run_rag`
