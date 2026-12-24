# G3 · 短录音转写实验

**独立处理器，不是已有实例上的服务。** `demo.speech.main` 0.1.0 使用 `demo.speech` 和 `ear.speech_input` 1.0。校验、解码、识别分别登记，按账号默认关闭。转写从本次获准的原始数据重新解码，不复用其他处理器的授权、不读取可编辑的分段记录、没有声纹比对或环境音识别。Core 0.4.0 沿用 `dev0-1` 和存储 v4。

## 本地回归

环境、宿主与受限解码器见 [G2](../segments.md)。用非 root 账号在 Ear Server 根目录执行；测试不接受真实录音、现有账号、数据库地址或模型入口。

```sh
uv sync --locked
uv run --locked python integration.py
uv run --locked python speech_integration.py --tenon /absolute/path/to/tenon --decoder-bin /absolute/path/to/decoder/bin
```

[联调驱动](../../speech_integration.py)使用真实 Tenon、临时 PostgreSQL、受限 FFmpeg、合成 WAV 和标记为 `synthetic-protocol-only` 的独立子进程。检查 G2 授权不能启用 G3、无补扫、两窗一批、跨账号隔离、第二窗失败无部分记录、主动重试和同请求重放、用户修订和过期修订、全零 PCM、过长输入、撤权回收及重启回读。另见[协议断言](../../test_speech.py)。替身不说明推理质量，不能拿测试包上线。

## 数据与时间

1. [Core](../../processing_stream.py) 复用 G1 的持久任务、一次性窗口和有界续租。只处理 `type=audio`、`format=null`、`audio/wav` 或 `audio/mp4`，要求有有效结束时间。完整输入最多 128 MiB 且不超过实例限额；首版只支持归一化 1–60 秒，超过就拒绝整个任务，绝不截取前缀。G2 可处理更长录音并不意味着 G3 也能处理。
2. [转写模块](../../tenon_speech.py) 复用 [G2 解码流程](../../tenon_segments.py)，核对实际字节数和摘要，解码完整成功后单独取得 `recognize` 准入。每窗按顺序申请 `window`，最多两窗、每窗 30 秒，临时保留的 PCM 合计最多 1,920,000 字节。`voiced` 在内部只表示 PCM **不是全零**，不是语音活动检测。全零窗跳过模型；非全零窗必须有非空完整结果，返回空或 partial 时整批失败。模型可能漏词、漏句或误判边界，协议完整不保证内容正确。
3. [识别对端](../../speech_peer.py) 由管理员提供可信的独立可执行入口。每次尝试只启动一个进程，两窗可共享当次加载；结束时必须退出，不跨账号常驻。启动和每窗各限 60 秒，正常退出 8 秒。模型阶段的停滞上限 75 秒，只有获准开始识别和有限个有序窗口才算新进展，心跳和检查不延长进展时限。执行中仍复核许可与租约，失效时终止本地子进程；已获准交付的字节不能撤回。
4. [记录契约](../../speech_contract.py) 按原件 16 kHz 帧坐标换算开始和结束 UTC 时间。`data.window` 从零开始，`first_frame` 含、`after_frame` 不含，`speaker` 只在同一批次的**同一窗口内**有意义；不同窗口的 `S01` 不能用来认定同一个人。允许真实重叠发言，拒绝逆序、重复边界及同说话人重复条目。`model` 是模型实施标记，不是生产者模块版本。转写为 `type=speech`、`format=demo.speech.v1`、`evidence=inferred`，用户修改后按现行协议标为 `user_stated`。
5. 最多 100 条、候选 JSON 合计 256 KiB，每条正文最多 16,384 字符且不超过 64 KiB。Core 重建时间和来源、检查模型和窗口覆盖，全部通过后用一个事务提交。缺窗、部分回复、超限、对端异常退出都不能发布前面已成功的片段。不自动补扫、不自动重放、不静默切换模型。

## 单次识别子进程契约

仅受信任的本地标准流适配。启动仅传可执行路径，工作目录为 Tenon 实例私有运行目录，清空环境、关闭额外 FD、丢弃诊断输出。入口必须运行单进程或以 `exec` 替换自身，不得遗留子进程、访问网络、持久化 PCM 或自选原件。工具摘要在装配、启动和调用前核对。部署者负责模型、传递依赖、身份、算力、文件和网络隔离；这不是恶意代码沙箱。不能把拥有凭据的脚本当作普通处理器分发。

- 先输出一行 UTF-8 JSON，含 `ready=true` 和已登记的 `model`。每次请求是一行 `index`、`frames` 的 JSON，紧随恰好 `2 × frames` 字节单声道有符号小端 PCM16，采样率 16 kHz。`index` 是实际发给识别进程的请求序号，跳过全零窗不占号。没有用户名、文件名、绝对时间、数据库凭据或用户令牌。
- 每次回复一行 JSON，`index` 必须对应，`status=complete` 且 `segments` 为非空数组。每项严格含 `first_frame`、`after_frame`（相对此窗）、`speaker` 和 `text`。可有模型计时等顶层诊断，不进入记录。单行上限 256 KiB。客户端关闭输入后不得有额外输出且须正常退出。
- [MOSS 入口参考](moss_worker.py) 在**独立、已核对来源的受限环境**里复用了 [昇腾引擎](https://github.com/Echo-As-Record/Echo-As-Record/blob/26563fb584af16a3d98e507a71804cced6a80e8c/modules/preprocessing/recording/runtime/ascend_engine.py#L219-L257) 和 [MOSS 生成与解析](https://github.com/Echo-As-Record/Echo-As-Record/blob/26563fb584af16a3d98e507a71804cced6a80e8c/modules/preprocessing/recording/runtime/recognize.py#L350-L395)，不调用会同时准备声纹模型的旧组合入口。它不是可直接在普通开发机运行的通用命令。需要匹配版本的 `ascend` 限权启动器、`platform_support`（旧版 `ascend_worker` 的包选择函数）、固定快照与匹配的宿主环境；不得替换线上脚本。未随仓库交付模型、受限启动器或硬件权限。

## 开发装配边界

只有单独批准并已核对可信本地识别入口时才可在独立实例使用。`tenon_packages.py` 的 `--speech BIN PEER` 参数分别为受限解码器绝对目录和管理员审核的单次识别入口绝对路径。`app_deploy.py register-speech` 要求同一私有成品、显式配置及 `--approve`。Core 提供 `ear.speech_input` 并消费 `demo.speech`，模块反向声明，四项 Tenon 许可须分别核对。新模型、换装和权限变化均需人工确认。安装、登记、用户开关并非一个全局事务。远程推理、长期队列、收费、跨用户池、自动失败重放及个人材料授权不在本次范围。
