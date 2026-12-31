# `aivs_sdk` 模块参考

使用与命令行入口见 SDK 根目录 README；内嵌到其他项目时可使用 `python -m aivs_sdk --help` 查看命令。

## 模块

| 模块 | 职责 |
| --- | --- |
| `auth.py` | 使用登录种子走 ROPCGS 签发虚拟设备 token；`CredentialManager` 负责持久化、到期检查与 refresh 轮换 |
| `passport.py` | 小米 Passport 扫码/密码登录辅助，输出 `aivs-login-seed/v1` 种子 |
| `virtual_device.py` | 按 AIVS 设备 ID 算法由本地随机 MAC 生成 32 位虚拟 `device_id` |
| `client.py` | AIVS WebSocket 长连接客户端：文本 `chat()` 与 16 kHz PCM 语音 `voice()`，自动刷新凭据 |
| `voices.py` | `tone_id` 与中文音色别名解析 |
| `cli.py` / `__main__.py` | `status`、`issue`、`refresh`、`chat`、`voice` 命令行入口 |
| `profiles.py` | 产品 OAuth 配置与数据目录解析；`client_secret` 只从本地配置或环境读取 |
| `vendor/websockets/` | 随源码分发的 `websockets` 16.1.1 |
| `vendor/qrcode/` | 随源码分发的 `qrcode`，供登录二维码生成使用 |

## 数据目录与状态机

默认数据目录为项目根目录下 `data/`（可用 `LX04_AIVS_DATA` 覆盖），本地私有文件：

- `client.json`：`client_id`、`client_secret`；仓库不提供真实密钥。
- `aivs-login-seed.json`：登录种子（`service_token`、`user_id`、`miot_did`）。
- `aivs-sdk-state.json`：虚拟设备标识与 access/refresh token。

续取顺序：access token 临近到期时刷新并轮换 refresh token；refresh token 失效时回退登录种子重新走 ROPCGS；种子缺失时才需要重新登录。数据目录被 `.gitignore` 忽略。

## 依赖与约束

- 仅 `requests` 需要本地 Python 环境提供（见 `requirements.txt`）；`websockets`、`qrcode` 随 `vendor/` 分发，许可证见 `LICENSES/websockets-BSD.txt` 与 `LICENSES/qrcode-BSD.txt`。
- 不得把 `client_secret`、登录种子或令牌写入源码、README、日志或提交记录。
- 更换数据目录只用 `LX04_AIVS_DATA`；默认目录之外不自动创建缓存。
