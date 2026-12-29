# 本地歌词校准任务

仅供站长手动启动。服务器保留原歌词和基础口型，本机暂时不运行不影响听歌。符合条件的单人歌曲上传或替换后，基础分析就绪即自动排队。旧录音显示「可申请」时才需要管理员点「申请校准」。不要把多人演出或有非零 offset 的歌词当单人录音校准。替换 MP3 如有变速、剪辑或前奏变化，请同时提供新版歌词。仅换音频时继承已批准的句级时间，清除旧音素轨。

## 英语双元音

精校保留模型给出的音素起止时间。导出口型时，EY、AY、OY 在尾段展唇，OW、AW 在尾段圆唇。尾段按音素时长的 30% 估算，最多 180 毫秒，短于 100 毫秒就只保留主元音。这个分界是动画估计值，调整它不会改变歌词、重音或换气时间。新任务会自动生成这些口型，已校准的录音需重新校准才有分段效果。

## 中文和日语

中文模型为整个韵母给出一个时段。导出时可用开头 25%（75–110 毫秒）做介音，用末尾 30%（100–180 毫秒）做收音。低于最短时长就省略对应步骤。以「算」为例，先圆唇，持续张口，最后稍稍收窄。单元音长音不循环重复这些变化。

日语由假名识别。双语歌词的第一行必须是原词。同一首歌中过半原词行含假名时，纯汉字行也按日语读。OpenJTalk 先把汉字和假名转成读音，日语歌唱模型以 10 毫秒为单位给出音素证据，再由共用的时间对齐算法估计边界。长音保留主元音，拗音和わ行按时长加入起始过渡。混合文字、没有读音或识别不可靠的句子回退到已有估算。自动识别用于单人校准，不需要指定 Whisper 的语言。

多人版需要在本地使用独立干声。工作区的 tonks-ai-cover 工具提供 `score.py refine 旧版.lrc 日花独立干声.wav 新版.lrc --phones 模型目录`。只更新日花的发音和重音，保留普通歌词、原有分词、所有声部的开合数据及其休止。未精校的多人版仍按原有分词播放。单人队列不会根据合唱混音猜测歌手。

## 粤语

普通话和粤语经常使用完全相同的汉字。粤语录音请在上传的 LRC 顶部单独写一行 `[language:yue]`。每首歌独立选择读音，队列里其他中文歌不受影响。标记随精校后的歌词保留，仅换音频时可以继承。若换成普通话翻唱，需提交去掉此标记的新歌词。未标记的历史录音可以用本地 `calibrate.py --cantonese --phones ...` 单独处理。SRT 的正文用于字幕，建议先转换为 LRC 再加标记。启动器的 `-Language` 控制可选的 Whisper 句级校时，不控制粤拼。

粤拼由 ToJyutping 提供。独立的粤语声母、韵母及韵尾决定形状，边界由现有中英声学模型的近似音和主唱能量估计，没有训练独立的粤语歌唱模型。连读、多音字和入声仍有误差，缺乏证据的行保留基础口型。运行环境只需在本地增加词典。

~~~powershell
& "$lab\audio-python.cmd" -m pip install --target "$lab\cache\lyric-yue" --only-binary=:all: --no-deps ToJyutping==3.3.0
~~~

旧文件名、人工标注或多歌手的普通歌词可以通过维护导入既有精校结果。管理员能查看、停用；停用后恢复原有的播放方式，受保护的歌曲不会进入单人队列。带独立分工的合唱仍由多声部工具维护。

## 无词演唱

演唱中没有歌词的转音和背景和声都可能出现在校准报告的 extra 列表里。默认保留休止。人工确认属于主唱后，在 sleepy_app/media/recording_cues.py 的 VOCALISES 中按完整音频 SHA-256 登记 [起始毫秒, 结束毫秒, 口型]，例如 round 表示圆唇。区间左闭右开，须完全位于两行校准歌词之间，避开换气。标注不写入普通歌词。日花会按每个标注区间显示音符气泡，区间之间收起，不受间奏冷却限制。

服务端在领取时下发标注，本机从未遮罩的主唱包络恢复相应帧，服务端提交时再核对音频和范围。旧客户端可以继续提交无标注的结果。更换音频后原标注自动失效。已启用的旧校准不会自动重跑，需在管理员界面停用旧校准并重试。

## Windows

在本仓库根目录用 PowerShell 运行。第一条只核对路径，第二条处理一首并在校验通过后直接启用。

~~~powershell
.\tools\lyric_studio\Start-LyricWorker.ps1 -Check
.\tools\lyric_studio\Start-LyricWorker.ps1
~~~

第二条只领取一首，默认使用正式站 API。请先确认目标服务已上线并支持校准接口。启动时在终端不回显地输入管理员密钥，直接按回车确认。命令、脚本和私有工作目录不记录密钥。不要将密钥写入配置、命令行或系统环境变量。未设置登录启动或计划任务。

- 默认直接启用通过校验的结果，提示行数仅供排查。未知发音或置信度不足的行沿用基础口型。仅在希望暂缓发布时显式加 `-ReviewAll`。输出 `idle` 表示没有待办。
- 有需要才使用 `-Poll 120 -IdleSeconds 180`。在 Windows 当前会话连续空闲 180 秒后才领单，单曲结束后再等 120 秒。空闲检测看键盘和鼠标输入，不能判断所有游戏或独占显卡的程序。工作目录中有名为 `PAUSE` 的文件时不再领取，已经开始的一首会做完。移走该文件即可恢复，退出用 Ctrl+C。每个工作目录只运行一个实例，请勿并行使用多个目录。
- 默认环境 `D:\myserver\music\private-audio\lab`，用 `-Lab` 更改。需要自己的可信音频环境、`audio-python.cmd` 和两阶段分离脚本及权重。脚本会传绝对路径。工作目录在实验室的 `jobs\lyrics-worker`，不可放入网站、仓库或同步目录。
- 已安装下述模型时，PowerShell 启动器默认分离主唱、估计句尾并逐句识别中英文及可选的日语发音。加 `-Basic` 跳过音素模型。确定待处理歌曲语言并已配置离线 Whisper 时可加 `-Language ja`、`en` 或 `zh`，混合语言队列不建议指定同一语言。M4A/AAC 需要可用的 FFmpeg，可传 `-FFmpeg` 指定可信可执行文件。其他格式使用 libsndfile。每首最多 30 分钟，下载上限 256 MiB，歌词 2 MiB。
- 如需连本机开发后端，显式加 `-Api http://127.0.0.1:9010`，仅限隔离测试数据与测试凭据。线上仅用可信 HTTPS 地址，不能接受重定向。除启动器外，也可直接运行 `python -B tools/lyric_studio/worker.py --help`。测试进程可用临时进程变量 `SLEEPY_ADMIN_SECRET`，不传给推理子进程。

## 云端试听、失败与维护

1. 启用后刷新网站，在曲库选择对应歌手版本试听。如需恢复原始歌词和口型，进入「歌词校准 → 撤回」。仅在手动模式或旧版队列返回待启用时，保持私有目录位置不变，打开输出的 `studio/index.html`，按 [校准台说明](README.md) 复核主唱、间奏和句尾。用旁边的 `source.json` 的 `filename`、`submittedVersion` 与管理页核对。批准仅会使用服务端已提交的候选。网页里的手调和导出只保存在本地，不会随批准上传。对不上版本、发现错误或需要改动，就不要批准。
2. 上传校准后的 LRC、每秒 24 个字节的开合数据，以及可选的唇形、重音和换气时间。不上传分轨、成品音频、模型或试听台。自动生效与失败任务的本地临时文件自动清理。待复听的目录保留音频和分析，完成后可手动移除对应目录。断网未收到提交回执时先查管理页，不能凭本地文件判断已提交。
3. 下载阶段逐份检查 SHA-256，回写还要求有效的版本和租约。收不到提交回执不会重复提交。分离失败、过期、录音变化时原始内容仍然可用。查看管理页决定是否重试，中途断电时等待一小时租约过期。保留此前的人工校准流程。
4. 在本仓库根目录用音频环境运行 `python -B -m unittest discover -s tools/lyric_studio`，使用合成 WAV、临时队列和回环 HTTP，测试时无需真实管理员凭据、显卡或模型。

## 逐字与逐音素

先更新后端、再启用新版 worker。旧后端仍可能暂存带提示的结果。服务端不负责推理，启动器不安装自启动，也不会自动下载模型。有任务才使用本机算力。常用命令如下。

~~~powershell
.\tools\lyric_studio\Start-LyricWorker.ps1 -Check
.\tools\lyric_studio\Start-LyricWorker.ps1 -Poll 120 -IdleSeconds 180
~~~

- 只想在本机处理一首歌且完全不连队列，可按照 README.md 使用 `calibrate.py`，额外传 `--phones "$lab\eclipse\models\lyric-phones"`。不要把未批准的结果放在 public 或 Git 仓库中。
- 逐句取第一行原文。普通话用拼音声韵母，英语用 CMUdict 发音。用 Charsiu 10 ms 音素概率做单调对齐，结合周期性和响度处理长音。普通话相邻无休止两句会尝试联合对齐，单侧偏移不超过 750 ms，两句证据均不减少才可移动，并记录提示。
- 演唱重音是相对响度、音高和时间的估算，强化元音起声至多 340 ms。换气候选只从发音间隙的低能量非周期噪音估算。合唱、明显方言、多音字、含数字及中英混写的句子需要特别注意。不确定时保留基础唇形。精校台可点击单字复听，标金色的词是重音候选。手调句界不会移动原音素，修改后需重新运行精校。
- 服务端把经过校验的演唱轨和对应歌词、开合数据放在同一版本。只有携带当前版本号和 `performance=1` 的歌词请求才返回 `[tonks-voice-v1:…]`。rows 依次为零基句序号、唇形区间和起声重音区间，breaths 为全曲换气区间。所有时间为左闭右开的整数毫秒。停用、替换或版本不匹配时旧轨不复用。

### 环境复建

本机已安装。使用可信的音频实验室和 Python 3.12 环境。Windows 上已验证 ONNX Runtime 1.19.2。仅本机工具依赖这些包。

~~~powershell
& "$lab\audio-python.cmd" -m pip install --target "$lab\cache\lyric-phones" --no-deps --only-binary=:all: cmudict==1.1.3 pypinyin==0.55.0 flatbuffers==25.2.10
& "$lab\audio-python.cmd" -m pip install --target "$lab\cache\lyric-ort" --no-deps --only-binary=:all: onnxruntime==1.19.2
~~~

把下列资源放在 `$lab\eclipse\models\lyric-phones`，保留各来源的许可和署名。下载后用 Get-FileHash 校验 SHA-256。

| 文件 | 固定版本 | SHA-256 |
|---|---|---|
| en.onnx | [Charsiu EN](https://huggingface.co/mnaoizyyy/charsiu-js-models/resolve/d22b7e9b99d5fb2bed3e10fa8014917c2a4403dd/en_w2v2_fc_10ms/model_quantized.onnx) | 53F5B163EA1F9F995ECF38BFC91994411505D8A970B912CF6B5544C8F28E916D |
| zh.onnx | [Charsiu ZH](https://huggingface.co/mnaoizyyy/charsiu-js-models/resolve/d22b7e9b99d5fb2bed3e10fa8014917c2a4403dd/zh_w2v2_tiny_fc_10ms/model_quantized.onnx) | 9576125F4D11AF4239185502B695ED09629B7825B0115DFE1F2DCF222194C35D |
| en.json | [CMU 词表](https://huggingface.co/charsiu/tokenizer_en_cmu/resolve/10507401aedf5e0aba164128535b49225ff95260/vocab.json) | 781514E251E9615EA4A05BBF3760FFCF8EC2EBE67355F411177EA64B0602D897 |
| zh.json | [拼音词表](https://huggingface.co/charsiu/tokenizer_zh_pinyin/resolve/a370e90191d18be4035783a7b98c509666e5c058/vocab.json) | 2FA12E80D41D9F167991CE85B86505542EE4367BA2EDF5F0528E7D2F73DF25E2 |

## 可选日语模型

在上述音频环境中使用下列固定版本。语言模型只在本机读取，网站访客无需下载。未安装 ja.npz 时仍可精校中英文。若已放入 ja.npz，请装齐对应依赖并执行启动器的 -Check。

~~~powershell
$ja = Join-Path $lab 'cache\lyric-ja'
& "$lab\audio-python.cmd" -m pip install --target $ja --only-binary=:all: --no-deps pyopenjtalk-plus==0.4.1.post11 SudachiPy==0.7.0
& "$lab\audio-python.cmd" -m pip install --target "$ja\aligner" --only-binary=:all: --no-deps hinase-toki==14.2.2
~~~

使用 [pyopenjtalk-plus](https://pypi.org/project/pyopenjtalk-plus/0.4.1.post11/) 自带的读音词典，关闭 Sudachi 二次校正和可选预测。现有音频环境已包含 NumPy、SciPy、pydantic 2 和 typing-extensions。推理使用 [hinase-toki 14.2.2](https://pypi.org/project/hinase-toki/14.2.2/) 的歌唱对齐模块，其他版本可能没有这个接口。

下载 [HinaseToki/toki-aligner 的 aligner.npz](https://huggingface.co/HinaseToki/toki-aligner/resolve/b3e45ad19c30bd02c5267635d7609d811f53fc0b/aligner.npz)，保存为 `$lab\eclipse\models\lyric-phones\ja.npz`。SHA-256 为 4dadfbbc3ed099dc07b9117521480d861a32b1f14d5e4e69cc1aedad1d48c54f。[模型说明及署名](https://huggingface.co/HinaseToki/toki-aligner) 标注 CC BY-NC-SA 4.0，训练集为 GTSinger 日语歌唱数据。本地验证仅使用原始权重，不把模型打包到前端或后端。
