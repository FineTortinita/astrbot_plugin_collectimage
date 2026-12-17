# AstrBot 图片收集与智能归档插件 (`astrbot_plugin_collectimage`)

一款专为 [AstrBot](https://github.com/astrbotdevs/astrbot) 设计的群聊二次元插画/动漫图片自动化收集、智能筛选、角色识别与结构化归档管理插件。支持 **JEV (System One) + 视觉大模型 (VLM)** 筛选与特征标注、**AnimeTrace API** 角色识别（含 429 指数退避重试与实时限流统计看板）、**Bangumi Archive 自动跟随更新与中日文新字体/简繁双向匹配**、**大模型函数调用（Function Calling）**，并内置现代化的 **WebUI 审片与监控工作台**。

---

## ✨ 核心特性

### 1. 自动化收集与多级智能过滤
- **白名单群聊监听**：实时监听指定群聊中的图片与合并转发消息，无需手动触发指令。
- **表情包与小图拦截**：精准过滤 NapCat / Go-CQHTTP 等适配器发送的表情包（Stickers），并自动跳过低于最小宽高阈值（默认 `600×600px`）的图片。
- **JEV (Experiential Labs System One) + VLM 筛选**：
  - 支持接入 `jev-latest` 模型根据 `noul` 概率阈值快速判定图片是否为有效绘画素材；未配置或接口异常时自动平滑回退至 VLM 筛选。
  - 只保留动漫插画、CG、游戏立绘等有效绘画作品，过滤三次元照片、截图、二维码、聊天记录等无效图片；无效图片不落盘。
- **安全边界与双分辨率感知哈希去重**：内置公网 IP 校验、流式下载体积上限、最大像素防解压炸弹保护及 **MD5 精确去重 + 8×8/16×16 双分辨率 dHash 近重复去重**（支持配置重复图片随机回复）。

### 2. AnimeTrace 角色识别与限流遥测
- **AnimeTrace 单轨精准识别**：角色与所属作品识别统一由 AnimeTrace API 完成（不再使用视觉大模型猜测角色），并根据置信度（`not_confident`）自动标记“已确认 / 待校对”状态及 AI 疑似标识。
- **429 指数退避与熔断保护**：
  - 统一识别 HTTP `429`（支持数值秒与 HTTP-Date 格式 `Retry-After`）、业务繁忙提示及 `box_id=error` 软限流伪结果框，自动执行带随机抖动的指数退避重试。
  - 持续限流耗尽重试时自动进入可配置熔断冷却期（不阻塞收图入库，后续可在 WebUI 一键筛选“待识别角色”批量补识别或手动解除冷却）。
- **持久化限流统计与 24h 分时监控**：SQLite 持久化累计请求、命中率、HTTP 429、软限流、退避恢复、熔断跳过次数及近 24 小时分时柱状图，在 WebUI 顶栏与统计看板实时展示。
- **7 维特征标签与描述生成**：利用视觉大模型单次结构化提取一句话画面描述与 7 大维度特征标签（`gender` / `hair` / `eyes` / `clothes` / `pose` / `style` / `expression`）。

### 3. Bangumi Archive 自动同步、CJK 匹配与函数调用
- **跟随 Bangumi Archive 自动更新**：
  - 自动检查 [bangumi/Archive](https://github.com/bangumi/Archive) 最新归档版本（`latest.json`），利用 **HTTP Range 流式解压**仅按需拉取并逐行解析 `character.jsonlines` 与 `subject.jsonlines`（无需落盘近 500MB 完整压缩包，内存增量峰值约 12 MiB；代理不支持 Range 时自动回退整包流式校验下载）。
  - 精准解析 `infobox` 别名块（过滤 `引用来源` 等无关字段），采用临时表原子切换更新 `bangumi` 来源记录，**永久保留用户手动维护的别名（`manual`）**。
- **AnimeTrace ↔ Bangumi 深度 CJK 规范化匹配**：
  - 内置 3,445 字 **日文新字体（`JPShinjitai`）+ 繁体中文 → 简体中文** 零依赖折叠表（如 `豊川祥子⇄丰川祥子`、`樋口円香⇄樋口圆香`、`神尾観铃⇄神尾観鈴⇄神尾观铃`）。
  - 自动消除中日韩姓名空格、中点/等号/波浪号分隔符差异，提取 `【...】` 角色修饰前缀与作品副标题变体，结合双向等价簇展开与短 ASCII 名（如角色 `W`）精确实体匹配。
- **AstrBot 函数调用（Function Calling）**：
  - 内置 `@filter.llm_tool` 工具 `search_moe_images`（按角色/作品/Bangumi 别名/标签检索并直接向会话发送图片）与 `resolve_character_alias`（查询标准名、别名簇与馆藏数量）。

### 4. 高性能数据库与现代化 WebUI 工作台
- **SQLite WAL 倒排实体索引架构**：通过 `image_terms` 倒排实体索引与 `character_aliases` 双向规范键索引，彻底消除 30 万+别名全表扫描与 `ORDER BY RANDOM()` 全表排序，毫秒级响应检索与分页；内置受管连接复用与缩略图缓存 LRU 淘汰 + `ETag/304` 协商缓存。
- **5 大工作域 WebUI（零外部 CDN 依赖）**：
  - **图片管理**：亮/暗双模式毛玻璃卡片、角色与作品分层胶囊、AI 疑似标记、待识别角色筛选、Bangumi 别名命中提示条、常驻检片槽、键盘审片流（`←`/`→`/`J`/`K` 切图、`Space` 确认、`Z` 灯箱、`Ctrl+S` 保存、`?` 快捷键帮助）及支持滚轮缩放平移的大图灯箱。
  - **数据统计与限流**：顶栏常驻 AnimeTrace 状态胶囊（冷却逐秒倒计时）、12 项限流指标与自绘 24 小时 SVG 分时图、GitHub 贡献日历热力图、Top 10 角色/作品榜、可视化感知哈希去重预览与一键清理。
  - **别名与归档**：Bangumi Archive 在线检查与流式同步进度中心、内置“名称匹配测试器”、来源筛选（Bangumi / 手动）与页码快跳。
  - **插件配置 & 实时日志**：中文友好配置标题 + 搜索过滤 + 未保存变更提示；实时日志支持级别过滤、关键词高亮与暂停滚动。

---

## 🚀 安装方法

1. 进入 AstrBot 插件目录 `data/plugins/`，克隆本仓库：
   ```bash
   git clone https://github.com/FineTortinita/astrbot_plugin_collectimage.git
   ```
2. 重启 AstrBot 或在管理后台重载插件，插件会自动在 `data/plugin_data/astrbot_plugin_collectimage/` 下初始化 SQLite 数据库、迁移并构建倒排索引、图片存储目录及缩略图缓存目录。
3. 在 AstrBot 插件配置页（或 `data/config/astrbot_plugin_collectimage_config.json`）中填写 `allowed_groups` 白名单群号；如需开启 WebUI，请先设置至少 8 位的非默认密码 `webui_password` 并将 `webui_enabled` 设为 `true`。

---

## ⚙️ 配置项说明

所有配置项均可在 AstrBot 后台或插件自带的 **WebUI -> 插件配置** 页面按分类在线搜索与修改（参考 [`_conf_schema.json`](_conf_schema.json) 与 [`config.json.example`](config.json.example)）：

### 1. 群聊收图与去重
| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `allowed_groups` | `list` | `[]` | 允许收集图片的群号白名单列表；为空时不处理任何群消息。 |
| `min_image_width` | `int` | `600` | 自动收集允许入库的最小图片宽度（像素）。 |
| `min_image_height` | `int` | `600` | 自动收集允许入库的最小图片高度（像素）。 |
| `enable_phash_dedup` | `bool` | `true` | 启用感知哈希（dHash）近重复去重。关闭后仅做 MD5 精确去重。 |
| `phash_threshold` | `int` | `24` | 感知哈希相似度阈值（汉明距离，`0–128`，越大越宽松）。推荐 `20–28`。 |
| `duplicate_reply_probability` | `int` | `0` | 群聊发送已收录重复图片时的回复触发概率（`0–100`）。 |
| `duplicate_reply_messages` | `list` | `["这张图已经收录过了~", ...]` | 重复图片随机回复文案列表。 |

### 2. AI 视觉、筛选与工具调用
| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `enable_llm_filter` | `bool` | `true` | 启用视觉筛选（同时作为插件自动收图总开关）。 |
| `enable_llm_content` | `bool` | `true` | 启用图片内容识别（VLM 生成 7 维标签与描述；角色识别固定仅使用 AnimeTrace）。 |
| `enable_llm_tools` | `bool` | `true` | 启用大模型函数调用工具（`search_moe_images` / `resolve_character_alias`）。 |
| `llm_provider_id` | `string` | `""` | 指定视觉模型 Provider ID；留空则自动使用默认可用视觉模型。 |
| `filter_prompt` | `string` | *(内置提示词)* | VLM 判断图片是否为有效绘画素材的提示词。 |
| `jev_filter_enabled` | `bool` | `false` | 启用 JEV (Experiential Labs System One) 图片有效/无效判定。 |
| `jev_filter_api_key` | `string` | `""` | Experiential Labs API Key（以 `xpl_` 开头）。 |
| `jev_filter_api_base` | `string` | `"https://api.experientiallabs.ai/v1"` | JEV API Base URL。 |
| `jev_filter_model` | `string` | `"jev-latest"` | JEV 判定使用的模型名称。 |
| `jev_filter_threshold` | `int` | `50` | JEV 有效判定阈值（百分比 `1–99`）。 |

### 3. AnimeTrace 角色识别与限流退避
| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `anime_trace_delay` | `int` | `3` | AnimeTrace 两次请求间的最小全局间隔（秒），推荐 `3–6`。 |
| `anime_trace_max_retries` | `int` | `3` | HTTP 429 / 错误框软限流 / 超时 / 5xx 时的最大指数退避重试次数（`0–8`）。 |
| `anime_trace_cooldown` | `int` | `120` | 重试耗尽仍持续限流时的熔断冷却时长（秒），设为 `0` 关闭熔断。 |
| `anime_trace_timeout` | `int` | `30` | 单次 AnimeTrace 请求超时时间（秒）。 |

### 4. Bangumi 归档与别名同步
| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `bangumi_sync_enabled` | `bool` | `true` | 启用后台定期跟随 Bangumi Archive 自动更新角色与作品别名。 |
| `bangumi_sync_interval_hours` | `int` | `168` | 自动检查归档更新周期（小时，默认 7 天）。 |
| `bangumi_archive_meta_url` | `string` | `"https://raw.githubusercontent.com/bangumi/Archive/master/aux/latest.json"` | Bangumi Archive 最新元数据地址（可替换为加速镜像地址）。 |

### 5. 压缩、缓存与 WebUI 安全
| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `max_file_size_mb` | `int` | `2` | 触发请求前等比压缩的文件体积阈值（MB）。 |
| `max_download_size_mb` | `int` | `10` | 自动收集与 WebUI 上传允许的最大单图体积（MB）。 |
| `max_image_pixels` | `int` | `40000000` | 允许处理的最大图片像素总数（防解压炸弹）。 |
| `max_image_dimension` | `int` | `2000` | 压缩后的最大边长（像素）。 |
| `jpeg_quality` | `int` | `85` | 图片压缩 JPEG 质量（`1–100`）。 |
| `thumbnail_size` | `int` | `300` | WebUI 缩略图最大边长（像素）。 |
| `thumbnail_cache_size` | `int` | `500` | 缩略图磁盘缓存数量上限（超出自动按 LRU 淘汰）。 |
| `max_api_images` | `int` | `50` | API 单次分页返回的最大图片数量。 |
| `webui_enabled` | `bool` | `false` | 是否启用 WebUI 管理界面。 |
| `webui_host` | `string` | `"127.0.0.1"` | WebUI 监听地址。 |
| `webui_port` | `int` | `9192` | WebUI 监听端口。 |
| `webui_password` | `string` | `""` | WebUI 登录密码（启用前必须设置至少 8 位非默认密码）。 |
| `cors_origins` | `list` | `[]` | 允许跨域访问的 Origin 列表，留空仅允许同源请求。 |

---

## 💬 聊天交互指令与函数调用

| 方式 | 指令 / 工具名 | 说明 | 示例 |
| :--- | :--- | :--- | :--- |
| 指令 | `/moe <关键词>` | 按角色、作品、Bangumi 别名、标签或描述检索并随机返回 1 张 | `/moe 丰川祥子` |
| 指令 | `/moe <关键词> <数量>` | 检索并随机返回指定数量图片（单次最多 `10` 张，支持含空格关键词） | `/moe Summer Pockets 3` |
| 指令 | `/moe stats` | 查看图库收录总数统计 | `/moe stats` |
| 指令 | `/moe delete`（引用图片） | **仅管理员**。按 MD5 / 严格感知哈希或 `#编号` 删除被引用图片 | 引用图片发送 `/moe delete` |
| 指令 | `/moe delete <编号...>` | **仅管理员**。按图库编号批量删除图片记录与文件（单次最多 `10` 张） | `/moe delete 12 34` |
| LLM Tool | `search_moe_images` | 对话中由大模型自动按角色/作品/别名/标签检索并发送图库图片 | “帮我找两张后藤一里的插画” |
| LLM Tool | `resolve_character_alias` | 对话中解析角色/作品 Bangumi 标准名、全部别名与馆藏命中数 | “图库里收录了多少张神尾观铃？” |

---

## 📁 项目结构

```text
astrbot_plugin_collectimage/
├── main.py                 # 插件入口：收图队列、JEV/VLM 筛选、AnimeTrace 单轨识别与指令/LLM 工具
├── database.py             # SQLite WAL 存储层：image_terms 倒排索引、双向别名簇检索与统计聚合
├── cjk_normalizer.py       # 零依赖日文新字体+繁简折叠与角色/作品多变体规范化引擎
├── bangumi_sync.py         # Bangumi Archive HTTP Range 流式解压、Infobox 解析与原子同步服务
├── animetrace_stats.py     # AnimeTrace 请求延迟、429/软限流计数与 24h 分时遥测模块
├── web_server.py           # aiohttp WebUI 后端：签名鉴权、REST API、流式上传与 ETag 缩略图缓存
├── web/                    # WebUI 静态前端资源（零外部 CDN）
│   ├── index.html          # 5 大工作域审片与监控工作台页面
│   ├── app.js              # 前端交互逻辑（限流分时图、Bangumi 同步中心、匹配测试器、键盘灯箱流）
│   ├── software.css        # 亮/暗双模式毛玻璃与响应式视觉系统
│   └── fonts/              # 自托管字体与 SIL OFL 许可证
├── tags_library.json       # 结构化 7 维动漫特征标签库
├── _conf_schema.json       # AstrBot 插件配置 Schema 定义
├── config.json.example     # 配置文件示例
├── metadata.yaml           # AstrBot 插件元数据
└── tests/                  # 单元测试套件（安全边界、感知哈希、退避遥测、Bangumi 同步与 CJK 检索）
```

---

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源。
