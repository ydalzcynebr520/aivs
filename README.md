# AIVS

小爱同学 AIVS 组合项目，将 Python SDK、本机 Web 演示与 Magpie 供应商插件放在同一个仓库中。三者各自保留独立的运行入口、内置运行库副本和数据目录约定，可单独使用，也可组合为完整链路。

## 组成

| 目录 | 语言/运行环境 | 作用 |
| --- | --- | --- |
| `aivs-sdk/` | Python 3.11+ | AIVS SDK 与命令行工具：账号登录、令牌自动续期、虚拟设备、文本对话、ASR/TTS 与音色表 |
| `aivs-web/` | Python 3.11+ | 仅监听回环地址的本机 Web 演示：对话、语音、设备/音色选择、登录与凭证管理 |
| `aivs-magpie/` | Node.js + Python | Magpie 插件：注册「小爱同学 AIVS」供应商，提供 OpenAI / Anthropic / Google Gemini 兼容协议与 Magpie 工具 |

## 协作关系

- `aivs-sdk` 是协议与授权能力的基础；`aivs-web` 和 `aivs-magpie` 各自在 `vendor/aivs_sdk/` 内置一份 SDK 副本，避免部署时依赖外部路径。
- 扫码、密码或种子登录成功后，凭证/登录种子/状态保存在各自数据目录，默认是组件根目录下的 `data/`，可用 `LX04_AIVS_DATA` 或插件选项 `dataDir` 覆盖。
- `aivs-web` 面向本机浏览器调试；`aivs-magpie` 把同一套 AIVS 能力注册为 Magpie 供应商，供 Agent、DSH Go、朗读客户端通过标准协议调用。
- 所有组件都不内置账号、密钥、令牌或真实设备 ID；`data/`、`__pycache__/` 等运行数据已被 `.gitignore` 排除。

## 构建与测试

```powershell
# Web 演示离线测试
cd .\aivs-web
python -B -m unittest discover -s .\tests -v

# Magpie 插件测试
cd ..\aivs-magpie
python -B -m unittest discover -s .\tests -v
node --test .\tests\plugin.test.mjs .\tests\login_server.test.mjs
node --check .\index.mjs
node --check .\login_server.mjs
```

`aivs-sdk` 提供命令行入口 `python -m aivs_sdk status` 等；完整命令见子目录 README。各组件依赖 Python 3.11+、`requests` 及各自的第三方许可证文件（见各目录的 `LICENSES/`）。

## 子项目文档

- [aivs-sdk](aivs-sdk/README.md) · [SDK 模块说明](aivs-sdk/aivs_sdk/README.md)
- [aivs-web](aivs-web/README.md)
- [aivs-magpie](aivs-magpie/README.md)

请勿把 `client.json`、`aivs-login-seed.json`、`aivs-sdk-state.json` 或任何真实账号信息提交到仓库或分享到日志。

## 许可证

本项目采用 MIT 许可，见 [LICENSE](LICENSE)；各组件随源码分发的第三方运行库许可见对应目录的 `LICENSES/`。
