# 音乐口型轨道

服务器在音乐上传后离线分析音频。主页按播放器的时间读取对应帧，快进和切歌都不需要重新分析。歌词、封面和曲库排序独立，所有已登记的歌曲都生成轨道，包括无歌词的歌曲。

无歌词的曲目按主页上传界面的纯音乐约定播放，U 酱只随音乐摆动。补上歌词后即可用已有轨道。录音中央的乐器可能被误判为人声，轨道只估计张嘴幅度，不能区分音素。

Linux 下分析子进程设置 `MALLOC_ARENA_MAX=1`，避免 FFmpeg 创建线程时分配过多虚拟地址空间。该设置不改变 HTTP 服务进程的分配器，也不提高 256 MiB 限制。出现 `empty audio` 时应检查格式和解码器资源，修复后运行下方增量命令即可重试。

## 歌词与主唱休止

管理员上传时可以在原 lyrics 字段选择单份 LRC 或 SRT。单文件上限 2 MiB，接受 UTF-8 或带 BOM 的 UTF-16。先校验时间与歌词，再写入音乐目录。无字幕仍按纯音乐处理。无法解析、只有署名或不含计时歌词时返回 invalid lyrics，不登记歌曲。

- 新上传的字幕在服务端过滤明确带冒号的词曲、制作和 by 等署名。保留普通歌词、合唱分谱及歌手标签。同一时间的双语 SRT 合并，重叠处以后一句为准。转换后仍读原来的 /music/lyrics/<filename>，首行 [tonks-srt:1] 表示精确时间。相邻句共用边界，遇到休止及最后一句的结束点就写一个只有时间戳的空行。
- 普通 LRC 也能用空时间戳明确收口。没有结束信息时仍保留 7 秒兜底。至少 8 个不同起点、整份 SRT 每句结束都等于下一句开始时，可能是自动填满间奏的导出文件。其中超过 12 秒的行暂按 7 秒处理。真长音需要确认字幕含真实休止。导出前请保留原文件，转换只存标准化后的歌词。
- 嘴型轨只管张嘴幅度。超过主唱结束时刻后，网页停止读这段混音强度，即便和声仍响也会闭口。仅改歌词无需重新跑 24 Hz 音频分析。合唱文件保留各声部自己的时间和口型轨道。
- 对能取得主唱干声的老录音，sleepy_app/media/recording_cues.py 按文件名、音轨版本和原 LRC 的 SHA-256 三重匹配，返回带休止的歌词。文件变更后自动回退，原始数据保持不变。若要更新，先在本地核对分轨，重新测量停顿并更新匹配条件和毫秒表。无词转音由前端 singingCues.ts 的相邻歌词锚点约束，换版本需重新核对。
- 本次 Talking to the Moon 使用已对齐的线上时间轴。另一份同名 SRT 相差数秒且偏移不恒定。不可仅凭歌名套用时间。Eclipse 使用与原曲同步的录音，Morning Dew 首句有两个起点，未用离线字幕替换。

## 播放前的时长

`/music/list` 在读取轨道版本时同时读取 `length(frames)`。按 FPS 折算出每个版本的 `durationSeconds`，单位为秒，不额外解码、不读取整个轨道。末帧可能存在不足一帧的补齐，客户端在元数据加载后以浏览器实际时长为准。尚未分析、缓存失效、超出时长上限或处理失败均返回 `null`。列表应能继续播放这些歌曲。

## 安装与发布

使用与 `server.py` 相同的 Python 虚拟环境。下列命令从项目根目录执行，生产使用 Python 3.12。

```sh
venv/bin/python -m pip install --only-binary=:all: -r requirements-lipsync.txt
venv/bin/python -m pip check
venv/bin/python -c 'import imageio_ffmpeg, numpy; print(imageio_ffmpeg.get_ffmpeg_version(), numpy.__version__)'
```

独立的 `requirements-lipsync.txt` 与 Python 源码一起打包、校验并发布，原有 `requirements.txt` 保持独立。部署流程不自动安装软件。首次启用或升级时，先将仓库中的新清单复制到服务器的临时路径，将上面 `-r` 后的参数改成该临时路径再安装。避免在正式目录提前写入新文件或覆盖受管清单，以免触发发布漂移保护。云端预演和发布都会核对两个依赖的版本，并用临时 WAV 检查离线分析器的实际输出。后续上传无需手工生成。

`imageio-ffmpeg` 的发行包内含解码程序。服务器无需另外配置系统 FFmpeg。若运行环境显式设置了 `IMAGEIO_FFMPEG_EXE`，应确认其指向可信且支持所需格式的程序。开发机回归测试使用独立临时目录，不读取正式曲库。

```sh
venv/bin/python -m unittest discover -s tests -p test_music_lipsync.py -v
venv/bin/python scripts/preflight.py --require-lipsync
```

## 回填与诊断

运行 `python server.py` 后，后台线程会在启动时扫描曲库，上传和删除完成后立即唤醒，空闲时每 60 秒复查。使用其他 WSGI 入口时，须在启动钩子中调用一次 `app.extensions["sleepy_runtime"].media_service.lipsync.start()`，或定时执行增量命令。

```sh
# 仅读取就绪数量
venv/bin/python -m sleepy_app.media.lipsync --status
# 补齐缺失或已变更的曲目，立即重试失败项
venv/bin/python -m sleepy_app.media.lipsync
# 所有歌曲重新分析
venv/bin/python -m sleepy_app.media.lipsync --force
```

参数默认遵循和服务器一致的 `.env`、`SLEEPY_DATA_DIR`、`SLEEPY_MUSIC_DIR`、`SLEEPY_DATA_FILE`，也可显式传入 `--music-dir` 和 `--data-file`。输出 `Ready: 已完成数/登记数`，退出码 0 代表全部就绪。运行失败时检查日志、文件是否为本地普通文件、格式、时长、解码程序和目录写权限。

- `data.json` 中的 `music_files` 是持久任务清单。中断重启后会补齐所有未完成项。支持 MP3、WAV、OGG、FLAC、M4A、AAC，以及已登记且内容符合这些格式的无扩展名文件。只复制文件而未登记到曲库不会触发任务。
- 分析缓存位于 `<音乐目录>/.lipsync/tracks.sqlite3`，仅保存每首歌的轨道、版本、源文件标识和重试状态。SQLite 写事务使服务和手动命令串行生成，读者可继续读取已发布数据。失败会保留同版本可用的旧轨道，自动重试间隔从 1 分钟逐次翻倍，最多 1 小时。单首失败不阻止其他歌曲。缓存损坏时可先停止对应进程并备份移开缓存目录，重启后重建。
- 正常上传会为音频分配唯一文件名。若在磁盘上替换同名文件，建议同一文件系统内原子替换。每次读取会核对文件大小、修改时间、状态变化时间、inode 和算法版本。后台发现变化后自动重做。特殊文件系统若完整保留了这些属性，请执行 `--force`。仅更换歌词、封面或排序无需重算。修改算法时同步更新 `ALGORITHM`。
- 删除后立即停止对外提供该歌曲的轨道。扫描任务会清理未登记的缓存记录。部署回退不影响原音频、歌词和曲库清单。

## 接口与边界

`GET /music/list` 中每项附带 `hasLipSync` 与 `lipSyncVersion`。新上传响应初始返回 `false` 与 `null`。就绪后，使用 `GET /music/lipsync/<filename>?v=<lipSyncVersion>`，将文件名按单个路径段进行 URL 编码。成功返回 `application/octet-stream`，每秒 24 字节，无头部，按时间排列，每字节 0–255 表示闭嘴到张嘴的相对强度。单曲 4 分钟约 5760 字节。版本匹配可长期缓存并使用 ETag。省略 `v` 时直读最新版且不缓存。未就绪、版本不一致及已删除均返回 404 与 `no-store`。公共读取不会提交生成任务。

分析在子进程中分 12 秒小块解码。每次只处理一首歌，最多 30 分钟，墙钟超时 120 秒。Linux 下使用较低调度优先级，分析器和解码器各有 256 MiB 虚拟地址空间上限及 CPU 时间上限。无需加载模型、保留整首 PCM 或上传音频给外部服务。

轨道估计的是混音中声道居中、频谱随时间变化的中频能量。侧声道、持续伴奏和部分低频噪声会被抑制。中央独奏乐器可能被误识别，人声偏离中央或持续长音可能偏弱。轨道不能标明音素，也不能独立判断一首歌是否为纯音乐。前端应结合歌词时间、歌曲属性和播放状态决定是否启用，静音、暂停及轨道缺失时保留安全的默认表情。
