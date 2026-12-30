# Sleepy · Tonks Home Backend

为 Tonks 主页与博客提供共享数据的 Python API 服务：从设备在线状态、日历与音乐，到文章统计、评论、段评和桌宠 AI。前端独立发布，动态数据由后端持久化。

[API 文档](API文档.md) · [代码地图](docs/PROJECT_MAP.md) · [部署与回退](docs/DEPLOYMENT.md) · [本地验收](docs/REFACTOR_VALIDATION.md) · [邮件通知](docs/EMAIL_NOTIFICATIONS.md) · [桌宠搜索](docs/PET_SEARCH.md)

## 项目地图

这四个项目共同组成 Tonks 的个人站点与写作工具，各自保留独立仓库、依赖与发布流程。按需要克隆即可，无需额外的总仓库。

| 项目 | 职责 | 使用入口 |
| --- | --- | --- |
| [tonks-home](https://github.com/DrTonks/tonks-home) | 个人主页、状态卡片、音乐与桌宠交互 | [tonks.top](https://tonks.top/) |
| [tonks-blog](https://github.com/DrTonks/tonks-blog) | 文章、主题、静态构建与博客预览适配器 | [blog.tonks.top](https://blog.tonks.top/) |
| [tonks-home-backend](https://github.com/DrTonks/tonks-home-backend) | 状态、音乐、社区 API 与独立对话服务 | 源码目录常用名 `sleepy` |
| [tonks-obsidianEditor](https://github.com/DrTonks/tonks-obsidianEditor) | Obsidian 格式插入、表单与按需博客预览 | 安装到博客 `src/content/.obsidian/plugins/tonks-blog-tools/` |

```mermaid
flowchart LR
    O[Obsidian 插件] -->|编辑 Markdown| C[博客 src/content]
    B[tonks-blog] -->|配置、样式与预览适配器| O
    C -->|Astro 构建| W[blog.tonks.top]
    H[tonks-home] -->|Vite 构建| P[tonks.top]
    W -->|评论、点赞、统计 API| S[sleepy / tonks-home-backend]
    P -->|状态、音乐、互动 API| S
    P -->|文字聊天与管理员通话| D[nichika_call]
    S -.->|同仓库独立部署| D
```

博客可单独构建静态页面。动态互动需要后端。Obsidian 插件是可选的本地写作工具，不参与线上服务，也不要求启动 Astro。博客仓库的本地目录沿用 `blogExample`，与 GitHub 上的 `tonks-blog` 是同一个项目。

## 服务与数据

本项目从早期 `sleepy` 状态服务扩展而来。[主页](https://tonks.top/) 和 [博客](https://blog.tonks.top/) 分别构建，两者共用这里的 API。

| 需要什么 | 运行哪个入口 | 主要职责 |
| --- | --- | --- |
| 主页卡片、状态上报 | `python server.py` · 默认 9010 | Flask + Waitress 提供设备状态、天气、日历、待办、GitHub 贡献和 Agent 热力图 |
| 社区和阅读统计 | 同一主服务 | 站点访问量、文章浏览与点赞、评论、段评、弹幕、投票及友链 RSS 缓存 |
| 音乐与桌宠问答 | 同一主服务 | 曲库和媒体文件、桌宠问答及[限额搜索](docs/PET_SEARCH.md) |
| 自由聊天与管理员通话 | `python -m nichika_call` · 本机 9017 | 独立提供日花和普瑞赛斯的访客文字聊天、管理员聊天与视频电话 |

主服务使用 Python 3.10+。它通过 `Runtime` 管理依赖，个人配置和状态存入 JSON，统计、社区等数据分库存入 SQLite。部分锁与缓存保存在单个进程内，扩容前需单独处理一致性。博客构建后还需同步评论映射和投票清单。

Agent 热力图接收按日汇总的 Claude Code 和 Codex 活动量，不包含会话原文、工具输出或 token 用量。线上曲库、私人音频和运行数据库均不随源码分发。制作歌词可参考本地[歌词工作台](tools/lyric_studio/README.md)及其 [Worker 配置](tools/lyric_studio/WORKER.md)。

## 快速开始

1. 克隆仓库并创建虚拟环境。

   ```powershell
   git clone https://github.com/DrTonks/tonks-home-backend.git sleepy
   cd sleepy
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

2. 复制并填写私有配置。

   ```powershell
   Copy-Item example.jsonc data.json
   Copy-Item .env.example .env
   ```

   `data.json` 只保存状态列表、日历、音乐、待办等运行时数据；在 `.env` 中填写 `SLEEPY_STATUS_SECRET`、`SLEEPY_ADMIN_SECRET`、`SLEEPY_GITHUB_TOKEN` 和 AI 配置。两者都已被 Git 忽略，不能提交。

3. 启动服务。

   ```powershell
   python server.py
   ```

   服务启动时自动读取与 `server.py` 同目录的 `.env`，已存在的进程环境变量优先级更高。监听地址由 `SLEEPY_HOST`、`SLEEPY_PORT` 控制。生产环境建议由 Apache/Nginx/Caddy 反向代理并启用 HTTPS。单层本机代理保持 `SLEEPY_TRUSTED_PROXY=127.0.0.1` 和 `SLEEPY_TRUSTED_PROXY_COUNT=1`；如增加 CDN 或代理层，必须按实际可信链调整。

主服务的完整接口见 [API 文档](API文档.md)。

### 按需启用自由聊天

使用 Python 3.11+ 和已安装主服务依赖的环境，按[对话服务说明](nichika_call/README.md)配置模型和语音密钥，在另一个终端运行以下命令。

```powershell
python -m pip install -r nichika_call/requirements.txt
python -m nichika_call
```

将 `/api/nichika/` 的 HTTP 与 WebSocket 请求转给 `127.0.0.1:9017`。主页的公告和固定台词使用预生成音频，静态播放无需运行这项服务。

- 两个角色共享访客文字额度。每浏览器每天 5 条、同一网络 10 条、全站 50 条，按最先用尽的一项限制。请求模型前扣除，北京时间零点重置。管理员通话单独鉴权。
- 普瑞赛斯以人形出现时，访客主动发送消息才会附带相遇阶段、停留时长档位、最近互动、音乐状态和天气码。该附加信息不含城市、曲名或记忆笔记。旧服务未声明支持时，客户端仅发送正文。

## 发布到现有云服务器

### 主服务与通知进程

首次在本地执行 `pnpm install`，并按上文安装 Python 依赖。之后运行 `pnpm ship`：先运行单元测试和隔离数据的服务预检，再打包、上传、在云端再次预检、备份被替换的代码、重启 `sleepy-server` 和 `sleepy-notifications`，最后检查 PM2 与 HTTP 健康状态。失败时会恢复这次替换的代码。仅检查本地用 `pnpm ship:check`；只上传并验证、不切换线上服务用 `pnpm ship:dry-run`。

默认读取相邻目录的私有 `serverSSH.txt`（两行分别为 `user@host` 和密码），也可用 `DEPLOY_HOST`、`DEPLOY_USER`、`DEPLOY_PASS` 或 `DEPLOY_KEY_FILE`。普通 `pnpm ship` 保留云端 `.env` 和全部运行数据；需要更新配置时明确执行 `pnpm ship --env-file /path/to/production.env`，它会先备份云端旧 `.env`，再随代码一起切换和验证。`--env-file` 指向准备好的**生产**配置文件，不会自动拿开发配置覆盖线上。详细限制、回退位置和 PM2 环境变量优先级见 [部署文档](docs/DEPLOYMENT.md)。

### 独立对话服务

在发布机上运行 `pnpm install --frozen-lockfile` 和 `python -m pip install paramiko`，并按[对话服务说明](nichika_call/README.md)核对 SSH 主机和部署依赖。只改聊天或通话时，先将相应提交推送到 `origin/main`，核对部署版本后再执行以下命令。两种发布流程互相独立。

```powershell
pnpm ship --nichika --dry-run
pnpm ship --nichika
```

对话服务由 systemd 管理。依赖、备份、健康检查与回退见[对话服务说明](nichika_call/README.md)。

## 文章浏览量与站点访问量

文章浏览量存放在独立的 `analytics.sqlite3` 中，首次访问统计接口时自动创建，
不会对 `data.json` 做高频整文件写入。同一匿名访客、同一文章在 30 分钟内只计一次。
博客与个人主页还通过 `/blog/site-visits` 共用一个站点访问总数，并按前端页面会话去重。

- `SLEEPY_ANALYTICS_DB`：可选，覆盖 SQLite 文件路径。
- `SLEEPY_ANALYTICS_SALT`：可选，用于匿名访客哈希；未配置时回退到 `SLEEPY_ADMIN_SECRET`。
- `SLEEPY_CORS_ORIGINS`：可选，逗号分隔的允许来源；同源反向代理部署无需配置。
- `SLEEPY_SENIVERSE_API_KEY`：心知天气私钥，仅供服务端 `/weather` 使用；禁止放入前端 `VITE_` 环境变量。服务端以可信代理解析出的访客 IP 查询城市、实况和明日预报，并只缓存加盐 IP 哈希。
- `SLEEPY_RECOMMENDATIONS_DB`：可选，推荐收件箱和普通访客每日额度的 SQLite 路径。未配置时自动使用程序目录下的 `recommendations.sqlite3`；普通物理机部署且代码目录持久、可写时无需额外配置。仅在容器临时文件系统、多实例或数据与代码分离部署时建议显式指向持久卷。

## 博客点赞与评论

博客互动数据使用独立的 `community.sqlite3`，不会写入静态博客文件：

- 点赞目标仅允许关于本站、友链和合法文章 slug；同一匿名客户端对同一目标最多贡献一个当前点赞，再次点击可取消。
- 普通页面评论支持 `about` 和 `friends`；文章及段评由发布清单决定是否开放，支持回复。昵称、邮箱和内容必填，网站可选；邮箱当前只做格式校验，不代表已验证身份。管理员可使用已有 `SLEEPY_ADMIN_SECRET` 发布带“站长”标识的评论并软删除评论及回复。
- 公开 API 永不返回邮箱或内部身份哈希。原始邮箱仅保存在服务端 SQLite 中，供头像代理、后续管理端联系和审核历史使用；备份和迁移该数据库时应按含个人信息的数据处理。
- `/blog/community/avatar/<comment_id>` 支持 QQ、GitHub 个人主页和 Gravatar。未填写网站且 Gravatar 无头像时会使用完整邮箱搜索 GitHub，失败时返回本地 SVG。详见 [评论头像](API文档.md#评论头像)。
- 友链申请写入 `friend_link_applications`，状态初始为 `pending`，不会自动修改博客静态 `public/data/friends.json`；提交时返回一次性追踪 token，数据库只保存摘要，访客可凭 token 查询自己的审核结果，管理员管理接口可供外部管理站接入。
- 评论审核使用独立的 `comment_moderation_prompt.md`，不会载入桌宠 persona。模型输入包含同一标准化邮箱哈希对应的历史发言，但不包含邮箱地址。
- 明确广告或灌水会被拒绝；不确定或模型不可用的评论保存为 `pending` 且不公开，待后续管理端处理。
- 邮箱、客户端与 IP 哈希共同受短时/每日防刷限制；服务端不保存原始 IP。

相关配置：

- `SLEEPY_COMMUNITY_DB`：可选，覆盖互动 SQLite 路径。
- `SLEEPY_COMMENT_MINUTE_LIMIT`：单一身份维度每分钟评论次数，默认 3。
- `SLEEPY_COMMENT_DAILY_LIMIT`：邮箱、客户端和 IP 哈希任一维度的每日评论次数，默认 20。
- `SLEEPY_LIKE_MINUTE_LIMIT`：单一身份维度每分钟点赞切换次数，默认 30。
- `SLEEPY_COMMENT_HISTORY_CHARS`：发送给审核模型的历史字符预算，默认 12000；超出后较早记录改为状态计数，近期原文仍会保留。
- `SLEEPY_FRIEND_APPLICATION_MINUTE_LIMIT`：单一身份维度每分钟友链申请次数，默认 2。

完整回归测试：

```powershell
python -m unittest discover -s tests -v
```

## Windows 本地上报助手

`start_server.bat` 同时启动以下两项任务。建议在 Windows 的 `shell:startup` 里只保留指向仓库中该文件的快捷方式，避免旧副本沿用串行启动。

1. `upload_agent_stats.py` 在后台以较低优先级统计一次本机 Claude Code 和 Codex 活动量。首次建立索引，以后仅重新解析变动的会话及其相关文件。详见[活动采集和补传](docs/AGENT_ACTIVITY.md)。
2. `report_app.py` 每 5 秒检查当前会话的空闲时长和前台应用。应用或锁屏状态变化时上报，保持同一应用时每 120 秒续报。连续 10 分钟无输入时上报一次“关机中”，恢复操作后重新上报，即使应用未变。看视频、阅读时若全程无输入也会按空闲处理。

空闲时长在本机用 Windows GetLastInputInfo 计算，不上传按键、鼠标坐标或空闲时长。读取失败时停止续报，由服务端超时兜底。修改时间阈值请查看 `clients/status_heartbeat.py`，心跳周期须小于服务端 600 秒超时。更新客户端后需重新启动本机上报脚本，云端部署不会更新已有进程。

仓库中的 `前台应用状态.macro` 是对应的 MacroDroid 示例；导入前请把其中的示例 URL 和密钥替换为自己的值。

如需运行第二项 Windows 前台应用上报，另安装其可选依赖：

```powershell
pip install -r requirements-windows-client.txt
```

先复制配置模板：

```powershell
Copy-Item local.env.bat.example local.env.bat
```

然后编辑 `local.env.bat`：

- `SLEEPY_PYTHON`：本机 Python 的绝对路径。
- `SLEEPY_SERVER_URL`：部署后的服务根 URL，不要以 `/` 结尾。
- `SLEEPY_STATUS_SECRET`：与服务器 `.env` 中的同名配置保持一致。
- `SLEEPY_ADMIN_SECRET` 与服务器 `.env` 中的同名配置保持一致。未配置时只运行前台应用上报。

`local.env.bat` 已被 Git 忽略。不要把真实地址、密钥或令牌写回脚本、示例文件或文档。

若单独使用活动统计脚本，先在当前环境设置上述服务器地址与管理员密钥。

```powershell
python upload_agent_stats.py --dry-run
```

可用 `--dry-run` 验证扫描结果而不发出网络请求。

## 配置与隐私

以下内容默认不会进入 Git：

- `data.json`：运行时状态、个人日历、音乐和待办等动态数据。
- `recommendations.sqlite3` 及其 `-wal`、`-shm` 文件：推荐内容及匿名每日额度；迁移时应停服后整体备份，容器部署需挂载持久卷。
- `community.sqlite3` 及其 `-wal`、`-shm` 文件：点赞、评论、邮箱及匿名额度；迁移时应停服后整体备份并限制文件访问权限。
- `.env`：服务端密钥、GitHub token、AI 密钥与静态运行配置。
- `local.env.bat` 与 `.env*`：本地地址和密钥。
- `部署指南.md`、本地诊断日志与上传的 `music/` 文件。

发布前请执行：

```powershell
git status --short --ignored
git diff --cached --stat
git diff --cached --check
```

重点确认暂存区中没有 `data.json`、`local.env.bat`、IP 地址、域名、访问令牌、密码或个人内容。若文件此前已被 Git 跟踪，`.gitignore` 不会自动停止跟踪；请先使用 `git rm --cached <file>`，再提交。

## 安全建议

- 不要通过 URL 查询参数长期传递高价值密钥；本项目沿用这一兼容接口，公网部署时应使用 HTTPS，并考虑改为请求头鉴权。
- 请为 `SLEEPY_STATUS_SECRET` 与 `SLEEPY_ADMIN_SECRET` 使用不同的随机值，并在 Linux 上执行 `chmod 600 .env`。
- GitHub token 最小化授权，避免写入权限；不需要 GitHub 卡片时留空即可。
- 服务对外开放前，请在反向代理、防火墙和访问日志层面做好限制。
