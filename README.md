# 代码逻辑问答助手

> `code-qa-assistant` · MIT License · Docker Compose 单机部署 · 内网私有化

面向技术支持人员的代码逻辑解答平台：无需 clone 代码，选择 **产品 → 项目 → 分支** 后用自然语言提问（如"某按钮为什么不可点击"），系统先把仓库以只读方式镜像到内网，再由大模型 Agent 在**按 commit 冻结的代码副本**中检索定位，返回原因分析与具体代码位置（文件:行号 + 片段），供与研发核对。

## 目录

- [技术栈](#技术栈) · [功能概览](#功能概览) · [快速开始](#快速开始docker-compose)
- [运维](#运维升级--备份--故障) · [生产建议](#生产建议) · [使用流程](#使用流程)
- [本地开发](#本地开发) · [一键回归](#一键回归发版前必跑) · [冒烟测试](#冒烟测试不依赖-gitea--大模型)
- [密钥安全设计](#密钥安全设计llm-api-key--ssh-私钥) · [登录会话安全设计](#登录会话安全设计)
- [已知限制](#已知限制) · [设计取舍](#设计取舍)

## 技术栈

- 前端：React 18 + TypeScript + Ant Design 5（Vite 构建，Nginx 托管）
- 后端：Python FastAPI + SQLAlchemy 2.0
- 数据库：PostgreSQL 16 + pgvector（本地演示可用 SQLite，见下文）
- 代码检索：ripgrep（容器内置，缺失时纯 Python 兜底）
- 大模型：OpenAI 兼容外部 API（多套配置，Agent 多轮工具调用）
- 实时进度：SSE（分析过程 + 结论流式）
- 部署：Docker Compose（内网部署；可对接外部 LLM API，不强制内网网关）

## 功能概览

### 账号与权限

- **登录**：本地账号口令；访问令牌 30 分钟只存前端内存，刷新令牌 7 天走 HttpOnly + SameSite=Strict Cookie（401 静默续期），支持旋转、复用检测与客户端粗指纹。
- **登录唯一性**：单账号单会话、后登录者胜；旧设备由心跳发现后弹框回登录页。
- **密码与防爆破**：初始/被重置口令首次登录强制改密；登录失败按账号与 IP 双维度限流锁定。
- **管理**：建号 / 启停 / 重置密码 / 按产品授权；超管可授予或回收管理员角色。
- **权限申请-审批流**：用户在产品列表申请，管理员审批（拒绝必填原因）、菜单角标提示待办；管理员与超管默认可见全部产品。

### 产品与配置

- **产品与项目**：产品增删改；项目支持 **SSH（Deploy Key）** 与 **HTTP(S)（用户名 + PAT，令牌 Fernet 加密、仅存在于单次 git 命令内存中）**；连通测试、镜像同步、分支刷新、项目描述；定时自动同步（间隔可配）；改 Git 地址后同步自动对齐，不会再用旧地址；同一产品可挂多个仓库。
- **大模型配置**：多套配置 + 默认；Key 加密存储、仅展示末 4 位；新增/编辑均可连通测试（编辑时用库中密钥，明文不再经浏览器）；**仅超级管理员可增删改，管理员只读**；测试连通时自动探测视觉能力（可手动覆盖），提问页据此提示能否发截图。

### 提问与检索

- **会话**：聊天式会话是唯一提问模式；「新会话」三级选择（从会话页再开新会话会预选原会话的产品 / 项目 / 分支），「会话列表」进入；追问不跳页、分析中可输入不可发送、Enter 发送带防重入。
- **冻结与上下文**：会话冻结首轮 `base_commit`，其后所有读文件与检索固定在该版本（旧 commit 被清理时回退 head 并提示）；历史结论带最近 2 轮详情、更早轮次折叠为摘要，工具输出不跨轮携带。
- **Agent 循环**：5 个工具互补且同轮并行 —— `search_code`（ripgrep 正则）、`read_file`（带行号）、`list_files`、`semantic_search`（按分支索引）、`find_symbol`（符号定义）；轮数默认 12、硬上限 50，可「继续深挖」。工具调用执行前做 schema 浅校验并返回人话 hint（缺参 / 类型错 / 未知参数），错误按 `invalid_arguments / timeout / permission / internal` 分类回灌，权限类明确「不要重试」，超长结果截断时显式告知模型原始长度与重读方式。
- **实时进度**：SSE 事件 `info` / `round_start` / `tool_result` / `answer_delta`；过程事件携带实时累计 Token，正文走 delta 片段；`tool_result` 另带 `ok` / `duration_ms` / `error_type`，落进进度快照供质量报表聚合步骤级指标。
- **结论**：摘要 / 要点 / 代码位置（file:行号 + 片段）/ 触发条件 / 待确认项；按 `issue` / `question` 自适应标题；引用校验回查每处 `文件:行号` 是否真实存在（含路径穿越校验）并给出已核实/未核实与置信度。
- **意图预判**：「收到 / 谢谢 / 你说得对」这类纯表态直接短回，不启动检索。
- **截图提问**：Ctrl+V / 拖拽 / 选择，≤3 张、单张 ≤6MB；仅随本轮生效；模型不支持视觉时明确提示。
- **模型与思考档位**：按会话选模型与档位（不思考 / 快速 / 标准 / 深度，默认快速），改即保存、换设备自动恢复；每轮实际模型与档位单独留痕；调用自愈链（不支持参数自动降级、温度限制自适应、思考预算不足翻倍重试）。
- **语义检索**：tree-sitter 离线解析 13 种语言（Python / Java / JS / TS / TSX / Go / C# / C / C++ / PHP / Ruby / Kotlin / Rust，含箭头函数与类字段方法）；**混合检索**为 dense（纯正文编码）+ 词法 BM25 两路召回后 RRF 融合，精确标识符与中文提问都更易命中；文件路径 / 类名 / 符号名结构头只喂词法通道；可一键切回纯 dense 做 A/B。

### 索引与成本

- **索引组织**：按分支一份、按 commit 冻结、分批落库；**向量跨分支复用**（内容哈希命中即零成本）、断点续建；每项目保留份数可配（LRU 淘汰）。
- **构建调度**：全局串行队列（构建并发数默认 1、可调 1~8），排队状态实时可见，避免向量服务商并发上限低导致整批失败；后端重启自动把中断任务复位为可重试。
- **上下文折叠**：每 6 轮把更早轮次的工具原文压成 `文件:行号` 指针（保留最近 2 轮），正文可按行号重读；进度流实时报「省下 ≈X token」，收尾报净收益「折叠省 − 重读吃回」。
- **瘦身与收尾**：重复调用只回占位；工具结果单条 6000 字符、`read_file` 80 行、`search_code` 每文件 2 行、语义检索 5 条；截图只在前 2 轮带图；连续无新信息提前收尾。
- **用量统计**：「消耗即落账」的 append-only 台账 `token_usages`，删除提问 / 会话 / 项目不影响已记账用量；失败提问计入；测试跑批与 Embedding 默认排除（管理员可切换，Embedding 拆构建 / 检索 query / 总共）；可见范围限于**角色严格低于自己**的账号。

### 质量与工程化

- **反馈**：每条回答可标注「有帮助 / 部分正确 / 有误」，partial/bad 附原因标签与备注，可改判。
- **坏例清单**：用户标注 + 引用校验未全过 + 失败轮次三类信号汇总，带处置状态机（待处理 → 已归因 → 已转用例 / 已忽略）与归因枚举，可下钻会话、一键转测试用例；另有「同会话换措辞重问」的隐式信号作为辅助证据。
- **回归测试集**：用例 = 问题原文 + 五类期望（关键词 / 期望文件 / 引用校验 / 置信度下限 / 应拒答）；支持 JSON 批量导入导出（跨项目复用、同项目按问题原文判重）；发起跑批时硬校验索引新鲜度（索引 commit ≠ 分支 head 直接 409），详情显示「代码 @X · 索引 @Y」对照；测试提问 `source=test`，不占配额、不进用户口径报表。
- **工程化**：任务取消（轮次边界停止，排队中 0 token）与失败重试；每日提问配额；定时同步；审计日志（全部写请求 + 登录事件）；全部问答跨用户检索；质量报表（完成率 / 引用校验 / 置信度 / 一轮解决率 / 反馈趋势 + **步骤级工具指标**：调用成功率、参数错误率、平均工具耗时）；Alembic 迁移（空库 upgrade、老库自动纳管）；全站表格列宽可拖拽 + 截断字段 Tooltip；SPA 布局路由不整页刷新；外部命令（git / ripgrep）统一 UTF-8 解码，中文 Windows 不再因 GBK 解码失败。
- **测试**：后端 6 个自包含脚本一键回归（见 [一键回归](#一键回归发版前必跑)）+ 本地仓库全链路冒烟；前端 vitest 5 个文件 / 65 例。

**规划中**：结构化状态卡、旧轮次 LLM 摘要折叠、跨会话记忆、Token 阈值触发压缩；**后期提升项**——多 worker / 多实例部署（需先把 SSE 事件总线换 Redis Stream）。

## 快速开始（Docker Compose）

```bash
cd code-qa-assistant
cp .env.example .env

# 一次生成 SECRET_KEY / ENCRYPTION_KEY / DB_PASSWORD / ADMIN_PASSWORD（只用标准库）
python backend/scripts/gen_keys.py
# 把输出的四行粘贴进 .env 对应位置即可，无需再去数据库里"设置密码"

docker compose up -d --build
```

> `up -d` 起 4 个容器：`db`（PostgreSQL 16 + pgvector）、`redis`、`backend`、`frontend`（nginx，对外 8080）。
> 分析任务默认在 `backend` 进程内执行（`TASK_QUEUE=inline`），这样 **SSE 实时进度与「取消」才可用**；
> `worker` 容器挂在 `celery` profile 下、默认不启动。确实要用多 worker 时：
> `TASK_QUEUE=celery docker compose --profile celery up -d`——但那种模式下进度事件与取消标记跨进程
> 不可见，页面只能等到终态（原因见 [已知限制](#已知限制) 的「单进程」一条）。

访问 `http://<服务器IP>:8080`（端口由 `WEB_PORT` 控制，默认 8080）。

部署后建议先做三项自检：

| 检查 | 命令 | 期望 |
| --- | --- | --- |
| 容器状态 | `docker compose ps` | db / redis / backend / frontend 均 `Up`（backend 无反复重启） |
| 接口健康 | `curl -s localhost:8080/api/health` | 返回 ok |
| 迁移版本 | `docker compose exec backend alembic current` | 打印当前版本号，无报错 |

首次启动自动创建超级管理员（用户名 `ADMIN_USERNAME`，密码 `ADMIN_PASSWORD`）。**该口令被标记为初始口令：首次登录会被强制要求改密，改完才能进入系统。**

## 运维（升级 / 备份 / 故障）

### 升级

有迁移的版本必须显式执行 `alembic upgrade head`：

```bash
cd <项目目录>
git pull                                             # .env 未被跟踪，pull 不会碰它
docker compose build backend frontend
docker compose up -d
docker compose exec backend alembic upgrade head      # 无迁移时执行也无害
```

> - **目录名不要改**：compose 的项目名取自目录名，改名等于新建一套空数据卷。
> - 启动时的 `migrate_if_needed()` 只做两件事——空库建表、老库 stamp，**不会升级已纳管的库**，所以迁移要手动跑。
> - 回滚：源码回退到上一个 commit 后重新 `build` + `up -d`；镜像 tag 可用 `docker compose images` 查看。

### 备份

建议加进宿主机定时任务：

```bash
# 数据库
docker compose exec -T db pg_dump -U codeqa codeqa | gzip > db-$(date +%F).sql.gz
# 数据卷（Git 镜像仓库 / 工作副本 / 上传截图）——卷名前缀是 compose 项目名
VOL=$(docker volume ls -q | grep app_data)
docker run --rm -v "$VOL":/data -v "$PWD":/backup alpine tar -czf /backup/app_data.tar.gz -C /data .
```

### 换 embedding 模型 / 改编码口径

配置在「系统设置 → 语义检索」，改完必须**逐分支重建索引**。旧向量不会复用（模型名、维度或口径标记不一致都会触发全量重算），不重建则检索质量不可预期。

### 日志与重启

```bash
docker compose logs -f --tail=100 backend
docker compose restart backend
docker compose down          # 停止但保留数据卷
docker compose down -v       # 危险：连数据卷一起删
```

> 日志驱动：compose 不显式指定 `logging`，容器继承宿主机 Docker 的默认驱动。多数 NAS 发行版的图形界面只认这个默认值，显式写 `json-file` 反而看不到日志；命令行 `docker compose logs` 需要 `json-file`。二者互斥，按你的排查习惯取舍（`docker-compose.yml` 头部有说明，改完要 `up -d` 重建容器才生效）。

### 常见故障

| 现象 | 原因 | 处理 |
|---|---|---|
| 登录成功但刷新页面掉登录、SSE 401 | `APP_ENV=prod` 却用 http 访问（Cookie 带 Secure） | 改 `APP_ENV=dev`，或配置 https 反向代理 |
| 端口被占用 | `.env` 的 `WEB_PORT` 与已有服务冲突 | 改端口后 `docker compose up -d` |
| 构建卡在 `apt-get install` / 报 502 | 镜像构建走 `deb.debian.org`，国内网络劣化 | `.env` 设 `APT_MIRROR=mirrors.aliyun.com/debian` 后重新 build（实测 4min44s/502 → 3min11s） |
| 构建被 OOM kill | 宿主机内存不足（构建峰值约 1.5~2GB） | 在内存更大的机器 `docker build` 后 `docker save` 导入；或临时加 swap |
| SSE 进度一次性刷出 | 反向代理有响应缓冲 | 反代关闭 buffering，或直连后端端口 |
| 审计日志 IP 全是 docker 网关 | 流量经 docker-proxy 转发，源 IP 在入口就丢了 | 反代加 `X-Forwarded-For`（应用读首跳），不要改 `userland-proxy` |
| 构建报 `Cannot find module @rollup/rollup-linux-*` | 宿主机的 `node_modules` 被复制进镜像 | 确认 `frontend/.dockerignore` 存在且包含 `node_modules` |
| 索引构建报 `posting list tuple ... cannot be split` | PG B-tree 去重模块遇索引页损坏 | 停构建后 `REINDEX INDEX ...` |

## 生产建议

- `SECRET_KEY`：同时用于签发 JWT 和派生加密密钥。`APP_ENV=prod`（compose 默认）下，若 SECRET_KEY 仍为默认值或短于 32 字符，**后端起不来并打印原因**，避免带着弱密钥存 Key。改过一次后不要随意变更，否则已存的密文将无法解密。
- `ENCRYPTION_KEY`：可选，单独指定加密密钥（Fernet）。不设置时从 SECRET_KEY 派生。
- `DB_PASSWORD`：**自己定的数据库口令，不是从别处取的**。`db` 容器首次启动用它创建 `codeqa` 账号，`backend` 用同一个变量拼连接串，所以只要一致即可，不用预先建库改密。两个限制：① 只用字母数字（推荐 32 位十六进制），含 `@ : / ? #` 会破坏 `DATABASE_URL` 解析；② **只在 `db_data` 卷首次初始化时生效**，卷已存在时改 `.env` 不会改掉库里的实际密码，需 `docker compose down -v` 重建（会丢数据）或进容器 `ALTER USER codeqa PASSWORD '...'`。
- 数据卷：`db_data`（数据库）、`app_data`（Git 镜像仓库与工作副本），升级镜像不丢数据。

## 使用流程

### 1. 管理员：添加产品与项目

1. 登录 → 【产品/项目管理】→ 添加产品（如"XX 一体机"）。
2. 在产品下【添加项目】：填项目名称、**描述**（列表展示，便于区分仓库用途）、**Git 仓库地址**、默认分支。地址支持两种方式：
   - **SSH**：`git@host:org/repo.git` 或 `ssh://host/org/repo.git`
   - **HTTP(S)**：`http(s)://host[:port]/org/repo.git`（Gitea / GitLab 等均可）
3. **SSH 方式**：系统自动生成专用 ed25519 密钥对。点击【SSH 公钥】复制公钥，到仓库 **设置 → 部署密钥（Deploy Keys）** 中添加，**不要勾选"允许写权限"**（保证只读）。
   **HTTP 方式**：公开仓库可匿名；私有仓库填写**用户名 + 访问令牌（PAT）**。令牌 Fernet 加密存储、接口永不回显，仅存在于单次 git 命令的内存中（`http.extraheader`），不会写入镜像目录的 `.git/config`。
4. 点击【测试连接】验证，通过后点击【同步】拉取代码与分支列表。同一产品可添加多个项目（前端仓库、后端仓库等）。
5. 项目可随时【编辑】：更换地址（SSH ↔ HTTP 互切）、改默认分支、描述、语言标注、更新或清空凭据。
   **注意**：编辑时「用户名 / 访问令牌」留空表示**保持不变**；确实要改为匿名访问，请勾选【清除已保存的凭据】。

### 2. 超级管理员：配置大模型

【大模型配置】→ 添加配置：填 OpenAI 兼容的 Base URL、API Key、模型名，点【测试连通】通过后保存并设为默认。

> 该页**仅超级管理员可写**：管理员登录后只能查看列表与掩码后的 Key，新增/修改/删除/连通测试都会提示联系超管。

### 3. 管理员：用户与授权

- 【用户管理】→ 创建用户（用户名 + 初始密码）。用户首次登录会被要求修改该初始密码。
- 【产品授权】：点击用户行的"产品授权"，点选产品名进行授权/取消。
- 超级管理员可将普通账号【设为管理员】/【取消管理员】。

### 4. 用户：提问（多轮会话）

1. 登录 → 【新会话】：依次选择产品 → 项目 → 分支（也可从【产品列表】展开产品后在项目行点"去提问"，服务端按服务时间检查仓库新鲜度——距上次同步 ≥5 分钟会先自动同步一次，然后带入该产品、项目与默认分支）。
2. 在底部输入框输入问题（越具体越好，可附页面名称、按钮文案、现象），Enter 发送即创建会话并开始分析。
3. 聊天页实时展示分析过程与结论（**追问不跳页**，消息流式追加）：
   - 每轮检索的模型思路、调用了哪个工具、命中了多少处，边跑边显示（可折叠）；
   - 结论正文、要点、代码位置、补充说明、确认项**逐字流式出现**，完成后落为静态卡片；
   - 结论出现第一个字时过程面板自动收起，随时可点开回看。
4. 结果包含：通俗结论、原因分析（咨询类提问则显示"要点说明"）、触发条件（咨询类不显示）、**代码位置（文件:行号 + 片段）**、待与研发确认项，以及可信度标签与引用校验统计。
5. 分析结束后在底部输入框**直接追问**（携带此前轮次结论作为上下文）；分析中仍可输入，发送按钮暂不可用。会话列表支持删除会话。
6. **发截图**：直接 Ctrl+V 粘贴（或点「截图」按钮/拖拽），可附最多 3 张；红框标注问题位置效果更好。若默认模型不支持图片输入，页面会提示，请让管理员更换视觉模型或在配置页重新测试。
7. **换模型 / 调思考程度**：输入框工具条（截图按钮左侧）有「模型」「思考」两个下拉。思考档位：**不思考**（最快最省，适合查函数/看配置）、**快速**（默认）、**标准**、**深度**（复杂逻辑，耗时明显变长）。选择**保存在会话上**——换电脑或换浏览器打开同一会话，下拉仍是你上次选的值；每一轮实际用了哪个模型与档位，在该轮分析过程里可查。

> 无权限的产品可在【产品列表】点"申请权限"，由管理员在【权限审批】中处理（被拒会显示原因，可补充后重新申请）。
> 侧栏「用量统计」对**所有登录用户**可见（看自己的用量；管理员可切换查看低角色账号与 Embedding）。
>
> 管理员另有：【全部问答】跨用户检索提问、【审计日志】追溯写操作、【质量报表】看完成率 / 引用校验通过率 / 反馈分布 / 工具调用成功率与参数错误率，以及坏例清单、【测试集】回归用例管理与跑批、【系统设置】配置定时同步 / 每日提问上限 / 语义检索（含**构建并发数**）、【语义索引】按分支构建 / 重建索引并查看排队与进度。

## 本地开发

依赖：Python 3.12+（容器固定 3.12-slim；本地 `.venv` 用 3.13 也可以，`Path.walk` 等 3.12 特性已在用）、**Node 22+**（前端测试依赖 jsdom 31 / undici 8，均要求 Node ≥ 22；Node 20 已 EOL）、git；**强烈建议装 ripgrep**（`rg`，没有时自动退化为纯 Python 遍历，大仓库会明显变慢）。

```bash
# 后端（需本机 git + ripgrep，数据库可用本地 PostgreSQL）
cd backend
python -m pip install -r requirements.txt
export DATABASE_URL=postgresql+psycopg://codeqa:codeqa@localhost:5432/codeqa   # bash 语法
python -m uvicorn app.main:app --reload --port 8000
# PowerShell 写环境变量：$env:DATABASE_URL="postgresql+psycopg://..."  然后单独一行执行 uvicorn

# 前端
cd frontend
npm install
npm run dev   # http://localhost:5173，已代理 /api → localhost:8000
```

### 一键启动脚本（Windows，推荐）

仓库根目录 `scripts/` 下有两个批处理，双击或在终端执行即可：

```powershell
.\scripts\start-backend.cmd     # 终端 A：切到 backend、用 SQLite demo 库、优先使用 .venv、带 --reload
.\scripts\start-frontend.cmd    # 终端 B：切到 frontend 跑 npm run dev（5173）
```

- 脚本会**优先使用项目根目录的 `.venv`**（`uv venv .venv --python 3.13` 创建，依赖用 `uv pip install -r backend/requirements.txt` 装），避免用到 PATH 上没有依赖的裸 Python。
- 脚本文件必须是 **CRLF** 换行，用 LF 会导致 `cd`/`set` 解析错乱（表现为 `cwd` 没切过去、`No module named 'app'`）。
- **编码**：`start-backend.cmd` 里设了 `PYTHONUTF8=1`。中文 Windows 的 Python 默认按 **cp936** 处理管道与文件编码，而 git 输出 UTF-8——不设这个变量时后端日志会刷 `UnicodeDecodeError`，严重时导致同步任务失败（代码层已显式指定 UTF-8 兜底，此变量是系统级保险）。手动起 uvicorn 时也建议先 `set PYTHONUTF8=1`。
- **结构升级**：拉到带新迁移的代码后，先 `cd backend && alembic upgrade head` 再启动（自动纳管只在空库/老库 stamp 时生效）。SQLite 演示库升级会整表重建（`batch_alter_table`），大库升级后可用 `VACUUM` 回收空闲页，升级前先备份 `data/demo.db`。
- 直接写 PowerShell 一行式环境变量时注意：`$env:A="1" python ...` 是 bash 语法，PowerShell 会报"意外的标记 python"；要么用分号/换行分开，要么直接用上面的脚本。

### 无 Docker / 无 PostgreSQL 的快速演示

```bash
# 终端 1：后端用 SQLite（仅用于体验，生产请用 PostgreSQL）
cd backend
DATABASE_URL="sqlite:///./data/demo.db" DATA_DIR="./data" \
  python -m uvicorn app.main:app --port 8000

# 终端 2：前端构建并预览
cd frontend && npm install && npm run build && npm run preview -- --port 4173
# 访问 http://localhost:4173，登录 admin / admin123
# 注：仅当 data/demo.db 是全新生成时口令才是 admin123；库已存在且改过口令时，
#     用 scripts/reset_admin_password.py 重置，不要删库。
```

> 注意：`data/demo.db` 就是这个演示环境的**全部数据**（用户、产品、项目、提问、模型配置）。
> 删掉它就等于恢复出厂设置（管理员口令会重新变回 `ADMIN_PASSWORD` / `admin123`）。
> 只是想重置密码，请用下面的 `reset_admin_password.py`，**不要删库**。
> 另外 `vite preview` 只监听 `[::1]`，请用 `localhost` 访问，`127.0.0.1` 会连不上。

### 重置管理员密码（不删库）

```bash
cd backend
# 改成指定口令（账号不存在会自动创建为超管，账号被停用会一并启用）
python scripts/reset_admin_password.py --username admin --password 你的新口令

# 不想自己起口令：自动生成一个 16 位强随机口令并打印
python scripts/reset_admin_password.py --username admin

# 只预览将改哪个账号，不落库
python scripts/reset_admin_password.py --username admin --password xxx --dry-run
```

脚本读同一个 `DATABASE_URL` / `.env`，执行前会先打印目标库，避免改错环境；
只更新密码哈希与启用状态，不动产品授权、提问记录等其它数据。

Docker 部署时在容器内执行：

```bash
docker compose exec backend python scripts/reset_admin_password.py --username admin
```

### 一键回归（发版前必跑）

```bash
cd backend
./.venv/Scripts/python.exe scripts/run_all_tests.py   # Windows
# 或 python scripts/run_all_tests.py                   # Linux / 容器内

# 只跑某几个
python scripts/run_all_tests.py test_mcp.py test_folding.py
```

串起 6 个自包含脚本（各自临时库 + 临时仓库 + 假向量，**不碰真实库、不打真实 embedding API**）：

| 脚本 | 验证内容 |
| --- | --- |
| `test_dense_schema.py` | 编码口径变更必须全量重算；口径一致时不误伤复用 |
| `test_index_resume.py` | 断点续建：中断留半成品 → 续建只补差额 → force 重建全复用（零调用） |
| `test_embed_batching.py` | embedding 批量 / 并发策略与服务商上限识别 |
| `test_folding.py` | 上下文折叠 |
| `test_hybrid_search.py` | 词法 BM25 + 向量 + RRF 融合 |
| `test_mcp.py` | MCP 通道 |

全部通过输出「6 个脚本全部通过」，任一失败退出码 1（可直接接 CI）。`test_hybrid_db.py` 依赖预置数据，未纳入一键回归。

前端单测：

```bash
cd frontend && npx vitest run     # 5 个文件 / 65 例
```

### 冒烟测试（不依赖 Gitea / 大模型）

```bash
cd backend
python scripts/smoke_local_repo.py
```

该脚本会创建一个本地 Git 仓库，验证「同步 → 解析分支 → 建工作副本 → 代码检索 → 读文件」全链路。

> 脚本会把 `DATABASE_URL` 与 `DATA_DIR` 都指向临时目录，**不会碰你的 `data/demo.db` 和 `data/repos/`**。如果你新增类似的测试脚本，请务必同时隔离这两个变量：仓库目录按 `project_id` 命名（`data/repos/{id}.git`），临时库的自增 id 会从 1 开始，只隔离数据库而不隔离 `DATA_DIR` 会误改真实项目的镜像。

## 密钥安全设计（LLM API Key / SSH 私钥）

### 密钥流转

1. 管理员在浏览器表单输入 Key → 仅该次 POST 请求体中出现明文（HTTPS 内网传输）。
2. 后端用 Fernet（AES-128-CBC + HMAC）加密后入库，同时只额外保存**末 4 位**用于展示。
3. 列表 / 详情接口**不解密**，只返回 `****wxyz` 形态的掩码；不返回任何明文前缀。
4. 编辑配置时点"测试连通"走 `POST /llm-configs/{id}/test`，由服务端用库中密钥发起，**明文不再经浏览器**。
5. 分析提问时才在**内存中**解密，交给 OpenAI SDK 使用；密钥不写文件、不写数据库日志。
6. 所有异常文本经 `services/sanitize.py` 脱敏后才落库或返回前端（防上游 SDK 报错带出 `sk-xxx`、`Bearer xxx`、`?key=xxx`）。
7. 显式把 `openai` / `httpx` / `httpcore` 的日志级别压到 WARNING——这些库的 DEBUG 日志可能打印请求头（含 Authorization）。

### 仍需运维层面守住的风险

| 风险 | 影响 | 应对 |
|---|---|---|
| `SECRET_KEY` 泄露或沿用默认值 | 拿到数据库即可解密所有 Key / SSH 私钥 | 已加启动强校验（prod 拒绝弱密钥）；`.env` 不入 Git、不进镜像、不发工单 |
| 数据库备份与 `.env` 同处存放 | 备份 + 密钥 = 明文 | 两者分开保管；备份盘加密 |
| 管理员账号被盗 | 可改产品/项目与用户授权，但看不到明文 Key，**也不能改大模型配置与 embedding 配置**（写权限已收窄到超管） | 强密码、最小授权、及时禁用离职账号（审计日志已覆盖写操作与登录事件，可追溯） |
| 录入 Key 的那台电脑 | 浏览器内存 / DevTools 可见明文 | 在可信终端录入，避免公用机；录完关闭页面 |
| 反向代理日志 | 若 Key 放在 URL 参数里会进 access log | Key 只放 `Authorization` 头；不要用 `?key=` 形式的网关地址 |
| 代码内容发往外部模型 | 不是 Key 泄露，但属**源码出网**（已确认允许外部 LLM，不作拦截） | 交付时向使用方明确告知；敏感仓库可改指向内网 LLM 网关（Base URL 换掉即可） |

### 建议的 Key 管理习惯

- 每个环境（开发/测试/生产）用独立的 Key，并设置额度与告警。
- 定期轮换；人员变动后立即轮换。
- 不在群聊、工单、截图中粘贴 Key；录 Key 时避免截屏。

## 登录会话安全设计

| 机制 | 说明 |
| --- | --- |
| 短效访问令牌 | JWT 30 分钟（`ACCESS_TOKEN_EXPIRE_MINUTES`），只存前端**内存**，不写 localStorage——泄露窗口分钟级 |
| 刷新令牌 Cookie 化 | 7 天刷新令牌由后端写入 **HttpOnly + SameSite=Strict Cookie**（Path=/api/auth），页面脚本读不到，XSS 偷不走；跨站请求带不上 Cookie，免疫 CSRF |
| 旋转 | 每次刷新作废旧令牌、签发同家族新令牌；库里只存 SHA-256 摘要 |
| 复用检测 | 已吊销令牌再次出现（典型：令牌被复制后两边各自刷新）→ **吊销整个登录家族** + 审计告警，强制重新登录 |
| 客户端指纹 | 刷新时比对「浏览器家族 + 平台」粗指纹；令牌被搬到别的设备会被拒。刻意忽略版本号，浏览器升级不误杀 |
| 设备管理 | 个人中心可见全部登录设备（按登录聚合），可踢单台或「退出其他设备」 |
| 登录唯一性 | **单账号单会话**（后登录者胜）：每次新登录刷新账号「登录纪元」（写进访问令牌 `ep` 声明），其它设备的令牌立即失效（不等 30 分钟自然过期），刷新令牌家族按 `login_superseded` 吊销；被顶设备由前端心跳发现并弹「您的账号已在其他地方登录」确认框回登录页；同浏览器重复登录沿用纪元，多标签页互不误踢 |
| 吊销矩阵 | 改密（其他设备全掉线 + 换纪元，当前设备无缝换新）/ 管理员重置口令 / 禁用账号 → 全部令牌（含已发出的访问令牌）立即失效 |

生产部署（https）无需额外配置，`APP_ENV=prod` 自动带 `Secure`；本地 http 调试保持默认。

## 已知限制

- **语义检索不覆盖历史版本**：会话冻结的 `base_commit` 生效后，本轮的读文件/搜索都固定在那个 commit，但语义索引是「一分支一份、只存最新 commit」，因此老会话追问时 `semantic_search` 会明确降级到 `search_code`（不会拿新版本索引配旧版本文件）。
- **单进程**：SSE 进度与「取消」依赖进程内事件总线，所以 `TASK_QUEUE=inline` + 单 backend 实例是当前唯一完整体验；celery 多 worker 只能拿终态。
- **并发分析同一分支**会共享同一份 worktree（已加进程内引用计数，跨进程不互斥），高频并发下仍是串行瓶颈。
- **语义检索：Postgres 下走 pgvector**（加速表 `code_chunk_vectors`，`<=>` 余弦 top-k）；SQLite / 扩展缺失时自动降级为 numpy 全量扫描。`code_chunks.embedding`（bytea）仍是唯一事实来源，向量表可随时清空重建；索引**构建**期的内存峰值（全仓分块 + 跨分支旧向量复用）仍在应用层，大仓重建时可见。
- **前端只有单元测试，没有页面级 E2E**：`frontend/src/__tests__/` 覆盖流式解析、断线重连、反馈栏与 API 契约（vitest，5 个文件 / 65 例）；菜单高亮、弹窗、轮询等页面行为仍靠手点验证。

## 设计取舍

| 取舍 | 选择 | 理由 |
| --- | --- | --- |
| 执行模型 | 单实例 + 进程内事件总线 | SSE 进度与「取消」都在内存里，跨进程拿不到；单实例的并发能力够用 |
| 检索策略 | 三工具互补 + 混合召回（向量 + BM25，RRF 融合） | 代码检索里「精确标识符」与「描述功能」是两类问题，单靠向量会漏掉前者 |
| 上下文成本 | 规则折叠（不调模型二次摘要） | 折叠的输入已是结构化结论，再调一次模型等于多付一次全量输入 |
| 评分方式 | 五类硬指标（关键词 / 期望文件 / 引用校验 / 置信度下限 / 应拒答，不用 LLM-as-judge） | 判分稳定、可复现，换模型后仍能横向比较 |
| 工具通道 | 进程内直调为默认，MCP 可切换 | 内网自用场景下多一跳序列化没有收益；MCP 的价值在于同一批能力可被其它客户端复用 |
| 索引口径 | 按分支一份、按 commit 冻结 | 不同工程人员要对不同发行分支并行提问，且结论必须可复现 |

## 许可证

[MIT](LICENSE)。

## 参与贡献

- 提问题 / 提需求：用 [Issue 模板](.github/ISSUE_TEMPLATE)（请先脱敏日志里的 IP、域名、Key 与客户信息）；
- 提 PR：请按 [PR 模板](.github/PULL_REQUEST_TEMPLATE.md) 附上本地自测结果；
- 安全问题：**不要**开公开 issue，按 [SECURITY.md](SECURITY.md) 的渠道私密上报。

