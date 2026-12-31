# 小爱同学 AIVS · Magpie 插件

在 Magpie 中注册「小爱同学 AIVS」供应商（`aivs-xiaoai`），把小米小爱账号的文本对话、语音识别与语音合成转换成 OpenAI、Anthropic、Google Gemini 兼容接口和 Magpie 工具，供 Agent、DSH Go 与朗读类客户端调用。

## 组成

| 路径 | 说明 |
| --- | --- |
| `index.mjs` | Magpie 插件入口与供应商/工具定义 |
| `login_server.mjs` | 服务器浏览器登录页（扫码、密码、验证码、二次验证）与仅本机可访问的 `/api/chat` |
| `bridge.py` | Node → Python 桥接：强制 200 字预算并输出 MP3 |
| `qr_session.py`、`qr_login.mjs`、`login_worker.py` | 扫码会话、登录页 worker 与状态文件处理 |
| `vendor/aivs_sdk/` | 随插件分发的 AIVS SDK 与运行库 |
| `tests/` | Node 与 Python 离线测试 |

## 安装与部署

本机 Magpie：

```powershell
magpie plugin add .\aivs-magpie
magpie plugin list
```

Docker 部署：插件需要 Python 3.11+ 与 `requests`，内置 `vendor/aivs_sdk`，无需另装 SDK。把整个 `aivs-magpie` 目录放入 Magpie 的 `local-plugins` 目录（宿主机目录与卷目录 `/var/lib/docker/volumes/magpie_magpie-config/_data/magpie/local-plugins/` 保持一致），修正属主后重启容器。修改源码后执行 `magpie plugin off/on` 或重启容器。

服务器插件选项示例（写入完整 JSON，避免覆盖其他选项）：

```json
{
  "pythonPath": "/config/magpie/aivs-runtime/venv/bin/python",
  "dataDir": "/config/magpie/aivs-xiaoai/data",
  "loginPagePort": 3488,
  "loginPageUrl": "https://magpie.example.com/aivs-login"
}
```

```bash
docker exec magpie magpie plugin options aivs-magpie '<完整 JSON>'
docker restart magpie
```

### 浏览器登录页

扫码与密码登录由独立后台进程提供（默认 `3488`），与 Magpie 插件宿主分离；插件重载或 CLI 调用不会中断登录页。Docker Compose 映射 `127.0.0.1:3488:3488`，Nginx 将 `/aivs-login/` 反代到该端口：

```nginx
location = /aivs-login { return 301 /aivs-login/; }
location ^~ /aivs-login/ {
    proxy_pass http://127.0.0.1:3488/;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    client_max_body_size 64k;
}
```

`loginPageUrl` 与 `loginPagePort` 必须同时配置；除 `localhost` 测试外必须为 HTTPS。插件启动时检查 `http://127.0.0.1:<loginPagePort>/api/health`，未运行则自动拉起，旧版本则优雅重启。登录页服务另提供仅限本机回环的 `POST /api/chat`（`{text, model?, voice?}`，`text` ≤ 200 字符）供客户端取回文本与 MP3 原声。

## 配置项

`pythonPath` 未指定时依次探测 `LX04_MAGPIE_PYTHON`、PATH 中的 `python` / `python3` / `py -3`、常见安装目录和本机运行时；服务器建议显式指定。

| 选项 | 说明 |
| --- | --- |
| `loginPagePort` / `loginPageUrl` | 登录页监听端口（1–65535）与公网地址，必须成对配置 |
| `pythonPath` | Python 可执行文件路径 |
| `sdkPath` | 可选，覆盖内置 SDK 目录（目录下需包含 `aivs_sdk/`）；缺省使用 `vendor/` |
| `dataDir` | 传给 SDK 的 `LX04_AIVS_DATA`；服务器应指向持久化目录 |
| `modelId` / `modelIds` / `extraModels` | 默认型号（缺省 `LX04`）、暴露的型号数组、自定义追加型号；仅 LX04 已实际验证 |
| `voice` / `volume` | 默认音色 `AiNiRobot`（蜜糖）、`XiaoMi`（茉莉）、`XiaoMi_M88`（青葱）、`XiaoMi_xinran`（泡芙）；音量 1–100 |
| `asrLang` / `asrVad` / `asrPartialResult` | 语音识别语言（默认 `zh-CN`）、端点检测、中间结果，后两项默认 `false` |
| `ttsLang` / `ttsCodec` / `ttsAudioType` | 语音合成语言（默认 `zh-CN`）、编码（默认 `MP3`，可选 `OPUS` / `PCM`）、返回类型（默认 `STREAM`） |
| `localeLang` / `localeLocation` / `localeRegion` | 区域参数，默认 `zh-CN` / `CN` / `MAINLAND` |
| `timeoutMs` | 调用时限上限：文本/语音 55 秒，种子导入与密码登录 45 秒，其余 25 秒 |

## 登录方式

```bash
magpie plugin login aivs-xiaoai 1   # 小米账号扫码登录（浏览器登录页）
magpie plugin login aivs-xiaoai 2   # 小米账号密码登录（含图形验证码、短信/邮箱二次验证）
magpie plugin login aivs-xiaoai 3   # 复用服务器已有授权
magpie plugin login aivs-xiaoai 4   # 导入小爱登录种子 JSON / 文件路径
```

登录成功后写入 Magpie OAuth 状态；凭证到期前 24 小时自动续期。`magpie plugin logout aivs-xiaoai` 只移除 Magpie 登录标记；清除服务器共享凭证、种子与会话请调用工具 `aivs-magpie_logout confirm=true`。

## 协议端点

以下以网关 `https://magpie.example.com` 为例；实际使用时替换为自己的网关地址，网关密钥由 Magpie 校验，插件不读取或记录下游密钥。

| 协议 | 端点 | 说明 |
| --- | --- | --- |
| OpenAI Chat Completions | `POST /v1/chat/completions` | `chat.completion`；SSE 流式，`stream_options.include_usage=true` 时在 `[DONE]` 前追加 usage 块 |
| OpenAI Responses | `POST /v1/responses` | 字符串或消息数组 `input`、`instructions`；`response` 对象与事件流 |
| OpenAI Audio Speech | `POST /v1/audio/speech` | `model`、`input`（1–4096 字）、`voice`、`response_format`（`mp3` 或 `wav`）；返回 `audio/mpeg` MP3 字节 |
| Anthropic Messages | `POST /v1/messages` | `system` 与文本块；`message` 对象与 SSE；另支持 `/v1/messages/count_tokens` 本地估算 |
| Google Gemini | `POST /v1beta/models/<model>:generateContent` / `:streamGenerateContent` | `contents`、`systemInstruction` 与 SSE 增量块；兼容 `aivs-xiaoai/` 前缀与 URL 编码模型路径 |

模型接受裸型号 `LX04` 或 `aivs-xiaoai/LX04`。缺少 `model` 返回 `400 missing_model`，未知型号返回 `404 model_not_found`，空内容返回 `400 empty_prompt`，非法 JSON 返回 `400 invalid_json`；桥接或 AIVS 上游失败返回 502 与对应协议错误结构。`GET /v1/models` 由 Magpie 网关统一接管。

AIVS 上游单次查询有 **200 个 Unicode 字符** 硬限制，超出会返回固定错误「小爱出了点问题，请再试下吧」。插件在工具参数与桥接层强制校验，并将 system/developer/user/assistant/tool 消息、工具调用与结果摘要压缩到 200 字以内，优先保留最近一条用户消息。AIVS 不支持原生工具调用（`tool_call: false`、`temperature: false`、不支持图片），需要多步工具调用的 Agent 建议使用工具型模型。

### 语音朗读 / OpenAI TTS 兼容

供只支持 OpenAI TTS 的客户端使用：

- 地址：`https://magpie.example.com/v1`，API Key：Magpie 网关密钥
- 模型：`LX04`；音色：`XiaoMi`（茉莉），也支持 `AiNiRobot`、`XiaoMi_M88`、`XiaoMi_xinran` 及中文/拼音别名

```bash
curl https://magpie.example.com/v1/audio/speech \
  -H "Authorization: Bearer <gateway-key>" -H "Content-Type: application/json" \
  -d '{"model":"LX04","input":"你好，欢迎使用小爱朗读。","voice":"XiaoMi","response_format":"wav"}' \
  --output speech.mp3
```

- AIVS SDK 无独立纯 TTS 请求：插件用引导词「跟我说：」让小爱复述 `input` 并取回 MP3；小爱可能对个别文本改写。
- `input` 超过 196 字时按句切块（每块加引导词 ≤ 200 字）串行合成并拼接 MP3；总输入上限 4096 字，长文本会增加耗时。
- 支持 OpenAI 音色映射：`alloy` / `nova` / `coral` / `sage` / `marin` → `XiaoMi`；`echo` / `onyx` / `ash` / `verse` / `cedar` → `XiaoMi_M88`；`fable` → `XiaoMi_xinran`；`shimmer` / `ballad` → `AiNiRobot`。
- 只输出 MP3（`Content-Type: audio/mpeg`）；`response_format=wav` 同样返回 MP3，客户端需按文件头识别；其他格式返回 `400 unsupported_response_format`。`speed` 仅校验 0.25–4，不改变语速。

### 下游接入

```bash
# OpenAI Chat Completions（流式）
curl https://magpie.example.com/v1/chat/completions \
  -H "Authorization: Bearer <gateway-key>" -H "Content-Type: application/json" \
  -d '{"model":"aivs-xiaoai/LX04","messages":[{"role":"user","content":"你好"}],"stream":true}'

# OpenAI Responses
curl https://magpie.example.com/v1/responses \
  -H "Authorization: Bearer <gateway-key>" -H "Content-Type: application/json" \
  -d '{"model":"aivs-xiaoai/LX04","input":"你好"}'

# Anthropic Messages
curl https://magpie.example.com/v1/messages \
  -H "x-api-key: <gateway-key>" -H "anthropic-version: 2023-06-01" -H "Content-Type: application/json" \
  -d '{"model":"aivs-xiaoai/LX04","max_tokens":256,"messages":[{"role":"user","content":[{"type":"text","text":"你好"}]}]}'

# Google Gemini
curl "https://magpie.example.com/v1beta/models/LX04:generateContent" \
  -H "x-goog-api-key: <gateway-key>" -H "Content-Type: application/json" \
  -d '{"contents":[{"role":"user","parts":[{"text":"你好"}]}]}'
```

## Magpie 工具

工具名省略 `aivs-magpie_` 前缀；`chat` 与 `voice` 可用 `model_id`、`voice`、`volume`、`asr_lang`、`asr_vad`、`asr_partial_result`、`tts_lang`、`tts_codec`、`tts_audio_type`、`locale_lang`、`locale_location`、`locale_region` 覆盖默认值。`include_audio=true` 且有语音回复时附带 `audio/mpeg` 内容。

| 工具 | 说明 |
| --- | --- |
| `status` | 脱敏凭证、SDK 版本与默认型号/音色/语音/区域配置 |
| `models` / `voices` | 型号预设、自定义型号支持与四种音色 |
| `chat` | `text` 1–200 字，返回回复、耗时与事件统计 |
| `voice` | `wav_path`、`wav_base64`、`pcm_base64` 三选一（16 kHz 单声道 PCM16LE，≤30 秒 / 2 MiB） |
| `credentials_refresh` / `credentials_issue` | 刷新或重新签发（`rotate=true` 轮换虚拟设备） |
| `logout` | 必须 `confirm=true`，清除共享凭证、种子、扫码会话并移除登录标记 |
| `login_with_seed` / `login_qr_start` / `login_qr_poll` / `login_qr_cancel` | 导入种子、扫码登录与轮询/取消 |

## 安全与测试

- 凭证保存在 SDK `dataDir`；Magpie `plugin-auth.json` 保存 OAuth 标记与指纹；状态工具只返回脱敏摘要。
- 登录页仅监听 `loginPagePort`，会话在内存中（随机 128 位 ID、10 分钟过期、最多 32 个），只接受同源 API，带 CSP、禁止缓存与 iframe；密码只在当前请求内交给 Python worker，不写盘、不进日志。
- `/api/chat` 与内部接口只接受 TCP 回环且 Host 为 `127.0.0.1` / `localhost` / `[::1]`；工具结果和日志不包含二维码、登录 URL、密码或令牌原文。

```powershell
python -B -m unittest discover -s .\tests -v
node --test .\tests\plugin.test.mjs .\tests\login_server.test.mjs
node --check .\index.mjs
node --check .\login_server.mjs
```

随插件分发的第三方运行库许可见 [LICENSES](LICENSES/)。
