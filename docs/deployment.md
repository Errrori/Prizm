# Prizm 部署方案

> 状态：方案已定稿；Phase 0 已完成，Phase 1 代码已完成（待服务器更新验收），Phase 2 代码已完成（待服务器上线验收）；实施过程中按阶段更新。
> 关联文档：`docs/requirements.md`、`docs/architecture.md`、`docs/debts.md`、`docs/backlog.md`。

## 1. 目标与环境

目标：先把可控的在线 Demo 部署到阿里云轻量应用服务器，再按阶段升级到邮箱登录与多租户隔离、可长期运行的在线服务。

当前服务器现状（已核实）：

- 地域/系统：阿里云轻量应用服务器，韩国首尔，Ubuntu 22.04
- 规格：2 核 / 2 GiB 内存（系统可见约 1.6 GiB）/ 40 GiB 磁盘
- 磁盘：旧项目已清理，根分区已用约 8.9 GiB，可用约 29 GiB
- 网络：GitHub、Docker Hub、DeepSeek API 均可从服务器访问
- 时区：`Asia/Shanghai`（+0800），NTP 已同步
- Docker 已安装；已拉取 `python:3.11-slim`
- 未完成：2 GiB swap 尚未配置；防火墙/Nginx 尚未配置；代码尚未 clone
- 域名：**已购买 `prizm-agent.online`**（A 记录指向服务器公网 IP；HTTPS 用 Let's Encrypt）

## 2. 部署形式（已确认）

单机 Docker + 宿主机 Nginx 反向代理 + 域名 HTTPS + Basic Auth（Phase 1）/ 邮箱登录（Phase 2）。

```text
用户浏览器
   │ HTTPS 443 / HTTP 80 跳转
   ▼
Nginx（宿主机，Let's Encrypt 证书）
   │ 反向代理 + Basic Auth（Phase 1）/ 邮箱登录（Phase 2）
   │ client_max_body_size=25m、限流、WebSocket
   ▼
127.0.0.1:8000  ← 只绑定本机，不直接暴露公网
Docker 容器 prizm（单进程）
   │
   └── /data 持久化卷：
       usage.sqlite3 / sessions.sqlite3 / checkpoints.sqlite3 /
       auth.sqlite3（Phase 2）/ 上传文件
```

约定：

- 应用容器基于现有 `Dockerfile`，保持非 root、只读根文件系统、`--tmpfs /tmp`、`--cap-drop ALL`、`--security-opt no-new-privileges`。
- 容器端口只映射 `127.0.0.1:8000:8000`；公网只开放 80/443；SSH 22 限制来源 IP，优先仅密钥登录。
- 宿主机增加 2 GiB swap；容器限制 `--memory=1200m`；Docker 日志轮转（`max-size=10m`、`max-file=3`）。
- 数据卷 `prizm-data` 挂载到 `/data`；定期备份；不要用 `--rm` 启动，使用 `--restart unless-stopped`。
- 单进程运行（会话库和 checkpoint 使用 SQLite 文件，不能直接多副本/多 worker）。
- 服务器本地 `.env` 权限 `chmod 600`，不进镜像、不进仓库；日志不打印 key。
- `.env` 中三个 SQLite 路径必须显式写 `/data/...`（`--env-file` 会覆盖镜像内环境变量）。
- 构建/更新：`git pull` → `docker build` → 重建容器；后续可加 GitHub Actions CI（只跑测试/lint），自动部署 CD 暂不做。
- 域名 `prizm-agent.online` 的 A 记录指向服务器公网 IP（无需 ICP 备案，可直接 Let's Encrypt）；未配好 DNS 前可临时用 IP + HTTP Basic Auth，仅限可信人员。
- 部署配置（Nginx 示例、容器运行/compose 模板、备份和清理命令）放入仓库 `deploy/` 目录，不放密码和真实 key。
- Phase 2 上线前 `/data` 内的测试会话/上传文件/checkpoint 直接清空（已确认：旧数据为测试数据）。

## 3. 模型选择（已确认：qwen3.8-flash，OpenAI 兼容端点）

- 服务端固定使用 `qwen3.8-flash`（阿里云百炼 / DashScope，最新 Flash 类），走 OpenAI 兼容端点，前端不暴露模型切换。原计划的 `qwen-turbo` 在当前账号百炼模型列表中不可用，已切换。
- `.env` 配置：`PRIZM_DEFAULT_MODEL=openai/qwen3.8-flash`、`PRIZM_LLM_API_BASE=https://dashscope.aliyuncs.com/compatible-mode/v1`、`OPENAI_API_KEY=<DashScope API key>`（`detect_provider` 对 `openai/` 前缀按 openai 处理，因此 key 写 `OPENAI_API_KEY`；`DASHSCOPE_API_KEY` 可同时保留但不被该模型使用）。key 只放服务器 `.env`，不进镜像、仓库、日志、会话库。
- 备选：`glm-4-flashx` 暂不配置（已确认，先记录，需要时只改 `.env`）；当前本地 `.env` 的 `deepseek-flash` 仅作参考，不强制沿用。
- 上线前用 5～10 个代表性问题做冒烟验证；后续换模型只改服务端 `.env`。

## 4. 模型调用与资源限制

### 4.1 已有能力（通过 `.env` 配置）

| 配置 | Demo 值 | 作用 |
|---|---|---|
| `PRIZM_DAILY_TOKEN_BUDGET` | `100000` | 全局每日 token 上限，SQLite 持久化，按北京时间零点重置 |
| `PRIZM_SESSION_TURN_LIMIT` | `10` | 单会话提问次数上限 |
| `PRIZM_DUCKDB_MEMORY_LIMIT` | `512MB` | DuckDB 内存上限 |
| `PRIZM_DUCKDB_THREADS` | `2` | DuckDB 线程数 |
| `PRIZM_SQL_TIMEOUT_SECONDS` | `30` | 单条 SQL 超时 |
| `PRIZM_LLM_MAX_RETRIES` | `2` | 模型调用网络重试次数 |
| 自修复尝试上限 | `3`（代码固定） | 含首次，失败后最多再修复 2 次 |

### 4.2 Phase 1 新增限制（已确认）

| 配置/能力 | 目标 | 说明 |
|---|---|---|
| `PRIZM_MAX_CONCURRENT_ANALYSES` | 默认 `2` | 全局并发限制；超限返回“当前使用人数较多，请稍后再试”，保护 2 GiB 内存 |
| `PRIZM_UPLOAD_MAX_MB` | 默认 `20` | 上传文件大小上限；服务端落地后再次校验，超限拒绝 |
| Nginx 请求体限制 | `25m` | 与 20MB 上传限制配套，预留 multipart 开销 |
| `PRIZM_SESSION_TTL_DAYS` | Demo 设 `3` | 会话过期清理周期 |
| 过期状态清理 | 启动时 + 定时执行 | 清理过期会话、上传文件、对应 checkpoint |
| Nginx 限流 | 按实际访问调整 | 请求频率和并发连接限制 |
| 额度/并发提示 | 明确提示 | 额度耗尽、并发已满、上传超限均返回友好提示，不静默失败 |
| 页面提示 | 已确认 | 登录页/欢迎页加入“请勿上传敏感数据”提示 |

### 4.3 Phase 2 新增限制（已确认）

- 登录后按用户维度的每日 token 配额（全局额度仍保留）；保留全局并发、上传、超时限制。
- 邮件发送（DirectMail）配额限制（总数 2000 封为一次性总额度，用完不重置）：
  - `PRIZM_MAIL_TOTAL_LIMIT`（默认 `1800`，给总额度 2000 留 200 封余量），累计成功/尝试发送数持久化在 `auth.sqlite3` 的 `mail_usage` 表；发送前先原子占用额度，达到上限直接拒绝发送并返回“邮件服务额度已用完，请联系管理员”，不打日志泄露收件人。
  - 发送失败也计入已占用额度（保守计数，避免超过云厂商总额度）；剩余额度低于 10% 时输出不含敏感信息的警告日志。
  - 防滥用：同一邮箱发送冷却 60 秒、每日最多 5 封；只允许向注册/待激活邮箱发送；注册/重置入口加 IP 限流。
  - 邮件内容不包含数据/问题内容，仅含验证码或重置链接。

## 5. 要改动的模块

### 5.1 Phase 1：限制包 + 清理（已实施）

| 文件 | 改动 |
|---|---|
| `src/prizm/config.py` | 新增 `PRIZM_MAX_CONCURRENT_ANALYSES`（默认 2，≥1）、`PRIZM_UPLOAD_MAX_MB`（默认 20，≥1），并校验 |
| `src/prizm/utils/limits.py`（新增） | `ConcurrencyLimiter`（满时立即拒绝、不排队）、`ensure_upload_size` 与 `UploadTooLargeError` |
| `app/main.py` | 分析入口用全局 `ConcurrencyLimiter` 限制并发，超限提示“当前使用人数较多，请稍后再试”；上传落地后校验大小（链式前端上限同步取配置）；启动时调用清理；上传提示与欢迎页“请勿上传敏感数据”提示 |
| `src/prizm/session/store.py` | `prune_expired` 返回被删会话明细、`referenced_paths` 返回存活会话引用路径；保留 `prune` 兼容 |
| `src/prizm/session/cleanup.py`（新增） | `cleanup_expired` 清理过期会话、上传目录内且未被存活会话引用的文件、对应 checkpoint；`main()` 可独立调用（`python -m prizm.session.cleanup`） |
| `src/prizm/agent/graph.py` | 新增 `delete_session_checkpoints(db_path, session_ids)`（精确匹配 `session_id` 或 `session_id:*`，thread 格式 `session_id:turn_seq`） |
| `chainlit.md` | 欢迎页使用说明 + “请勿上传敏感数据”隐私提示 |
| `tests/` | 配置校验、上传超限、并发限制、清理规则（过期删/活跃留/目录外不删）、checkpoint 清理（不误删前缀相同会话）测试 |
| `docs/architecture.md`、`docs/progress.md`、`docs/debts.md`、`README.md`、`.env.example` | 同步接口、部署说明、进度与债务状态（DEBT-035 已还清） |
| `deploy/`（新增） | Nginx 配置示例、`docker-run.sh`、`compose.yaml`、`cleanup.sh`、`backup.sh`、`crontab.example`（清理/备份模板） |

清理规则要点：

- 只删除过期会话且在 Chainlit 上传目录（`CHAINLIT_APP_ROOT` 下 `.files` 等已知根目录）内、且仍被其他存活会话引用的文件保留；
- 不删除上传目录之外的路径，防止误删系统文件；
- checkpoint 按 `session_id:` 前缀删除该会话的所有 thread（`session_id:turn_seq`），保留活跃会话；
- 清理入口可在应用启动时调用，也可由定时任务调用。

### 5.2 Phase 2：邮箱登录 + 多租户（已实施）

登录方式：**自建邮箱账号密码**（邮箱 + 密码，不依赖第三方账号）；注册需**一次性邀请码**，注册时发送邮箱**激活码**，密码找回通过**邮件重置**。每个用户独立空间（多租户粒度为 USER）。邮件发送走**阿里云邮件推送 DirectMail**。

| 模块 | 规划改动 |
|---|---|
| `src/prizm/auth/`（新增） | `users`（email 唯一、password_hash=bcrypt、status=active/pending、created_at、last_login_at）、`invite_codes`（code 哈希、过期时间、used_by、used_at）、`verification_codes`（邮箱、用途 register/reset、code 哈希、过期、尝试次数）、`mail_usage`（总额度累计 + 单邮箱当日发送数）表，存 `/data/auth.sqlite3`；提供注册、激活、登录校验、重置、邀请码生成/吊销接口 |
| `scripts/manage_invites.py`（新增） | 管理员命令行生成/查看/吊销一次性邀请码（可设过期与备注），只输出一次明文并入库哈希 |
| `src/prizm/auth/mailer.py`（新增） | DirectMail SMTP 发送（`smtpdm.aliyun.com:465` SSL，账号/发信地址/密码只来自环境变量）；发送前原子占用总额度并检查单邮箱冷却/每日上限，计数持久化，超限抛明确错误；日志脱敏 |
| `src/prizm/config.py` | 新增 DirectMail 与认证配置：`PRIZM_SMTP_HOST/PORT/USER/PASSWORD/FROM_ADDR/FROM_NAME`、`PRIZM_AUTH_DB_PATH`、`PRIZM_MAIL_TOTAL_LIMIT`（默认 1800）、`PRIZM_INVITE_REQUIRED`（默认 true）、`PRIZM_USER_DAILY_TOKEN_BUDGET` |
| `.chainlit/config.toml` + `app/main.py` | 启用 Chainlit password auth：`@cl.password_auth_callback` 校验邮箱+bcrypt；自定义 FastAPI 路由挂登录页/单页分步注册页（确认邀请码→获取/重发验证码→完成注册）/忘记密码/重置页；登录页加入“请勿上传敏感数据”说明；未激活账号拒绝登录并提示；必须设置 `CHAINLIT_AUTH_SECRET`（用 `chainlit create-secret` 生成，只放服务器 `.env`） |
| `src/prizm/session/store.py` | `sessions` 表新增 `owner_id` 字段与启动时迁移；`list_recent / restore / delete` 按 owner 校验，越权返回不可见 |
| `src/prizm/session/restore.py` | 恢复时校验归属；上传文件按 `owner_id/session_id` 命名空间隔离 |
| `src/prizm/session/cleanup.py` | 按用户归属清理文件、会话、checkpoint（或按 TTL 全量清理并校验归属） |
| `src/prizm/agent/graph.py` | checkpoint thread 命名空间与用户/会话绑定 |
| `src/prizm/utils/tokens.py` | 配额扩展为“全局 + 每用户每日”（`user_ledger` 按 user+日期 upsert） |
| `tests/` | 注册需邀请码、邀请码一次性与过期、激活码校验/过期/重试上限、密码重置令牌一次性、邮件总额度上限与冷却、越权测试：A 不能列出、恢复、删除、追问 B 的会话和数据 |

认证流程要点：

- 注册：单页填写邮箱 + 密码 + 邀请码 → 点击确认校验（存在、未用、未过期，不创建用户/不消耗邀请码）→ 展开验证码并获取/重发（6 位验证码，15 分钟有效，最多 5 次尝试；重发覆盖旧码）→ 四项全部通过后事务内消耗邀请码并创建 `active` 用户；历史 `pending` 账号与旧 `/activate` 页面已移除，测试账号统一清空。
- 验证码/重置码只存哈希；重置链接 token 一次性、30 分钟有效，重置后使该用户全部旧重置令牌失效。
- 登录：仅 `active` 用户可登录；失败提示不区分“邮箱不存在/密码错误”；密码最小长度 8 位；bcrypt 哈希。
- Chainlit 登录前置条件：启用 password auth 时必须设置环境变量 `CHAINLIT_AUTH_SECRET`（随机长字符串，可用 `chainlit create-secret` 生成；只写服务器 `.env`，更换后所有已登录会话失效）；未设置会导致容器启动报 `ValueError: You must provide a JWT secret`。
- 密码找回：输入邮箱 → 仅当邮箱已注册且 `active` 时发送重置邮件（对未注册邮箱也返回相同成功提示，防枚举），受邮件配额与冷却约束。
- 旧数据迁移：Phase 2 上线前清空 `/data` 的测试会话、上传文件、checkpoint（已确认，不需要迁移归属）。
- 已实现入口：`src/prizm/auth/`（`AuthStore` / `AuthService` / `DirectMailMailer` / 路由）、`scripts/manage_invites.py`（`generate` / `list` / `revoke`）、Custom 登录页 `/login`（提交后签发 Chainlit JWT cookie）与 `/register`（`POST /register/confirm`、`POST /register/send-code`）、`/forgot-password`、`/reset` 页面；会话表已自动迁移 `owner_id`，上传文件按 `<owner_id>/<session_id>` 隔离，checkpoint thread 带 owner 前缀，用户每日 token 配额与全局额度同时生效。

### 5.3 Phase 3：可选增强（待确认）

- BYOK：用户自带 OpenAI 兼容 API key（HTTPS + SSRF 校验 + key 不落盘/不进日志/不进 checkpoint）。
- CI/CD：GitHub Actions 跑 pytest/lint；自动部署 CD 另行评估。
- 会话库加密、审计日志、更细的提示词注入防护、监控告警。

## 6. 安全围栏

### 6.1 网络与边界

- 阿里云防火墙和 Ubuntu `ufw` 都只开 80/443；SSH 22 只允许自己 IP，优先仅密钥登录。
- 应用只监听 `127.0.0.1:8000`，不直接开放 8000。
- Nginx：HTTPS + HTTP→HTTPS 跳转、HSTS、隐藏版本号、限流、请求体限制 25m、WebSocket 升级头。
- Phase 1 Basic Auth：强随机密码、bcrypt 哈希（`htpasswd`）、私信分发、定期轮换，绝不写进公开文章；Phase 2 上线后移除 Basic Auth（已确认）。
- Phase 2 登录：邮箱 + 密码 + 邀请码注册 + 邮箱验证码；重置走邮件令牌。

### 6.2 容器与主机

- 非 root、只读根文件系统、`--tmpfs /tmp`、`--cap-drop ALL`、`--security-opt no-new-privileges`。
- 容器内存上限 1200MB + 宿主机 2GiB swap；日志轮转。
- 定期备份 `/data` 卷；更新基础镜像和依赖。

### 6.3 应用与数据

- 模型 key 与 SMTP 密码只来自服务器 `.env`（`chmod 600`），不进镜像/仓库/日志/会话库；报错信息脱敏。
- SQL 只读、DuckDB 外部访问关闭、内存/超时限制；自修复最多 3 次。
- 上传限制类型、大小、数量；过期文件与 checkpoint 定期清理。
- 已知风险：Phase 1 会话列表全局共享（DEBT-033，Phase 2 解决）、会话库明文（DEBT-034，Phase 2 后视敏感度评估加密）、历史回放不恢复图表/面板（DEBT-032）；Phase 2 前页面提示“请勿上传敏感数据”。
- 上传表格内容会进入 prompt，存在提示词注入风险；邀请制 Demo 阶段可接受，对公网开放前再加固。
- 观测与应急：`restart unless-stopped`、`docker stats`、云监控；应急操作包括轮换密码/key、停容器、清理可疑数据。

## 7. 分阶段实施与验收

### Phase 0：服务器准备（无代码；已完成）

- 配置 2GiB swap、确认防火墙（仅 80/443 + 受限 SSH）；
- 域名 `prizm-agent.online` DNS A 记录指向服务器公网 IP；
- 安装 Nginx、配置 Let's Encrypt 证书、Basic Auth、反向代理；
- 验收：`free -h` 显示 swap；`https://prizm-agent.online` 可访问；HTTP 自动跳转 HTTPS；8000 不对外暴露；证书自动续期任务存在。

### Phase 1：限制包 + 清理 + Demo 上线（代码已完成，待服务器更新验收）

- 按第 5.1 节改代码、补 pytest、更新文档、全量测试全绿（已通过，见 progress.md）；
- 配置 `.env`（`openai/qwen3.8-flash`、`PRIZM_LLM_API_BASE`、`OPENAI_API_KEY`、第 4.1/4.2 节参数）；
- 服务器 `git pull` → 重建镜像与容器；更新 `/data/chainlit.md`；按 `deploy/crontab.example` 配置每天 03:00 清理、04:00 备份（保留 7 份）；重新加载 Nginx 配置；
- 验收：上传/问答/澄清正常；额度耗尽提示；并发已满提示；上传超限拒绝；清理后过期文件与 checkpoint 被删除、活跃会话保留；重启后数据可恢复；图表中文正常显示。

### Phase 2：邮箱登录 + 多租户（代码已完成，待服务器上线验收）

- 按第 5.2 节实现认证、邀请码、邮件激活/重置、DirectMail 配额、`owner_id` 隔离、按用户配额与清理；
- 上线前清空 `/data` 测试数据；
- 验收：无邀请码/错邀请码不能注册；邀请码只能用一次；未激活不能登录；激活码/重置令牌过期与重试上限生效；DirectMail 日/月上限触发后拒发并提示；A/B 两账号会话列表、恢复、删除、追问完全隔离；越权测试全绿；登录页有“请勿上传敏感数据”提示。

### Phase 3：可选增强

- 按需实施 BYOK、CI/CD、加密、审计和高级防护。

## 8. 已确认事项与剩余待办

已确认（全部拍板）：

- Phase 0 服务器、Nginx、HTTPS、Basic Auth 已完成；Phase 2 上线后移除 Basic Auth；Phase 1 上线后立即做 Phase 2。
- 模型 `openai/qwen3.8-flash`（DashScope OpenAI 兼容端点）；暂不配 `glm-4-flashx` 备用模型。
- 邮件按**总次数**限流（总额度 2000 封不重置），默认 `PRIZM_MAIL_TOTAL_LIMIT=1800`（留 200 封余量）。
- 定时任务：每天 03:00 清理过期会话/文件/checkpoint，04:00 备份 `/data` 卷并保留 7 份。
- 认证默认值：激活码 6 位数字/15 分钟/最多试 5 次；重置令牌 30 分钟一次性；同一邮箱 60 秒冷却、每日最多 5 封；密码最小长度 8 位；bcrypt。
- DEBT-034 会话库明文：Phase 2 上线后先接受现状（访问控制 + 权限保护 `/data`），后续再评估加密，记为已知风险。
- Phase 3（BYOK、CI/CD、会话库加密、审计、监控告警）暂不做。
- DirectMail 控制台：域名验证与发信地址已配置，SMTP 密码待 Phase 2 写入服务器 `.env`。

剩余待办（Phase 1 上线操作）：

1. 服务器执行 `git pull` 后重建镜像与容器（见 progress.md 关键入口 / deploy/docker-run.sh）。
2. 把新欢迎页说明复制进数据卷：`docker cp ~/Prizm/chainlit.md prizm:/data/chainlit.md`。
3. 配置 cron（`deploy/crontab.example`）并确认挂载的 Nginx 配置未破坏 Basic Auth。
4. 做 Phase 1 验收（并发/上传超限/清理/备份/重启恢复/图表中文）。

### DirectMail 操作步骤（已完成）

1. 登录阿里云控制台 → 产品与服务 → 邮件推送 DirectMail（确认已开通）。
2. 左侧「发信域名」→ 添加域名 `prizm-agent.online` → 按页面提示到域名 DNS 解析控制台添加所需的 TXT 验证记录、MX、SPF、DKIM（及建议的 DMARC）记录 → 回到 DirectMail 点击验证，确认域名状态为“已验证”。
3. 左侧「发信地址」→ 新建发信地址（如 `noreply@prizm-agent.online`），类型选触发邮件/事务性邮件 → 设置 SMTP 密码（保存好，稍后只写进服务器 `.env`，不要发在公开渠道/进仓库）。
