# 日花与普瑞赛斯的自由聊天和管理员视频电话

个人主页开发服务器把 /api/nichika/ 单独转到本服务。只监听 127.0.0.1:9017，不会更改 Waitress、线上接口或 PM2。Python 3.11 及以上，在 sleepy 根目录安装原后端依赖以及本模块的 requirements.txt。

## 本地运行

使用原有的 SLEEPY_ADMIN_SECRET、SLEEPY_AI_ENDPOINT、SLEEPY_AI_API_KEY、SLEEPY_AI_MODEL。默认使用 DeepSeek。用 NICHIKA_FISH_KEY_FILE 指向只存放 Fish 密钥的本地文件，或在后端设置 FISH_AUDIO_API_KEY。推荐只授权 realtime:write，设置消费上限。只读后端环境变量和根目录不受版本控制的 .env。禁止把密钥写入前端变量。

```powershell
python -m pip install -r nichika_call/requirements.txt
$env:NICHIKA_FISH_KEY_FILE = '本机密钥文件的完整路径'
python -m nichika_call
```

另一个终端在主页目录运行 `pnpm dev`。用 localhost 或 127.0.0.1 访问，切换到日花或普瑞赛斯，登录管理员后右击选择「自由聊天」或「视频电话」。开发时「预览来电」为日花模拟圣诞来电，为普瑞赛斯模拟「接收到未知信号」。预览不计入每日主动来电次数，接听后会建立真实通话。访客只能使用限额文字聊天。主动来电、拨号、余额和原管理员通道仍要求管理员权限。

## 访客文字聊天

- 访客请求 `POST /api/nichika/guest-access?mode=chat&character=nichika`。另一个可选角色为 `priestess`。只通过 `X-Visitor-Id` 传递浏览器随机生成的 16 字节标识，编码为 32 位小写十六进制。不要发送管理员凭据。服务端返回 `ticket`、`character`、`remaining` 和 `limit`。失败时返回 `code` 和 `message`。
- 45 秒内连接 `/api/nichika/guest-chat`，首包只发送 `{"ticket":"…"}`。一次票据仅对应一个角色和一个网络，不能拨号或进入管理员通道。后续每次发送 `{"text":"…"}`，最多 200 个 UTF-16 码元，模型最多输出 160 tokens。准备就绪、回复完成、请求失败和额度耗尽的事件携带剩余条数。为防止中断连接反复消耗资源，请求模型之前即扣一次，失败也计入额度。
- 每天北京时间零点重置。两个角色合计每个浏览器 5 条、同一网络 10 条、全站访客 50 条，取三者剩余额度的最小值。访客每分钟全站最多 15 条、同网 6 条。每个浏览器同时 1 个窗口、同网 2 个、全站 4 个，空闲 180 秒断开。匿名标识不等同于个人身份，刷新页面沿用标识，清除存储后仍受网络和全站限制。同一 Wi-Fi 的多人可能共享网络限额。
- Apache 用 `REMOTE_ADDR` 覆盖专用来源头，后端只接受本机代理。若将来再加一层 CDN，需要在 Apache 正确配置可信代理。开发时回环地址共享网络额度。IPv6 按 /64 计。独立的 `guest_chat` 表只保存日期、当日带密钥摘要和计数，在服务启动及下一次扣额时清除旧数据。管理员凭据轮换会改变对访客及网络的摘要，不改变全站总额。
- 设置 `NICHIKA_GUEST_CHAT=0` 并重启本服务即可暂停访客入口。客用限额和并发常量在 `guest.py`，管理员用量独立。

### 普瑞赛斯人形彩蛋的可选场景

普瑞赛斯文字聊天的服务端若在 `ready` 中返回 `cameo: 1`，人形界面可在发送正文时附加 `cameo` 对象。普通聊天仍只发送 `text`，旧版服务端也只接收正文。握手、角色票据和计费规则不变。

```json
{"text":"工作证上的照片是什么时候拍的？","cameo":{"stage":1,"duration":0,"interaction":"badge","music":"quiet","weather":99}}
```

- `stage` 的 0～3 分别表示第 1、2～4、5～9、10 次及以后相遇。`duration` 的 0～2 分别表示当前可见陪伴时长小于 1 分钟、1 至不足 2 分钟、至少 2 分钟。
- `interaction` 取 `none/head/face/badge/case/poke/stay/weather/about`，`music` 取 `quiet/singing/listening`，`weather` 取 0～38 或 99。仅接受预定义场景，服务器自行生成对应描述。
- 只在主动发消息时携带上述状态，不上传城市、曲名、记忆笔记或本地历史。场景不写入用量记录。

## 选择角色

两个角色共用原有接口。管理员在发起通话或聊天时，通过 `POST /api/nichika/access?mode=phone&character=priestess` 申请一次性票据。文字聊天使用 `mode=chat`。省略 `character` 仍选中日花，显式传入时只接受 `nichika` 和 `priestess`。

- 成功响应含 `ticket`、`seconds` 和 `character`。选择普瑞赛斯时务必核对返回的角色。若缺少该字段或角色不符，请停止连接，以免旧服务按日花接听。
- 票据同时绑定模式和角色。连接 `/api/nichika/phone` 后首帧只发 `{"ticket":"…","occasion":"outgoing"}`，连接 `/api/nichika/chat` 后只发 `{"ticket":"…"}`。首帧附加角色、音色或提示词会令票据作废。切换角色时需重新申请票据并建立新会话。
- 服务端按 `engine.py` 的 `CHARACTERS` 表选择 `pet_ai/personas/nichika.md` 或 `pet_ai/personas/static.md`。两者共用安全规则与动作集合。电话只朗读日语首行，中文意译和动作标记仅返回页面。
- 切换角色不会重置通话占线状态、聊天频率或每日额度。两人各自的会话历史随连接关闭而释放。

## 视频电话的倾听与沉默

- 通话首包鉴权不变。收到带有 `silenceAware: true` 的 `ready` 后，页面才在就绪、静音和前后台切换时发送 `presence`，字段 `muted`、`hidden` 都是布尔值。服务端对每次正常说完的回答发 `playback_end`，浏览器实际播完后用同一个 `replyId` 回传 `played`。未升级的页面不发确认，也不触发追问。
- 播放确认后，前台未静音且连续收到真实麦克风帧时，日花约 10 秒、普瑞赛斯约 12 秒后做安静的动作，约 20 秒、23 秒后分别允许结合聊天记录追问一次。静音、进入后台或断流会清掉等待时间并撤销进行中的追问。服务端给语音接口补发的静音包不计入等待。识别出有效开口时发 `listening`，用户插话可以打断追问。丢弃临时转写或将其归为简短应声时，发送 `listening_end` 收回倾听动作。每次新回答都必须重新获得播放确认，追问本身不会触发下一次追问。
- 追问会消耗一次模型调用，与正常回答共用接通问候后的 40 轮上限，且不会延长 45 秒无语音期限。临近挂断时不再发起新追问。等待参数和追问口吻与音色统一配置于 `engine.py` 的 CHARACTERS 表，由服务端票据指定角色。底层语音帧和打断事件见 [Fish Duplex 协议](https://docs.fish.audio/api-reference/endpoint/websocket/duplex-api-converse)。

### 客户端倾听动作

- 只在服务端确认用户开口后，客户端复用原来的 16 kHz、40 毫秒 PCM 包，在内存短暂保留约两秒的相对音量以判断长句的停顿。不额外存储或上传音量、录音、文本，不推断情绪，不触发模型调用。
- 角色动作、时长和冷却在主页项目 phone/callReactions.ts 中维护。关闭本地节奏分析不改变语音传输、断句、打断、静默等待或计费。

## 管理员会话与费用

- 自由聊天只保留本次连接最近八轮，中文回答。每次最多 500 字，共享上限每分钟 15 条、每天 150 条。与原有的预设问答分开，不读私人记忆、执行命令或联网检索。
- 视频由当前角色的立绘呈现，不需要摄像头。登录管理员后由服务端验证管理员请求头，签发 45 秒单次票据。仅在点击接听或拨打后申请麦克风，成功后向 Fish Live 3 传输声音，向 DeepSeek 发送识别文本和当前会话。来电只发场景类别，不发生日日期或歌曲列表。站点不保存录音与聊天正文，第三方服务按其政策处理。
- 一次最多五分钟，连续 45 秒无语音结束，每日 1200 秒，共享一个通话名额。连接前保守预留五分钟，不够五分钟将不再发票。正常结束退回未用部分。额度计数仅包含日期、秒数、消息数，保存在当前用户目录 .tonks/phone-usage.sqlite3。保持单进程运行。端到端静音也计费，不能靠静音省钱。
- 日花沿用公告音色，可用 `NICHIKA_VOICE_ID` 覆盖。普瑞赛斯使用 Fish 社区日语音色 `19f22e57341749dd8927ede8f3b03766`，可用 `PRIESTESS_VOICE_ID` 独立覆盖。两项均只在服务端配置。本地可写入未跟踪的 `.env`。生产使用 `tonks-dialogue.service.d` 下的 systemd 覆盖配置，在 `[Service]` 中设置相应 `Environment=` 条目。生产服务不会从主后端的配置文件导入音色设置。
- 语音计费见 [Fish Duplex 文档](https://docs.fish.audio/features/duplex-api)。它和公告的 s3-pro-free 是独立产品，后者不能抵扣 Duplex 费用。
- 客户端读取系统时区，服务端每日额度按运行服务器的本地日期。关页面会挂断，停止服务用 Ctrl+C。
- 单元及离线集成测试不消耗 API 额度。运行 `python -m unittest discover -s nichika_call -t .`。


## 生产部署

独立进程只接收本机 Apache 的请求，核对精确的 HTTPS Origin，管理口令只发给本站 POST。聊天和语音各自需要一次性票据，WS 首包消费，不放在 URL 中。余额入口同样只接受管理员 POST，服务端合并 60 秒内的重复查询。自动来电前以不带鉴权的 HTTPS 请求检查 Fish 可达性，失败时不弹来电，不申请麦克风，15 秒后可重试。此检查不保证密钥可用。

- 部署机需要 Python 3.11+、paramiko、本模块的 requirements.txt 和 pnpm install --frozen-lockfile。SLEEPY_SSH_FILE 默认使用仓库上级的 serverSSH.txt，验证 known_hosts 或设置已独立核对的 SLEEPY_SSH_SHA256_HEX（SSH 公钥 SHA-256 十六进制指纹）。
- 服务器采用 Python 3.11+、systemd、Apache 2.4.47+，需 venv、proxy_http、headers。安装前确认 install.py 中的目录、虚拟主机与现网一致。将 Fish 密钥通过受保护的文件传输写入 /opt/tonks-dialogue/private/fish，root 专有目录 0700，文件 0600。不要放入仓库、URL、环境文件模板或前端。systemd 通过 LoadCredential 提供密钥和从 /var/sleepy/.env 筛选的管理员及 AI 配置。更换 Fish 文件后重启 tonks-dialogue，变更主后端的管理员口令或 AI 配置后重新发布独立服务。
- 语音需要实时权限，余额另需 billing:read，生产使用单独的只读文件 /opt/tonks-dialogue/private/billing，同为 root 专有 0600，由 systemd 以 NICHIKA_BILLING_KEY_FILE 传入。缺权限或不可达不显示零余额。可通过 systemd 的 HTTPS_PROXY 配置本方受信任的网络出口，保留 TLS 证书验证。
- 提交并推送 main 后运行 pnpm ship --nichika --dry-run 和 pnpm ship --nichika。只打包已提交的实现与人设，不上传其他工作区改动。每次变更对话服务或依赖的人设后单独运行，原有 pnpm ship 仍只发布主后端。部署会检查导入、Apache 配置和本地健康状态，激活失败则恢复前一软链接和代理配置。额度独立存放在 /var/lib/tonks-dialogue/usage.sqlite3，切版本不重置。用 systemctl is-active tonks-dialogue 和 curl --fail http://127.0.0.1:9017/health 排查。发布后还应检查公网匿名拒绝、管理员票据、WS 和服务商连通性。
