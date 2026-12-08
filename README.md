# google-flow-cli

**让 Antigravity（反重力）、Cursor、Claude Code 或本地脚本，通过轻量 Chrome MV3 插件或本地 CDP 直接调用你自己的 Google Flow 额度出 4K 图和 1080p 视频。**

> **English TL;DR:** Zero-dependency Python 3.10+ CLI + ~200-line auditable Chrome MV3 extension to drive your own already-logged-in `flow.google.com` tab from AI coding agents (Antigravity / Cursor / Claude Code) or local batch scripts. Generate 4K images (`Nano Banana 2.1`) and 1080p native-audio videos (`Omni 1.2 Flash`) using your own Google One / Google Flow quota — never exports cookies, never bypasses login/CAPTCHA, binds `127.0.0.1` only.

![Real batch outputs generated via google-flow-cli](docs/showcase.jpg)

零第三方依赖（纯 Python 3.10+ 标准库 + 200 余行可审计 Chrome MV3 扩展），复用你日常已登录的 Chrome 会话与自有 Google One / Google Flow 积分池。

> **合规与安全声明（使用前请阅读）**
> - 本工具仅在你本机操作**你本人已登录**的 `https://flow.google.com/` 标签页，消费你账号自有的 Google Flow 免费/订阅积分。
> - **绝不读取或导出 Cookie**，不接触任何其他网站（扩展权限严格锁定在 `https://flow.google.com/*` 与 `127.0.0.1`），不向任何第三方服务器发送数据。
> - **绝不绕过登录、人机验证（CAPTCHA）、计费或配额限制**；一旦检测到登录页或验证码弹窗会立即自动停止，需由你本人在浏览器中手动处理。
> - 本项目与 Google 无关，仅为个人效率与自动化开源工具；请遵守 Google 服务条款与当地法规。

---

## 为什么做这个工具？

开了 Google One AI 会员（Plus / Pro / Ultra）的开发者，大多在 Antigravity / Cursor / Claude Code 里跑 Agent，但 Google Flow 里的 **0 积分 4K 出图（Nano Banana 2.1）** 和 **每日免费 50 积分 + 0 积分超分视频（Omni 1.2 Flash）** 却只能手动在网页上点点点。

装上这个轻量本地桥接插件后，你的 AI Agent 或批处理脚本可以直接在终端里：
- 查余额（0 消耗）：`python3 flow_cli.py status`
- 出 4K 原图：`python3 flow_cli.py image --prompt "..." --upscale 4k`
- 出 720p / 1080p 带原生音效视频：`python3 flow_cli.py video --prompt "..." --resolution 720p --upscale 1080p`
- 断点续跑整批分镜清单：`python3 flow_cli.py batch --manifest manifest.example.json`

---

## 工作原理

```text
Antigravity / Cursor / Claude Code / Terminal
                    │
                    ▼  (flow_cli.py · 纯 Python 标准库)
      ┌─────────────┴──────────────┐
      │                            │
      ▼ Mode A（推荐，免重启 Chrome） ▼ Mode B（免装插件）
bridge.py (127.0.0.1:18790)   Chrome DevToolsActivePort
      │  localhost long-poll       │  RFC6455 WebSocket CDP
      ▼                            │
extension/ (MV3 Chrome 插件)       │
      └─────────────┬──────────────┘
                    ▼  chrome.debugger（仅限 flow.google.com）
       你本机已登录的 Google Flow 标签页
```

---

## 2 分钟上手（Mode A：Chrome 插件桥接，推荐）

无需重启日常 Chrome，无需安装任何 `pip` 或 `npm` 包。

### 第 1 步：启动本机桥接服务

```bash
git clone https://github.com/diankourenxia/google-flow-cli.git
cd google-flow-cli

# 可选：设置自定义访问令牌增强本机安全
# export FLOW_BRIDGE_TOKEN="your-local-secret"
python3 bridge.py
```

服务只绑定 `127.0.0.1:18790`（代码层面禁止绑定非回环地址）。

### 第 2 步：在 Chrome 加载本地扩展

1. Chrome 打开 `chrome://extensions/`
2. 打开右上角「开发者模式（Developer mode）」
3. 点击「加载已解压的扩展程序（Load unpacked）」，选择本仓库里的 `extension/` 目录
4. 在 Chrome 中打开并登录 `https://flow.google.com/`，进入任意一个项目页
5. 点击扩展图标确认状态显示 **CONNECTED**（如设置了 `FLOW_BRIDGE_TOKEN`，在弹窗填入同一令牌）

### 第 3 步：验证连接与剩余积分（0 消耗）

```bash
python3 flow_cli.py status
```

看到输出当前 Flow 账号、剩余积分和项目素材数，即表示打通成功。

> **Mode B（直连 Chrome CDP，免装扩展）**
> 如果你的 Chrome 已开启本地远程调试（例如 `--remote-debugging-port=9222` 或已生成 `DevToolsActivePort`），可直接运行：
> ```bash
> python3 flow_cli.py --backend cdp --cdp-port 9222 status
> ```
> 如果你已有兼容 `/health` + `/agent/call` 协议的本地浏览器桥接服务，也可直接传 `--bridge-url http://127.0.0.1:<port>` 复用。

---

## 常用命令示例

### 1. 生成 4K 原图（Nano Banana 2.1，Ultra 账号 0 积分）

```bash
python3 flow_cli.py image \
  --prompt "Cinematic night photo of a narrow Kyoto alley in light spring rain, warm teahouse glow, 35mm film" \
  --model nano-banana-2.1 --aspect 16:9 --upscale 4k \
  --out ./out/kyoto-4k.jpg
```

支持传入本地参考图（Ingredients，建议压缩到 2 MB 以内 JPEG）：

```bash
python3 flow_cli.py image \
  --prompt "Same ceramic teacup on a sunny cedar balcony" \
  --ref ./out/kyoto-4k.jpg --aspect 16:9 --upscale 4k \
  --out ./out/kyoto-morning.jpg
```

### 2. 生成 720p 试片（8 秒仅 8 积分，0 积分免费超分 720p）

```bash
python3 flow_cli.py video \
  --prompt "Slow dolly-in along a rain-soaked Kyoto alley at dusk, gentle rain falling, soft ambient rain sound" \
  --model omni-1.2-flash --aspect 16:9 --resolution 360p --duration 8 \
  --upscale 720p-upscaled \
  --out ./out/kyoto-720p.mp4
```

### 3. 生成真 1080p 精出成片（8 秒 24 积分 + 0 积分免费超分 1080p）

```bash
python3 flow_cli.py video \
  --prompt "Macro shot of a golden skeleton mechanical watch ticking slowly on dark basalt stone, crisp ticking audio" \
  --model omni-1.2-flash --aspect 9:16 --resolution 720p --duration 8 \
  --upscale 1080p \
  --out ./out/watch-1080p.mp4
```

### 4. 先离线预估 / 网页预演再动手（防误扣积分）

```bash
# 离线估算积分（不连 Chrome）
python3 flow_cli.py estimate --type video --resolution 720p --duration 8 --upscale 1080p

# 填好参数和提示词但不点生成，直接读页面实时扣分提示
python3 flow_cli.py video --prompt "Ocean waves at sunrise" --resolution 720p --duration 8 --dry-run
```

### 5. 批量任务清单（支持 JSON / JSONL 与断点续跑）

```bash
python3 flow_cli.py batch --manifest ./manifest.example.json --report ./out/report.json
```

已存在且大于 1 KB 的输出文件会自动跳过，中途网络中断直接重跑即可续传（加 `--force` 强制重跑）。

---

## 2026 实测积分与超分速查表

| 任务类型 | 模型 | 参数 | 实测消耗 | 实测超分菜单 |
| :--- | :--- | :--- | :--- | :--- |
| 4K 图片 | Nano Banana 2.1 | `--upscale 4k` | Ultra 档 **0 积分** | 1K / 2K / 4K 均 0 积分 |
| 720p 试片 | Omni 1.2 Flash | `--resolution 360p --duration 8` | **8 积分**（1 积分/秒） | 0 积分免费升 `720p-upscaled` |
| 1080p 成片 | Omni 1.2 Flash | `--resolution 720p --duration 8` | **24 积分**（3 积分/秒） | 0 积分免费升 `1080p` |
| 4K 成片 | Omni 1.2 Flash | `--resolution 720p --duration 8` | **24 + 50 积分** | Ultra 可加 50 积分升 `4k` |
| 11~15 秒延长 | Omni 1.2 Flash | `--duration 15` | 超出 10 秒部分单价 **2×** | 建议拆成 8~10 秒镜头 |

> **CLI 内置防呆校验**：如果误传 `--resolution 360p --upscale 1080p`，`flow_cli.py` 会在调用浏览器前直接报错提示（360p 菜单仅提供 `720p-upscaled`，想出 1080p 需选 `--resolution 720p`）。

---

## 接入 AI Agent（Antigravity / Cursor / Claude Code）

仓库内置了即插即用的 Skill 文件 [`skills/google-flow-cli/SKILL.md`](skills/google-flow-cli/SKILL.md)、[`AGENTS.md`](AGENTS.md) 与 **10 套实测去塑料感真人电影级提示词模板**（[`templates/live-action-cinema-pack.json`](templates/live-action-cinema-pack.json)）。

### 内置 10 套真人实拍电影级模板（0 积分首帧锁真人 → 8 积分动态 → 0 积分升清）

![8 Live-Action Cinema Keyframes generated at 0 credits](docs/live-action-showcase.jpg)

所有模板均已通过 **Nano Banana 2.1（0 积分出首帧，先确认皮肤纹理与自然电影光影不塑料）→ Omni 1.2 Flash 360p 8s（每条 8 积分）→ 免费 720p 升清（0 积分）** 实跑验证，包含：

| # | 模板文件 | 题材方向 | 适用创作者场景 |
| :--- | :--- | :--- | :--- |
| 01 | [`templates/01_noir_rain_man.json`](templates/01_noir_rain_man.json) | 港风悬疑雨夜 | 都市悬疑 / 电影感短剧开场 |
| 02 | [`templates/02_cafe_rain_woman.json`](templates/02_cafe_rain_woman.json) | 雨窗情绪胶片 | 情绪号 / 书单 / 文艺感日常 |
| 03 | [`templates/03_paris_silk_fashion.json`](templates/03_paris_silk_fashion.json) | 巴黎金光高奢街拍 | 服装电商 / Lookbook 种草 |
| 04 | [`templates/04_wuxia_bamboo_mist.json`](templates/04_wuxia_bamboo_mist.json) | 晨雾竹林新中式国风 | 国风 / 武侠实拍（零网红磨皮） |
| 05 | [`templates/05_artisan_barista_craft.json`](templates/05_artisan_barista_craft.json) | 暗调斜光拉花咖啡师 | 餐饮 / 实体店品牌纪录片 |
| 06 | [`templates/06_sunrise_runner_tvc.json`](templates/06_sunrise_runner_tvc.json) | 天台晨光汗水跑者 | 运动大牌 / 能量感商拍广告 |
| 07 | [`templates/07_michelin_chef_fire.json`](templates/07_michelin_chef_fire.json) | 米其林明火炙烤主厨 | 深夜厨房 / 美食探店大片 |
| 08 | [`templates/08_luxury_car_dusk.json`](templates/08_luxury_car_dusk.json) | 黄昏跨海豪车驾控 | 汽车 / 男装 / 高端生活方式 |
| 09 | [`templates/09_luxury_macro_perfume.json`](templates/09_luxury_macro_perfume.json) | 暗调琥珀香水微距 | 香氛 / 腕表大牌微距带货 |
| 10 | [`templates/10_flower_glow_cinema.json`](templates/10_flower_glow_cinema.json) | 暗林逆光发光花海 | 治愈系光影美学大片 |

将 `skills/google-flow-cli/` 复制到你的工具技能目录（如 `.agents/skills/` 或 `.claude/skills/`），即可直接用自然语言让 Agent 调 Flow 干活：

> *"先用 google-flow-cli 查一下我剩下的 Flow 积分，然后套用 `templates/01_noir_rain_man.json` 先 0 积分生成真人首帧，确认无塑料感后再跑 8 秒 360p 并免费升 720p 放到 ./out/ 目录。"*

---

## 权限与安全设计

- **最小权限原则**：`extension/manifest.json` 的 `host_permissions` 仅声明 `https://flow.google.com/*`、`http://127.0.0.1/*`、`http://localhost/*`，拒绝操作任何其他标签页。
- **仅回环监听**：`bridge.py` 强制拒绝非 `127.0.0.1` / `localhost` / `::1` 地址绑定，并支持通过 `FLOW_BRIDGE_TOKEN` 启用令牌鉴权。
- **不存敏感信息**：不读取 `chrome.cookies`，不在磁盘落盘密码、Token 或账号凭证。

## 运行测试

```bash
python3 -m unittest test_flow_cli.py -v
```

## License

[MIT](LICENSE)
