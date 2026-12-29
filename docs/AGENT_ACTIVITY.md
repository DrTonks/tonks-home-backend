# Agent 活动采集与历史补传

活动热力图使用 `messageCount` 决定颜色，`toolCallCount` 只作辅助统计。若工具数量持续增加而消息数为 0，优先核查本机日志格式与采集器版本，不要按工具数量伪造消息记录。

## 采集规则

- Claude Code：保持原有主会话消息、主会话及子代理工具调用的统计方式。
- Codex：兼容旧 `event_msg.user_message/agent_message` 和新 `response_item.message`；忽略系统上下文、推理与自动权限审查会话。
- 同时扫描 `$CODEX_HOME/sessions` 与 `$CODEX_HOME/archived_sessions`；未配置时默认 `~/.codex`。
- 使用 `session_meta.id` 归并续接文件，并去除归档/活动文件的重复记录。新旧消息镜像按会话、角色、内容指纹及相邻时间配对，正常重复发言仍计数。
- 日期按 UTC 聚合，保持既有上报习惯。缓存与服务器的同机同日计数仍只增不减，重复补传不累加，其他机器的数据独立保留。
- 内容指纹只用于内存去重；缓存和请求正文仅包含每日消息数、会话数、工具数及机器标识。管理员认证使用 `X-Admin-Secret` 请求头。通过公网访问时请使用服务器提供的 HTTPS 地址。

## 增量扫描和启动

Windows 的 `start_server.bat` 让设备上报立即启动。活动统计在同一窗口内以较低优先级运行一次，失败或缺少管理员密钥时不影响设备心跳。若自启动目录存的是旧版批处理副本，改用指向仓库根目录 `start_server.bat` 的快捷方式，不要同时运行两份。

- 首次扫描保留全部历史，后续按文件标识、文件名、大小和修改时间识别变化。在文件系统提供稳定文件标识时，同盘归档或恢复、文件名及内容均未变化的 Codex 记录可沿用索引。缺少标识时按完整路径匹配。首次发现、归档前有新增或同一会话的其他分段发生变化时仍要重算。Codex 会话可能横跨多天和多个文件，归档或恢复时还会出现重复记录。采集器会合并受影响的同一会话的全部文件重新去重，变更很大的单个会话仍可能需要数秒。`--days` 只限制上传范围，默认 30 天，不按目录日期丢弃续写活动。
- `.agent-activity-index.json` 默认位于仓库根目录。它只保存文件及会话的散列标识、关联关系和逐日计数，无路径明文、消息内容或消息指纹，不上传。指定 `--cache-file` 时索引放在该文件旁并追加 `.sleepy-index` 后缀，也可单独指定 `--index-file`。原来的每日汇总缓存继续使用，既有数据仍按每项最大值合并。
- 缺失、损坏或版本不匹配的索引会自动重建。若外部编辑器改动日志时保留了相同的文件标识、字节数和修改时间，可用 `--rebuild-index` 强制全量重算。排查时加 `--dry-run` 不会更新索引、汇总或上传。只需重传已有统计时可用 `--no-compute` 跳过扫描。
- 日志分别显示本机计算与网络上传耗时。调整过滤或去重规则时同步递增采集器的 `_INDEX_VERSION`，确保已有索引失效。

## Windows / macOS 更新与补传

1. 找出实际启动脚本、计划任务或 LaunchAgent 所使用的采集器路径、Python、环境变量与 `SLEEPY_MACHINE_ID`。保留原机器标识，防止同一机器变成新的统计来源。
2. 仓库根目录 `upload_agent_stats.py` 是兼容入口，依赖同仓库的 `clients` 包。若现有任务使用独立复制的单文件采集器，应更新为 `clients/upload_agent_stats.py` 的实现文件，或改为调用完整仓库中的兼容入口。
3. 备份当前采集器及 `~/.claude/stats-cache.json`（或既有自定义缓存），不要删除/修改原始会话日志。
4. 使用既有运行环境执行只读检查：

   ```sh
   python3 upload_agent_stats.py --dry-run --days 90
   ```

   此命令不修改缓存、不发送请求。配置了 `CODEX_HOME`、自定义缓存或机器 ID 的任务，应沿用原配置。

5. 确认读取到本机真实日志后，用既有 `SLEEPY_SERVER_URL`、`SLEEPY_ADMIN_SECRET` 环境变量运行：

   ```sh
   python3 upload_agent_stats.py --days 90
   ```

   不要把真实密钥写进命令行、文档或 Git。实际上传会复用有效索引、重新计算变化部分并更新缓存，随后提交每日汇总。

6. 核对云端该机器的每日计数、上传时间及公开 `/agent-activity` 返回的 `intensity`。确认定时任务下次仍调用新版采集器。

本次修复只涉及本机采集器，不需要发布网站前端、替换云端服务代码或重启 PM2/Apache。各机器分别计算，另一台机器没有原始日志时无法代为补算。

## 回归测试

```sh
python3 -B -m unittest discover -s tests -p 'test_upload_agent_stats.py' -v
python3 -B -m unittest discover -s tests -p 'test_client_entrypoints.py' -v
```
