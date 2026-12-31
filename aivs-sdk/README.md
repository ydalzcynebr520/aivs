# AIVS SDK

小爱同学 AIVS 云端 Python SDK 与命令行工具：账号授权、令牌自动刷新、虚拟设备 ID、云端文本对话、语音识别与合成，以及音色表。

## 目录结构

| 路径 | 说明 |
| --- | --- |
| `aivs_sdk/` | SDK 与 CLI：`auth.py`、`client.py`、`passport.py`、`profiles.py`、`voices.py`、`virtual_device.py`、`cli.py` |
| `aivs_sdk/vendor/` | 随仓库分发的 `websockets` 与 `qrcode` 运行库 |
| `tools/lx04_client.py` | 面向 `api.ai.xiaomi.com` / `speech.ai.xiaomi.com` 的通用 HTTP/WSS 调试客户端 |

## 数据目录与凭据

默认数据目录为项目根目录下的 `data/`；可用环境变量 `LX04_AIVS_DATA` 覆盖。该目录被 `.gitignore` 忽略。

| 文件 | 用途 | 是否可提交 |
| --- | --- | --- |
| `client.json` | 产品 OAuth 的 `client_id`、`client_secret` | 否，本地私有 |
| `aivs-login-seed.json` | 独立登录账号种子（`service_token`、`user_id`、`miot_did`） | 否，本地私有 |
| `aivs-sdk-state.json` | 虚拟设备标识与 access/refresh token | 否，本地私有 |
| `lx04-cloud-credentials.json`（可选） | 旧设备快照种子，仅在无独立登录种子时使用 | 否，本地私有 |

`client_secret` 也可通过 `LX04_AIVS_CLIENT_SECRET` 或 `LX04_AIVS_CLIENT_CONFIG` 指向的外部 JSON 提供；未提供时会明确报错，不会发送空密钥。仓库不包含任何真实密钥、令牌或账号信息。

## 环境与安装

需要 Python 3.11+ 与 `requests`；`websockets`、`qrcode` 已随 `aivs_sdk/vendor` 分发。

```powershell
python -m pip install -r .\aivs_sdk\requirements.txt
```

## 命令行用法

```powershell
# 查看虚拟设备、令牌状态与到期时间（不打印令牌原文）
python -m aivs_sdk status

# 首次或续签：生成新的虚拟设备并签发 token
python -m aivs_sdk issue

# 强制刷新并轮换 refresh token
python -m aivs_sdk refresh

# 文本对话并保存 MP3
python -m aivs_sdk chat "现在几点" --audio .\reply.mp3

# 16 kHz 单声道 PCM16 WAV：云端 ASR → NLP → TTS
python -m aivs_sdk voice .\sample16k.wav --audio .\voice-reply.mp3
```

音色可用 `--voice` 指定 canonical `tone_id` 或中文别名：`蜜糖`（`AiNiRobot`，默认）、`茉莉`（`XiaoMi`）、`青葱`（`XiaoMi_M88`）、`泡芙`（`XiaoMi_xinran`）。`--audio` 输出路径由调用者显式指定。

通用请求客户端：

```powershell
python .\tools\lx04_client.py http --path /speech/v1.0/access --header-env "Authorization=LX04_AUTH" --output .\reply.bin
```

## Python 调用

```python
from aivs_sdk import CredentialManager
from aivs_sdk.client import AivsClient

manager = CredentialManager()
state = manager.ensure_valid()
print(state["device"]["device_id"])

client = AivsClient(manager)
try:
    result = client.chat("今天天气怎么样")
    print(result["reply"])
finally:
    client.close()
```

## 说明

- 数据目录只使用 `LX04_AIVS_DATA` 或项目内 `data/`；请勿把 `client.json`、登录种子或令牌提交到仓库。
- 登录与云端调用依赖小米账号服务；请只在自己的账号和合规场景下使用。
- 随源码分发的第三方运行库许可见 [LICENSES](LICENSES/)。
