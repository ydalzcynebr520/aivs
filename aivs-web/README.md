# AIVS Web 演示

通过本机网页使用小爱 AIVS 的文本对话、语音、设备/音色选择、小米账号登录与凭证管理。项目自带 SDK 运行库，仅监听回环地址，随源码独立运行。

## 启动

需要 Python 3.11+ 与 `requests`。在项目目录运行：

```powershell
.\start.bat
.\start.bat -Port 8788
```

也可直接执行：

```powershell
python -B .\server.py
```

`start.bat` / `start.ps1` 接受 `-Port` 与 `-Python`；`server.py` 的 `--host` 仅支持 `127.0.0.1`、`localhost`、`::1`，端口 `0` 由系统分配。终端会打印访问地址，按 `Ctrl+C` 结束。启动器会依次查找 `LX04_WEB_PYTHON`、PATH 中的 `python` / `python3`、`py -3`、常见安装目录、Windows 注册表 PythonCore 记录和本机运行时，选用第一个满足 Python 3.11+ 且能导入 `requests` 的解释器。

## 功能

- **对话**：输入文字或录制 1–30 秒麦克风音频（转为 16 kHz 单声道 PCM16LE），显示识别文本、回复、耗时与事件统计；支持停止/静音/重播/清空当前页消息。
- **设置**：模型、音色、音量用于下一次发送并可保存为默认值；仅 LX04 已验证，其余预设或自定义模型 ID 可能被云端拒绝。
- **登录**：小米设备扫码或账号密码登录，支持图形验证码、短信/邮箱二次验证；可填写 `miot_did`。若云端要求额外安全操作，先在小米账号安全中心处理。
- **凭证管理**：刷新、重新签发、轮换虚拟设备、退出登录（清除 SDK 状态与登录种子）。
- **诊断**：显示最近一次对话事件、耗时和音频帧数；关闭自动播放后可手动播放语音。

## 目录结构

| 路径 | 说明 |
| --- | --- |
| `server.py` | HTTP 服务、静态页面与 `/api/*` 接口 |
| `login.py` | 登录状态机（扫码/密码/验证码/二次验证） |
| `sdk_runtime.py` | 加载随项目分发的 SDK 并绑定本地数据目录 |
| `vendor/aivs_sdk/` | 随项目分发的 AIVS SDK 与运行库 |
| `static/` | 页面、样式与前端脚本 |
| `tests/` | 离线 HTTP 与 SDK 接线测试 |
| `data/` | 本地运行数据（已忽略，不提交） |

## 数据与安全

- 数据目录为项目根目录下 `data/`（可用 `LX04_AIVS_DATA` 覆盖）；Web 设置保存在同目录 `web-settings.json`（原子替换）。凭证与登录种子由 SDK 管理，页面不使用浏览器持久化存储。
- 服务只监听回环地址，校验 `Host`、`Origin` 与 POST 的 `X-LX04-CSRF`；请求体上限 4 MB，响应 `Cache-Control: no-store`。状态接口只返回脱敏信息。
- 麦克风录音需要浏览器授权，并依赖 AudioWorklet 与安全上下文（`localhost` / `127.0.0.1`）。
- 不要把 `data/client.json`、登录种子、令牌或任何真实账号信息提交到仓库。

## API

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/status` | 脱敏凭证状态、登录种子标记、默认设置与 SDK 版本 |
| GET | `/api/models`、`/api/voices` | 模型预设与四种 SDK 音色 |
| GET / POST | `/api/settings` | 读取或保存 `model_id`、`voice`、`volume`、`auto_play` |
| POST | `/api/chat` | 文本对话（最多 4000 字符），返回回复与 Base64 MP3 |
| POST | `/api/call` | 语音对话（`pcm_base64`），返回识别文本、回复与 Base64 MP3 |
| GET | `/api/auth/status`、`/api/auth/qr/status` | 登录会话与扫码进度 |
| POST | `/api/auth/qr/start`、`/api/auth/cancel` | 开始二维码登录或取消当前登录 |
| POST | `/api/auth/password`、`/api/auth/captcha`、`/api/auth/send-code`、`/api/auth/verify` | 账号密码、图形验证码、验证方式、二次验证 |
| POST | `/api/auth/logout` | 清除登录种子、凭证与进程内登录会话 |
| POST | `/api/credentials/refresh`、`/issue`、`/rotate-device` | 刷新、重新签发、轮换虚拟设备 |
| GET | `/api/events?limit=1` | 最近的脱敏对话事件统计（`limit` 1–12） |

## 测试

```powershell
python -B -m unittest discover -s .\tests -v
```

随项目分发的第三方运行库许可见 [LICENSES](LICENSES/)。
