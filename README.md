# TailSendBox

**零第三方依赖、纯 Python 标准库实现的 Tailscale 文件与剪贴板中转站。**  
在你的私有 Tailnet 内，把电脑文件通过 **LocalSend v2.1 直传**、**Taildrop 投递** 或 **HTTP Range 断点续传** 安全送达手机/平板；同时也支持手机流式上传大文件、拉取 Taildrop 收件箱，以及跨设备共享剪贴板文本。

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](#快速开始)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

## 核心特性

- **全新 v3.2 现代 Web UI**：
  - **双栏 Bento 排布与滑动胶囊导航**：桌面端发送页采用双栏布局（左侧设备舞台与拖拽上传，右侧实时传输动态与快捷剪贴板），顶栏支持滑动胶囊指示器与平滑视图切换；手机端自动切回单栏布局与底部原生风格导航栏；
  - **光效、流光与交互升级**：内置极光氛围底纹、毛玻璃高光描边与桌面端鼠标跟随柔光；拖拽上传区、传输中设备与主按钮支持动态环绕流光与扫光反馈，设备舞台配备旋转雷达扫描光束与磁吸吸附动效；
  - **高效传输闭环与快捷体验**：待传区自动生成图片本地缩略图与文件类型徽章，支持一键清空；上传过程实时显示传输速率（MB/s）、预估剩余时间与设备环形进度联动，完成后触发轻量庆祝反馈；支持数字键 `1–4` 切页、`/` 聚焦检索与 `Esc` 关闭弹窗，并完整遵循系统减少动态效果偏好；
  - **Q 版助手状态伴侣 + 轻音效 + 动态标签页反馈**：页面角落内置原创 Q 版美少女小助手（实时播报上传进度、新文件待下载、完成欢呼与失败安抚，支持一键收起）、三层堆叠轻提示、默认静音的 Web Audio 合成轻音效、标签页标题计数与动态状态 Favicon；
  - **中 / 英双语实时切换**（跟随系统 / 中文 / English）与 **深 / 浅色主题**，切换不刷新页面、不丢待传队列；
  - **默认零门槛直连**：个人私有 Tailnet 内默认无需输入口令打开即用（多人共享 Tailnet 时仍可在 `config.json` 按需开启可选 `auth_token` + HttpOnly 会话）。
- **零依赖开箱即用**：仅依赖 Python 3.10+ 标准库与系统 `tailscale` CLI，无需 Node.js、Docker 或第三方 pip 包。
- **任意两设备互传 + 1 对多扇出（PC↔PC / PC↔手机 / 手机↔手机）**：
  - 任意设备打开 Web UI 即可勾选其余全部或部分设备一次上传，Hub 单份流式落盘 + 引用计数安全回收（删除单个目标不误删其他目标共享文件），后台并发扇出推送，同时每个接收设备拥有专属「发给我的文件」（`/api/incoming`）按 Tailscale 节点身份隔离展示；
  - **PC↔PC 直连发现与防环中继**：多台电脑均运行 TailSendBox 时自动通过 `/api/node` 发现对端并直推 `/api/peer/recv`，内置 `origin`/`hop` 防环与 `msg_id` 幂等去重；
  - CLI 支持多目标与排除：`tailsend send file.pdf --to phoneA,phoneB --now` 或 `--to all --exclude phoneB`。
- **三通道智能投递**：
  - **LocalSend Protocol v2.1 直传**：自动探测目标设备 `:53317`（HTTPS/HTTP），支持文件与纯文本直推。
  - **Taildrop 双向收发**：支持 `tailscale file cp` 投递与 `tailscale file get` 一键拉取收件箱。
  - **RFC 7233 HTTP Range 断点续传**：弱网和大文件可直接通过手机浏览器或下载器稳定续传。
- **远程设备文件检索**：在 `config.json` 配置 `search_roots` 授权目录后，手机端可直接按多关键词/后缀/排序检索电脑文件，并一键 Range 下载、在线预览或加入推送队列（默认仅暴露 `outbox`/`upload`，自动拦截符号链接与路径穿越）。
- **二维码扫码与安全在线预览**：内置零依赖 SVG 二维码（`/api/qr`）方便手机扫码直连或单文件扫码下载；支持图片、PDF、音视频、纯文本安全内联预览（HTML/SVG 强制附件下载防止 XSS）。
- **低内存流式上传 + 拖拽/粘贴截图**：Web UI 支持拖放与全局 `Ctrl+V` 粘贴截图入待传区，256 KB 分块流式写 `.part` 原子落盘，实时显示进度与速率；收件箱支持单删与一键打包 ZIP 下载。
- **共享剪贴板 / 文本快传**：在 Web UI 或 CLI 一键保存/复制链接与文本片段，支持直接推送到手机 LocalSend。
- **目录自动打包（`--zip`）**：命令行发送整个目录或多个文件时可一键打包为单个 `.zip` 投递。
- **目录监听与离线自动续推**：基于 SQLite WAL 持久化队列，设备重新上线后自动重置退避并续推，异常退出重启后自动恢复中断任务。
- **默认私有、安全可控**：仅监听 Tailscale IPv4 与 `127.0.0.1`，严格限制客户端 IP 白名单（`100.64.0.0/10`、`127.0.0.0/8`、`::1`），可选开启 `auth_token` 口令保护。

## 架构概览

```text
                  Tailscale 私有网络 (100.64.0.0/10)
   ┌───────────────────────────┐             ┌────────────────────────┐
   │ PC / Server (TailSendBox) │             │ 手机 / 平板 / 另一台设备 │
   │                           │  LocalSend  │                        │
   │  outbox/ · 目录监听        │ ──────────► │  LocalSend :53317      │
   │      ↓                    │  Taildrop   │  Taildrop 收件箱        │
   │  QueueDB (SQLite WAL)     │ ◄─────────► │                        │
   │      ↓                    │  HTTP :53318│  浏览器 / 下载器        │
   │  HTTP Server + Web UI     │ ◄─────────► │  断点续传 / 上传 / 剪贴板 │
   └───────────────────────────┘             └────────────────────────┘
```

## 快速开始

### 1. 环境要求

- Python `3.10+`
- 已安装并登录同一 Tailnet 的 [Tailscale](https://tailscale.com/)
- （可选）手机端安装 [LocalSend](https://localsend.org/) 并开启后台监听（默认端口 `53317`）

### 2. 配置

复制示例配置为 `config.json`（已加入 `.gitignore`，提交前仍需检查暂存内容和历史记录）：

```bash
cp config.example.json config.json
```

常用配置项说明：

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `port` | `53318` | HTTP Web UI 与 API 监听端口 |
| `localsend_port` | `53317` | 目标设备 LocalSend 监听端口 |
| `sender_alias` | `TailSendBox-<host>` | LocalSend 发送方显示名称 |
| `default_mode` | `auto` | 默认投递模式：`auto` / `localsend` / `taildrop` / `web` |
| `prefer_localsend` | `true` | `auto` 模式下是否优先 LocalSend |
| `fallback_taildrop` | `true` | LocalSend 不可达时是否自动回退 Taildrop |
| `max_attempts` | `5` | 自动推送最大重试次数 |
| `auth_token` | `""` | 可选访问口令（多人共享 Tailnet 时建议设置） |
| `max_upload_mb` | `2048` | 单文件上传大小上限（MB） |
| `outbox_dir` / `upload_dir` | 项目内 `outbox/`、`upload/` | 发件箱与收件箱目录（留空则使用默认路径） |
| `search_roots` | `[]` | 远程文件检索授权目录（留空则仅索引 `outbox` 与 `upload`） |
| `devices` | `[]` | 指定目标设备列表；留空则自动发现 Tailnet 在线设备 |

可通过环境变量 `TAILSENDBOX_HOME` 指定配置与数据根目录。

### 共享范围与隐私

能访问服务并通过口令检查的客户端共享队列、剪贴板、收件箱和设备信息。默认口令为空，请限制 Tailnet 访问权限并设置独立口令。避免在网址中携带口令，浏览器历史和代理可能记录完整网址。

手机浏览器打开首页后输入口令解锁。登录会话使用 HttpOnly Cookie，最长有效 8 小时，服务重启后需要重新登录。仅在可信设备使用，使用完可清除该站点数据。API 客户端使用 `Authorization: Bearer <口令>` 或 `X-Auth-Token`，网址参数和旧版口令 Cookie 已停用。请勿把服务通过公网代理转发。

只授权专用共享目录，使用不含个人信息的目录别名。搜索过滤无法识别所有敏感文件。修改配置后重启服务，搜索入队的文件在下载或推送前会重新检查目录授权。通过 CLI 或发件箱单独共享的任务仍可访问，撤销搜索目录不会清除已有队列元数据或已传出的副本。

### 3. 启动服务

**跨平台（Linux / macOS / Windows）：**

```bash
python tailsend.py serve
```

**Windows 快捷脚本：**

- `start-console.cmd` — 前台控制台运行（方便查看日志）
- `start-daemon.vbs` — 无窗口静默后台运行
- `install-autostart.ps1` — 在 Windows 启动目录创建开机自启快捷方式

启动后控制台会打印你的 Tailscale 访问地址，例如 `http://100.x.y.z:53318`，在手机浏览器直接打开即可使用。

## CLI 命令参考

```bash
# 发送单个或多个文件
python tailsend.py send path/to/file.pdf

# 发送整个目录并自动打包为单个 zip，立即推送
python tailsend.py send path/to/folder --zip --now

# 复制文件到 outbox 并指定模式与来源标签
python tailsend.py send report.pdf --to my-phone --mode auto --source automation --copy --now

# 发送文本到共享剪贴板（加 --push 同时推到 LocalSend）
python tailsend.py text "https://example.com" --push

# 拉取 Taildrop 收件箱文件到 upload_dir
python tailsend.py receive

# 查看 Tailscale 设备、LocalSend 探测与队列状态
python tailsend.py status

# 队列管理
python tailsend.py list --all
python tailsend.py retry <id|all>
python tailsend.py delete <id>
python tailsend.py clear
```

Windows 下可直接用 `tailsend.cmd` 替代 `python tailsend.py`。

## HTTP API 速查

| 方法 | 路径 | 说明 |
|------|------|------|
| `GET` | `/` | 单页 Web UI（深浅主题、拖拽上传、剪贴板、收件箱） |
| `POST` | `/api/login` | 使用请求头口令建立浏览器会话 |
| `GET` | `/api/status` | 本机 Tailscale 状态、设备列表、队列统计 |
| `GET` | `/api/files` | 发送队列任务列表 |
| `GET/HEAD` | `/dl/<id>` | RFC 7233 断点续传下载任务文件 |
| `POST` | `/api/push/<id>` | 立即推送 `{ "channel": "auto|localsend|taildrop" }` |
| `POST` | `/api/mark/<id>` | 状态操作 `{ "action": "delivered|retry|delete" }` |
| `POST` | `/api/clear-done` | 清理已完成任务 `{ "delete_files": false }` |
| `GET` | `/api/incoming` | 列出专门发给当前访问设备的中继/队列文件 |
| `GET` | `/api/node` | 返回本节点最小身份信息（PC↔PC 直连发现） |
| `POST` | `/api/peer/recv?name=` | PC↔PC 直连流式接收（带防环与 `msg_id` 去重） |
| `POST` | `/api/upload?name=&targets=` | 流式上传到本机或 1 对多中继扇出到指定设备 |
| `GET/POST` | `/api/notes` | 列出或新增共享剪贴板文本（可选 `push_device`） |
| `DELETE` | `/api/notes/<id>` | 删除指定剪贴板记录 |
| `GET` | `/api/inbox` | 列出电脑收件箱（`upload_dir`）已接收文件 |
| `GET/HEAD` | `/inbox/<filename>` | 断点续传下载或 `?inline=1` 安全预览收件箱文件 |
| `POST/DELETE` | `/api/inbox/delete/<name>` | 删除收件箱文件 |
| `GET` | `/api/inbox/zip` | 一键打包下载收件箱全部文件 |
| `GET` | `/api/search?q=&root=&ext=&sort=` | 远程检索授权目录文件 |
| `POST` | `/api/search/reindex` | 手动刷新远程检索索引 |
| `GET/HEAD` | `/api/search/dl?root=&path=` | 下载或 `?inline=1` 预览检索命中的文件 |
| `POST` | `/api/search/enqueue` | 将检索命中的文件加入队列并可选推送 |
| `GET` | `/api/qr?text=` | 生成零依赖 SVG 二维码 |
| `POST` | `/api/taildrop/receive` | 触发 `tailscale file get` 拉取 Taildrop 收件箱 |

## 运行测试

```bash
python -m unittest discover -s tests -v
```

## 协议支持

- [LocalSend Protocol v2.1](https://github.com/localsend/localsend) — 局域网/Tailnet 直传协议
- [Tailscale Taildrop](https://tailscale.com/) — Tailnet 节点文件收发能力

## License

[MIT](LICENSE)
