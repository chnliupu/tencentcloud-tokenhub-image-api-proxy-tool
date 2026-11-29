# 腾讯云 TokenHub 图片 API 代理与 OpenWebUI 工具

本项目包含两个自包含的实用工具，用熟悉的接口封装腾讯云 **TokenHub WAND** 生图模型
（混元生图 Hy-Image、Seedream、MiniMax、WAND-Vega）：

| 文件 | 说明 | 适用场景 |
| --- | --- | --- |
| [`src/tokenhub_wand_openai_proxy.py`](src/tokenhub_wand_openai_proxy.py) | 零依赖的 HTTP 服务，对外提供 **OpenAI Images API**（`/v1/images/generations`、`/v1/images/edits`、`/v1/models`），内部把请求翻译成对应的 TokenHub WAND 协议。 | 任何已经支持 OpenAI 兼容图片接口的应用：OpenAI SDK、OpenWebUI 的 *OpenAI* 图片引擎、LangChain、n8n、自写脚本等。 |
| [`src/openwebui_tokenhub_wand_tool.py`](src/openwebui_tokenhub_wand_tool.py) | **OpenWebUI Tool**（`Tools` 类），让任意聊天模型通过 Native Function Calling 直接调用 `generate_image` / `edit_image`，支持 Valves、用户级覆盖和图片自动持久化。 | 不想额外部署代理、希望直接在 OpenWebUI 聊天中生成图片的用户。 |

两个文件均按 TokenHub WAND 公开文档实现，并且刻意保持轻量：代理只使用 Python 标准库，
Tool 仅依赖 OpenWebUI 自带的 `pydantic`。

> English documentation: [README.md](README.md)

---

## 目录

- [功能特性](#功能特性)
- [环境要求](#环境要求)
- [仓库结构](#仓库结构)
- [第一部分：OpenAI 兼容图片代理](#第一部分openai-兼容图片代理)
  - [快速开始](#快速开始)
  - [配置项](#配置项)
  - [接口说明](#接口说明)
  - [请求示例](#请求示例)
  - [模型路由](#模型路由)
  - [在 OpenWebUI 中接入代理](#在-openwebui-中接入代理)
  - [错误格式](#错误格式)
- [第二部分：OpenWebUI Tool](#第二部分openwebui-tool)
  - [安装步骤](#安装步骤)
  - [Valves 配置](#valves-配置)
  - [用户级 Valves](#用户级-valves)
  - [Tool 函数](#tool-函数)
  - [展示模式与图片存储](#展示模式与图片存储)
  - [示例提示词](#示例提示词)
- [支持的模型](#支持的模型)
- [协议映射](#协议映射)
- [测试](#测试)
- [常见问题](#常见问题)
- [安全说明](#安全说明)
- [许可证](#许可证)

---

## 功能特性

- **OpenAI 兼容接口**：支持 `POST /v1/images/generations`、
  `POST /v1/images/edits`（JSON 或 `multipart/form-data`）、`GET /v1/models`、
  `GET /healthz`，以及 CORS 预检。
- **五种协议适配器**：聊天式同步、提示词式同步、参考图生成、生成/编辑分离，以及
  异步提交加轮询的任务式接口，全部由一个模型名自动分流。
- **标准响应结构**：`{"created": …, "data": [{"url": …}]}`；当
  `response_format=b64_json`（或 `--force-b64`）时返回 `b64_json`。
- **OpenAI 风格结构化错误**：`{"error": {"message", "type", "param", "code"}}`，
  并映射到合理的 HTTP 状态码（400/401/404/502/504）。
- **配置灵活**：同时支持命令行参数与环境变量，默认只监听回环地址。
- **OpenWebUI 原生 Tool**：支持 Valves、`UserValves` 覆盖、status/files 事件、
  Native Function Calling，并可把图片转存到 OpenWebUI 文件库，链接永不过期。
- **运行时零第三方依赖**：代理仅使用标准库。

## 环境要求

- Python **3.10+**。
- 一个可用的腾讯云 TokenHub API Key，并且账号已开通对应生图模型。国际站通常使用
  `https://tokenhub-intl.tencentcloudmaas.com`，国内站通常使用
  `https://tokenhub.tencentmaas.com`，请选择与 Key 匹配的站点地址。
- 使用 Tool 时需要已运行的 OpenWebUI 实例（Tool 在可用时会导入
  `open_webui.models.files` 与 `open_webui.storage.provider`，导入失败会优雅降级）。
- 运行测试无需额外依赖（`pydantic` 为可选项，缺失时测试会注入最小替身）。

## 仓库结构

```
tencentcloud-tokenhub-image-api-proxy-tool/
├── src/
│   ├── openwebui_tokenhub_wand_tool.py       # OpenWebUI Tool（粘贴到 工作空间 → 工具）
│   └── tokenhub_wand_openai_proxy.py         # OpenAI 兼容 HTTP 代理
├── test/
│   ├── __init__.py                           # 支持在仓库根目录直接执行 unittest discover
│   ├── test_openwebui_tokenhub_wand_tool.py  # Tool 的单元/集成测试
│   └── test_tokenhub_wand_openai_proxy.py    # 代理的单元/端到端测试
├── LICENSE                                   # MIT 许可证
├── README.md                                 # 英文文档
└── README.zh-CN.md                           # 中文文档（本文件）
```

---

## 第一部分：OpenAI 兼容图片代理

```
 OpenAI SDK / OpenWebUI / 任意客户端
              │  /v1/images/generations · /v1/images/edits
              ▼
  src/tokenhub_wand_openai_proxy.py      （标准库 ThreadingHTTPServer）
              │  模型名 → 协议适配器
              ▼
  腾讯云 TokenHub WAND API
              │  hy-image · seedream · minimax · wand-vega
              ▼
        图片 URL / b64_json
```

### 快速开始

```bash
export TOKENHUB_API_KEY="sk-your-tokenhub-key"

python3 src/tokenhub_wand_openai_proxy.py
# → TokenHub WAND -> OpenAI proxy listening on http://127.0.0.1:8787
```

常用参数：

```bash
python3 src/tokenhub_wand_openai_proxy.py \
  --host 127.0.0.1 \
  --port 8787 \
  --upstream https://tokenhub-intl.tencentcloudmaas.com \
  --api-key "$TOKENHUB_API_KEY" \
  --timeout 180 \
  --poll-interval 2.0 \
  --poll-timeout 180 \
  --log-level INFO
```

完整的参数列表可通过 `python3 src/tokenhub_wand_openai_proxy.py --help` 查看。

### 配置项

每个参数都有对应的环境变量作为兜底，方便在容器或 systemd 中不写命令行参数直接启动。

| 命令行参数 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--host` | `WAND_PROXY_HOST` | `127.0.0.1` | 监听地址。 |
| `--port` | `WAND_PROXY_PORT` | `8787` | 监听端口。 |
| `--upstream` | `TOKENHUB_BASE_URL` | `https://tokenhub-intl.tencentcloudmaas.com` | TokenHub 基础地址，末尾的 `/v1` 会被自动去掉。 |
| `--api-key` | `TOKENHUB_API_KEY` | *（空）* | 当请求未携带 `Authorization` 时使用的兜底 Key。 |
| `--timeout` | `WAND_PROXY_TIMEOUT` | `180` | 单次上游 HTTP 请求超时（秒）。 |
| `--poll-interval` | `WAND_PROXY_POLL_INTERVAL` | `2.0` | WAND-Vega 异步任务轮询间隔（秒）。 |
| `--poll-timeout` | `WAND_PROXY_POLL_TIMEOUT` | `180` | WAND-Vega 异步任务轮询总超时（秒）。 |
| `--force-b64` | `WAND_PROXY_FORCE_B64` | 关闭 | 始终下载结果链接并返回 `b64_json`。真值：`1`、`true`、`yes`、`on`。 |
| `--log-level` | `WAND_PROXY_LOG_LEVEL` | `INFO` | `DEBUG`、`INFO`、`WARNING`、`ERROR`。 |

API Key 的取用顺序：优先转发请求自带的 `Authorization: Bearer …`；请求未携带时使用
`--api-key` / `TOKENHUB_API_KEY`；两者都不存在则返回 `401`。

模型 ID 可以带 OpenWebUI 的连接前缀（例如 `my-connection:hy-image-v3.5-preview`），
路由前会自动去掉前缀。

`size` 为 `auto`、空字符串或 `null` 时表示"交给模型决定"，不会透传给上游。

### 接口说明

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz`、`/health` | 健康检查，返回 `{"status": "ok", "upstream": "…"}`。 |
| `GET` | `/v1/models`、`/models` | 以 OpenAI 格式列出支持的图片模型（`owned_by: tencent-tokenhub`）。 |
| `POST` | `/v1/images/generations` | 文生图。JSON 字段：`model`、`prompt`、`size`、`n`、`seed`、`response_format` 及模型专属扩展。 |
| `POST` | `/v1/images/edits` | 图生图/修图。支持 `multipart/form-data`（`image`、`prompt`、`model`、`size`、`n` 等），也支持 JSON 形式的 `image` / `images`（URL、data URI 或对象）。 |
| `OPTIONS` | 任意 | CORS 预检，返回 `204`。 |

成功响应遵循 OpenAI Images 结构：

```json
{
  "created": 1764374400,
  "data": [
    { "url": "https://…/generated.png" },
    { "url": "https://…/generated-2.png" }
  ]
}
```

### 请求示例

使用 `curl` 生成图片：

```bash
curl -s http://127.0.0.1:8787/v1/images/generations \
  -H "Authorization: Bearer $TOKENHUB_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
        "model": "hy-image-v3.5-preview",
        "prompt": "一只冲浪的小熊猫，电影级光影",
        "size": "2048x2048",
        "n": 1
      }'
```

使用 `multipart/form-data` 编辑图片（与 OpenAI SDK 发送的格式一致）：

```bash
curl -s http://127.0.0.1:8787/v1/images/edits \
  -H "Authorization: Bearer $TOKENHUB_API_KEY" \
  -F "model=seedream-image-v5.0-flash" \
  -F "prompt=把这张照片变成水彩画风格" \
  -F "image=@cat.png"
```

请求 Base64 输出：

```bash
curl -s http://127.0.0.1:8787/v1/images/generations \
  -H "Authorization: Bearer $TOKENHUB_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"minimax-image-h3","prompt":"霓虹城市夜景","response_format":"b64_json"}'
```

使用官方 OpenAI Python SDK：

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8787/v1",
    api_key="sk-your-tokenhub-key",  # 会作为 Bearer Token 转发给 TokenHub
)

result = client.images.generate(
    model="hy-image-v3.5-preview",
    prompt="黄昏时分的灯塔，长曝光",
    size="1024x1024",
    n=1,
)
print(result.data[0].url)
```

### 模型路由

路由基于模型名前缀、不区分大小写，匹配到的第一个适配器生效。

| 模型前缀 | 适配器 | 上游接口 | 模式 |
| --- | --- | --- | --- |
| `hy-image-v3.5*`、`hy-image-3.5*` | Hy-Image-3.5 | `POST /v1/wand/hunyuan-image/v35-generation` | 同步、聊天式（`messages` 中包含 `image_url` 与 `text` 块）；`n` 最大 4，会拆成并行请求。 |
| `hy-image*`、`hunyuan-image*` | Hy-Image-3.0 | `POST /v1/wand/hunyuan-image/v3-generation` | 同步、提示词式。 |
| `seedream*` | Seedream | `POST /v1/wand/si-image/generation` | 同步；支持参考图 `images`。 |
| `minimax*` | MiniMax H3 | `POST /v1/wand/minimax-image/generation` 或 `/edits` | 同步；带参考图时自动改用 `/edits`。 |
| `wand-vega-image*` | WAND-Vega | `POST /v1/wand/vega-images/tasks`，再 `GET …/tasks/{task_id}` | 异步：提交任务 → 轮询至 `completed`/`failed` → 返回结果链接。 |

其他模型名会被拒绝，返回 `400` 与 `code: "model_not_found"`。

补充说明：

- Hy-Image-3.5 的 `n` 上限为 **4**（每个单位都是一次独立的上游请求）。其余适配器
  原样透传 `n`；WAND-Vega 不支持 `n`。
- `size` 会透传给 Hy-Image、Seedream、MiniMax。WAND-Vega 使用
  `aspect_ratio` / `resolution`，若请求中带有这些字段会原样传递。
- WAND-Vega 最长等待 `--poll-timeout` 秒，超时返回 `504` 与
  `code: "task_timeout"`。

### 在 OpenWebUI 中接入代理

1. 启动代理（与 OpenWebUI 同机时绑定 `127.0.0.1:8787`；若 OpenWebUI 运行在
   Docker 中，请使用容器可达的地址，例如 `host.docker.internal`）。
2. 打开 OpenWebUI：**管理员设置 → 连接 → OpenAI API**。
   - 基础地址：`http://127.0.0.1:8787/v1`
   - API Key：任意值，或直接填 TokenHub Key（会被转发到上游）。
3. 在 **管理员设置 → 图像 → 图像生成引擎** 中选择 `OpenAI`（或使用该连接的引擎），
   再选择列表中的图片模型，例如 `hy-image-v3.5-preview`。

由于 `/v1/models` 已经列出这些图片模型，它们会自动出现在图片模型选择器中。

### 错误格式

所有失败都使用 OpenAI 错误信封：

```json
{
  "error": {
    "message": "Unsupported model 'foo'. Supported prefixes: …",
    "type": "invalid_request_error",
    "param": null,
    "code": "model_not_found"
  }
}
```

| 状态码 | 常见原因 |
| --- | --- |
| `400` | 参数缺失或非法、未知模型、multipart 请求体格式错误。 |
| `401` | 没有 `Authorization` 头，也没有配置兜底 Key。 |
| `404` | 路径不存在。 |
| `502` | 上游 HTTP/JSON 异常、图片下载失败、任务失败。 |
| `504` | 上游请求或 WAND-Vega 轮询超时。 |

---

## 第二部分：OpenWebUI Tool

```
 OpenWebUI 聊天（Native Function Calling）
              │  generate_image(prompt, …) · edit_image(prompt, …)
              ▼
 src/openwebui_tokenhub_wand_tool.py  （Tools + Valves）
              │  直接调用 WAND 协议（urllib，无额外依赖）
              ▼
 腾讯云 TokenHub WAND API
              │
     ┌────────┴─────────┐
     ▼                  ▼
 Markdown 图片标签   OpenWebUI 图片附件
   （供模型输出）      （永久文件链接）
```

### 安装步骤

1. 打开 OpenWebUI 的 **工作空间 → 工具 → +**（新建工具）。
2. 粘贴 [`src/openwebui_tokenhub_wand_tool.py`](src/openwebui_tokenhub_wand_tool.py)
   的全部内容并保存。
3. 打开该工具的 **Valves**，至少配置：
   - `TENCENT_API_KEY`：TokenHub API Key；
   - `TENCENT_BASE_URL`：`https://tokenhub-intl.tencentcloudmaas.com` 或
     `https://tokenhub.tencentmaas.com`。
4. 把工具关联到某个模型（**工作空间 → 模型 → 编辑 → 工具**），或在聊天中通过
   **+** 按钮按会话启用，并确认该模型已开启函数调用。
5. 让模型"画一张图"，它会自动调用 `generate_image`。

Tool 不需要额外启动服务，直接在 OpenWebUI 进程内运行。

### Valves 配置

| Valve | 默认值 | 说明 |
| --- | --- | --- |
| `TENCENT_API_KEY` | *（空）* | 腾讯云 TokenHub API Key，必填。 |
| `TENCENT_BASE_URL` | `https://tokenhub-intl.tencentcloudmaas.com` | TokenHub 地址（国际站或国内站）。 |
| `DEFAULT_GEN_MODEL` | `hy-image-v3.5-preview` | 默认文生图模型 ID。 |
| `DEFAULT_EDIT_MODEL` | `hy-image-v3.5-preview` | 默认修图/图生图模型 ID。 |
| `DEFAULT_SIZE` | *（空）* | 默认图片尺寸，例如 `1024x1024`、`2048x2048`；留空由模型决定。 |
| `SAVE_TO_OPENWEBUI_FILES` | `true` | 下载结果并转存到 OpenWebUI 文件库，返回永久的 `/api/v1/files/<id>/content` 链接。 |
| `RETURN_BASE64` | `true` | 无法转存为 OpenWebUI 文件时，把图片内嵌为 Base64 data URI（避免 12 小时链接过期）。 |
| `DISPLAY_MODE` | `markdown` | `markdown`、`files` 或 `both`，详见[展示模式](#展示模式与图片存储)。 |
| `TIMEOUT` | `180` | 上游 HTTP 请求超时（秒）。 |
| `POLL_INTERVAL` | `2.0` | WAND-Vega 异步任务轮询间隔（秒）。 |
| `POLL_TIMEOUT` | `180.0` | WAND-Vega 异步任务轮询总超时（秒）。 |

### 用户级 Valves

在管理员允许的前提下，每个用户都可以在 **设置 → 工具** 中覆盖默认值：

| 用户级 Valve | 覆盖对象 |
| --- | --- |
| `GEN_MODEL` | `DEFAULT_GEN_MODEL` |
| `EDIT_MODEL` | `DEFAULT_EDIT_MODEL` |
| `SIZE` | `DEFAULT_SIZE` |

模型与尺寸的取值顺序均为：函数显式参数 → 用户级 Valve → 全局 Valve → 内置默认值。

### Tool 函数

| 函数 | 参数 | 行为 |
| --- | --- | --- |
| `generate_image` | `prompt`（必填）、`model`、`size`、`seed` | 文生图。 |
| `edit_image` | `prompt`（必填）、`model`、`size`、`seed`、`image_urls` | 编辑已有图片。未传 `image_urls` 时，Tool 会从对话历史向前查找最近一条包含图片的消息（Markdown 图片、`image_url` 片段或上传文件）；若引用的是本地 `/api/v1/files/<id>/content`，会从磁盘读取并转成 data URI 后再发给上游。 |

两个函数都会返回一段简短的文字摘要加 Markdown 图片标签；`DISPLAY_MODE` 决定是否
同时把图片作为聊天附件推送。

出错时会返回可读字符串（例如 `Image operation failed: Prompt is required for MiniMax.`），
并同时发送 `status` 事件，便于模型向用户解释原因。

### 展示模式与图片存储

| `DISPLAY_MODE` | 行为 |
| --- | --- |
| `markdown` | 在工具输出中返回 `![Generated Image](url)`。由于模型可以原样复制该标签，因此兼容 Native Function Calling。 |
| `files` | 发送 `files` 事件，由 OpenWebUI 渲染为图片附件卡片。 |
| `both` | 同时执行以上两种。 |

若开启了 `SAVE_TO_OPENWEBUI_FILES` 且存在用户上下文，图片会通过 OpenWebUI 的
`Storage` + `Files` 模型保存，返回的 `/api/v1/files/<id>/content` 链接不会过期；
否则在 `RETURN_BASE64` 开启时内嵌为 data URI，关闭时则原样返回 TokenHub 的
临时链接。

> 即使选择 `markdown` 模式，包含 data URI 的图片也总会额外发送一次 `files` 事件，
> 以保证聊天界面能够正常渲染。

### 示例提示词

```
生成一张雪山山脊上雪豹的照片，日出时分。
```

```
做一张 2048x2048 的爵士音乐节海报，装饰艺术风格。
```

```
把我刚上传的图片变成铅笔素描。
```

```
把你上一张生成的图改成水彩画风格。
```

```
用 seedream-image-v5.0-pro 为 "Lumen" 设计一个极简 logo。
```

---

## 支持的模型

`GET /v1/models`（以及 Tool 的默认值）会暴露以下模型 ID：

| 系列 | 模型 ID |
| --- | --- |
| Hy-Image 3.5 | `hy-image-v3.5-preview` |
| Hy-Image 3.0 | `hy-image-v3` |
| Seedream | `seedream-image-v5.0-flash`、`seedream-image-v5.0-pro`、`seedream-image-v5.0-lite`、`seedream-image-v5.5` |
| MiniMax | `minimax-image-h3`、`minimax-image-h3-highspeed` |
| WAND-Vega | `wand-vega-image-lite`、`wand-vega-image-flash`、`wand-vega-image-pro`、`wand-vega-image-1.5-pro` |

可用性取决于你的 TokenHub 订阅；代理除家族前缀外不会额外校验模型 ID。

## 协议映射

| 能力 | OpenAI 请求 | TokenHub WAND 调用 |
| --- | --- | --- |
| 模型列表 | `GET /v1/models` | 静态列表（`build_models_payload`）。 |
| 文生图 | `POST /v1/images/generations` | 各家族对应端点，携带 `prompt`（以及 `size`、`seed`、`n` 等）。 |
| 图生图 | `POST /v1/images/edits` | 参考图会转换为 `image_url` 块（Hy-Image-3.5）、`images` 数组（Seedream / WAND-Vega），或 `images: [{image_url}]`（MiniMax `/edits`）。 |
| Base64 输出 | `response_format=b64_json` | 下载结果链接并在本地做 Base64 编码。 |
| 异步任务 | *（对调用方透明）* | WAND-Vega 提交 + 轮询循环。 |

图片既可以是公网 URL、`data:` URI，也可以是 multipart 上传；代理会依次根据文件魔数、
分片头、文件名判断 MIME 类型。

---

## 测试

两个模块都带有 `unittest` 测试；测试会启动本地 Mock TokenHub 服务，无需联网，也无需
真实凭据。

```bash
cd tencentcloud-tokenhub-image-api-proxy-tool
python3 -m unittest discover -s test -v
```

预期输出：

```
Ran 15 tests in ~1s

OK
```

覆盖范围：

- **代理**：参数归一化、multipart 解析、`n` 拆并发、五种适配器、WAND-Vega 轮询、
  `b64_json` 转换、错误映射、健康检查与模型列表。
- **Tool**：markdown/`files`/`both` 三种展示模式、从上传图片与历史图片发起编辑、
  WAND-Vega 轮询、Base64 兜底、错误路径，以及 OpenWebUI 文件保存/回读闭环
  （用打桩模块模拟）。

## 常见问题

| 现象 | 可能原因 / 处理方式 |
| --- | --- |
| `401 Missing Authorization Bearer API key` | 客户端没有带 Key，也没有配置 `TOKENHUB_API_KEY` / `--api-key` 兜底。 |
| `502 upstream_unreachable` | `--upstream` 填错、无外网出口、代理或 DNS 问题。 |
| `400 model_not_found` | 模型 ID 不以受支持的家族前缀开头，请对照[模型路由](#模型路由)。 |
| `504 upstream_timeout` / `task_timeout` | 调大 `--timeout` / `--poll-timeout`；高峰时段 WAND-Vega 任务可能较慢。 |
| OpenWebUI 访问不到代理 | 换成 OpenWebUI 容器可达的地址（如 `host.docker.internal:8787`），并确认代理监听的网卡容器可见。 |
| Tool 一直没被调用 | 确认该模型已开启函数调用并已关联 Tool，且 Valves 中已填写 `TENCENT_API_KEY`。 |
| 大约 12 小时后图片消失 | TokenHub 链接是临时的。开启 `SAVE_TO_OPENWEBUI_FILES`（永久链接）或 `RETURN_BASE64`（内嵌数据）。 |
| `Failed to download generated image` | 上游链接已过期或主机不可达；稍后重试，若持续出现请检查网络策略。 |

## 安全说明

- 代理**自身没有任何鉴权**，默认只监听 `127.0.0.1`。不要把它暴露到不可信网络；如确需
  对外提供，请在前面加一层带鉴权的反向代理。
- 代理会在响应中设置 `Access-Control-Allow-Origin: *`，因此只要能访问到它，任意网页
  都可以发起调用。
- API Key 会原样转发给 TokenHub，且不会以 `INFO` 级别写进日志。
- Tool 以 OpenWebUI 服务端权限运行；仅在解析对话中出现的 `/api/v1/files/<id>/content`
  引用时读取本地文件。
- 建议使用环境变量或密钥管理服务，而不是命令行参数（进程参数可能通过 `ps` 泄露）。

---

## 许可证

本项目基于 [MIT License](LICENSE) 发布。

Copyright (c) 2026 chnliupu

允许商业使用、修改与再分发，条件是在软件的所有副本或主要部分中保留上述版权声明与
本许可声明。
