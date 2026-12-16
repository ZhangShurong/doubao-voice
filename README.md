# doubao-voice

Linux 上的「豆包输入法」式语音输入：**按住右 Win 说话，松手文字落到光标处**。

不需要切换输入法——囧月拼音、Rime、英文键盘照常工作；不碰剪贴板、不模拟按键、不需要 root。

```
按住右 Win ──► 麦克风 ──► 豆包流式 ASR ──► fcitx5 提交到焦点窗口
                    └──► 屏幕底部悬浮指示器（电平 / 状态）
```

## 特性

- **按住说话**：`PreInputMethod` 阶段旁听按键，只在按住时接管，不干扰正在用的输入法
- **光标处实时上屏**：用 client preedit，边说边出字；松手后预编辑先留着，最终文本回来再一次性提交
- **长句累积**：豆包返回的 `text` 是滑动窗口，这里按 `utterances[].start_time` 自行累积，长句不会被截断
- **底部指示器**：几乎贴底的细长胶囊，圆头细波形，无数字计时，鼠标可穿透；跟随鼠标所在显示器，按物理 DPI 自动缩放
- **麦克风预热**：蓝牙耳机麦启动时先显示「准备中」转圈，收到真实音频才进入听写；不写死等待时长，松手可随时取消
- **边说边出字**：流式中间结果直接作为预编辑画在光标处，松手后先保留，等最终结果再提交
- **规则清洗**：删句首语气词、合并重复词，零延迟，不改变原意
- **流式润色**：松手后预编辑先显示原文，LLM 结果逐段回填预编辑（已润色前缀 + 未替换原文后缀，不缩字），结束后一次性提交；短句/已够干净的句子直接跳过（失败就用原文）
- **配置化**：资源 ID、标点、ITN、最长时长、麦克风源、触发键、LLM

## 依赖

- Fedora / KDE Plasma（Wayland）
- `fcitx5` 正在运行
- `python3`、`python3-websockets`（`pip install --user websockets`）
- `pipewire`（`pw-record`）、`ffmpeg`
- 编译插件：`cmake`、`gcc-c++`，以及 fcitx5 头文件
  （没有 `fcitx5-devel` 时安装脚本会自动 `dnf download` 解包，不需要 sudo）

## 安装

```bash
cd ~/Projects/doubao-voice
./install.sh
```

装完之后需要让 fcitx5 重新加载插件二进制：**KDE Wayland 下请注销重登**。
不要直接执行 `fcitx5-remote -e; setsid fcitx5 -d`：这会绕过 KDE 的
`fcitx5-wayland-launcher`，丢掉 KWin 的原生 Wayland 输入法连接，
Rime 等输入法会加载但无法接收按键，只能再注销重登恢复。
指示器由 `doubao-indicator.service` 管理，安装脚本会直接启动它；
同一条会话只跑一份（`indicator.py` 里有 flock 兜底）。

API Key 放在 `~/.doubao.env`：

```
api_key=xxxx
```

## 个性化准确率

`~/.config/doubao-voice/` 下有两个可选文件，改完立即对下一次听写生效，不用重启：

```ini
# ~/.config/doubao-voice/words.txt   一行一个热词/专有名词
流式润色
OKR
Q4
Rime
```

```ini
# ~/.config/doubao-voice/corrections.txt   一行一条 错词=正词
刘诗润色=流式润色
```

- `words.txt` 会作为豆包 ASR 的 `request.corpus.context.hotwords` 热词直传，
  同时注入 LLM 润色 prompt；双向流式热词上下文约 100 tokens，服务端从前往后截断，
  所以重要的词放前面
- `corrections.txt` 在 ASR 规则清洗后、LLM 润色后各做一次确定性替换，也会注入 prompt
- 最近 4 条最终文本只保存在 daemon 内存里，作为 ASR 的 dialog_ctx 上下文和润色上下文；
  daemon 重启后清空，不落盘
- 插件会旁听 fcitx5 里手动输入法（如 Rime）的最近 12 条提交词/短语（跳过密码/敏感输入框，
  也会跳过语音输入自己的提交），作为下一次听写的 ASR 热词补充和 LLM 上下文；
  只保存在 fcitx5 插件内存里，注销/重启 fcitx5 后清空
- 润色上下文会按当前识别文本做相关性筛选，避免词表/历史越积越多拖慢首 token 或带偏输出
- 润色结果额外校验英文词、型号、多位数字不被改写/丢失，且和原文相似度不能过低，否则回退规则清洗结果
- ASR 默认使用 `bigmodel_async` 端点并按固定 100ms 音频帧发送；日志会记录润色首 token 和总耗时

## 使用

1. 光标点进任意输入框
2. 按住右 Win，说话
3. 松开，整段文字上屏

## 配置

`~/.config/doubao-voice/config.ini`：

```ini
[asr]
resource_id = volc.seedasr.sauc.duration
enable_punc = true
enable_itn = true
max_seconds = 120
end_window_size = 700   ; 停顿超过这个毫秒数才断句，调大可以少插句号

[audio]
source =                ; 留空跟随系统默认输入设备

[llm]
enabled = true
model = doubao-seed-2-1-lite-260915
```

改完 `systemctl --user restart doubao-voice`，不用动插件。

触发键写在 `~/.config/doubao-voice/key`，可选值：
`Super_R`（默认）、`Super_L`、`Control_R`、`Control_L`、`Alt_R`、`Menu`、`F9`、`F8`。
生效需要在 KDE Wayland 下注销重登（不要裸重启 fcitx5，见上文）。

## 润色

两层，规则在前、模型在后：

1. **规则清洗**（默认开启，零延迟）：删句首「嗯/呃/那个/就是说」、合并重复词、去中英夹缝空格
2. **润色**（默认开启，lite 模型约 1 秒）：边说边出字，松手后预编辑先留着显示原文；润色时流式把增量结果回填到预编辑，最后**一次性提交**最终文本——预编辑标了 DontCommit，客户端点击/失焦时不会把它当正文提交。已经够干净（没有语气词、也不长）的句子直接跳过，不白等这一秒

```ini
[llm]
enabled = true
base_url = https://ark.cn-beijing.volces.com/api/v3
model = doubao-seed-2-1-lite-260915
api_key_env = ARK_API_KEY
timeout = 3
min_chars = 8
```

key 放在环境变量里（默认 `ARK_API_KEY`），任何 OpenAI 兼容接口都能接。

## 指标与日志

每次听写结束会追加一行结构化指标到本地文件（默认 `0600` 权限，不记录正文）：

```
~/.local/state/doubao-voice/metrics.jsonl
```

记录内容包括：音频就绪耗时、ASR 首包/中间结果间隔、松手到 ASR 完成、
松手到最终提交、润色首 token/总耗时、润色状态与守卫拒绝原因、
热词/语气上下文数量、错误信息（截断）。

查看汇总：

```bash
python3 scripts/metrics.py --limit 100
```

实时看日志：

```bash
journalctl --user -u doubao-voice -f
```

环境变量：

- `VOX_METRICS=0`：关闭本地指标写入
- `VOX_METRICS_FILE=/path/metrics.jsonl`：覆盖指标文件路径

几个安全阀：

- 输出长度必须在原文 0.45~1.15 倍之间，否则丢弃，用原文
- 超时（默认 5s）直接放弃，不上屏错误内容
- 短句（默认 <12 字且规则无改动）跳过润色，直接上屏
- 调用 seed 系列模型时自动关掉思考链（`thinking: disabled`），否则会先吐几百字推理
- 插件不持有裸 `InputContext` 指针，用 `TrackableObjectReference` 防止窗口销毁后野指针

## 目录结构

```
daemon/voxd.py        守护进程：收音 + ASR + Unix socket 广播
daemon/volc_asr.py    豆包流式 ASR 协议实现（二进制帧 + gzip）
daemon/indicator.py   悬浮指示器（GTK3 + XWayland 绝对定位）
daemon/refine.py      规则清洗 + OpenAI 兼容的润色调用
addon/                fcitx5 插件（C++）
install.sh            安装到 ~/.local
uninstall.sh          卸载
```

## 几个关键设计

**为什么是 fcitx5 插件，而不是独立程序。**
Wayland 下没有通用的「向焦点窗口输入文字」接口：没有 `zwp_virtual_keyboard`（KWin 不实现），
XTEST 只对 XWayland 里的 X11 窗口有效，模拟按键要 root 或 `input` 组。
fcitx5 插件可以拿到 `InputContext` 并直接 `commitString()`，是唯一干净的路子。

**为什么不注册成输入法。**
注册成输入法就得切过去，用户的中文输入会中断。这里用 `EventWatcherPhase::PreInputMethod`
旁听按键，只在按住触发键时插手。

**为什么指示器走 XWayland。**
Wayland 客户端不能自己决定窗口位置；走 XWayland 才能 `move()` 到底部居中。
需要 `GDK_BACKEND=x11`。

**为什么 socket 必须非阻塞。**
插件在 fcitx5 的事件循环里跑，`read()` 一旦阻塞，整个输入法就卡死。

## 排障

```bash
systemctl --user status doubao-voice      # 守护进程
journalctl --user -u doubao-voice -f      # 识别过程
tail -f /run/user/$(id -u)/doubao-voice.log.keys   # 插件按键/会话日志
```

- 出现「听写中」但没字：先看守护进程日志有没有 `音频就绪`、`中间结果`；如果一直停在准备中，检查耳机麦是否静音/被别的应用占用
- 按了没反应：确认启动器快捷键没有占用 `Meta`（系统设置 → 快捷键 → 激活应用程序启动器）
- 指示器不显示：确认 `GDK_BACKEND=x11` 且 XWayland 在跑

## 已知限制

- 只在 Fedora 45 / KDE Plasma 6 Wayland 上验证过
- 依赖 KDE 的 `Meta` 键未被全局快捷键占用（默认的「激活应用程序启动器」会抢）
- 指示器按「鼠标所在显示器」判断位置，而不是光标所在窗口；鼠标在另一块屏上时会跑偏
- 终端（Yakuake、Konsole）对预编辑的支持较弱，通常只能看到最终提交的文字
- 蓝牙耳机麦从 A2DP 切到 HFP 通常有 1 秒左右的预热，这段静音是正常的；指示器会先转圈，收到真实音频再开始听写
- 识别依赖网络与豆包 API 额度

## Roadmap

- [ ] 口语转书面（LLM 润色）
- [ ] 热词 / 替换词
- [ ] 多显示器与 HiDPI 适配
- [ ] 无网时的本地 whisper 兜底
