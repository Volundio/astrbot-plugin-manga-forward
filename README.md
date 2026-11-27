<p align="center">
  <img src="./logo.png" width="128" height="128" alt="astrbot-plugin-manga-forward logo" />
</p>

# astrbot-plugin-manga-forward（漫画整话转发）

一款严格遵循 [AstrBot 插件开发规范](https://docs.astrbot.app/dev/star/plugin-new.html) 的漫画整话跨源解析与合并转发插件。通过 `manga` 指令即可按自定义优先级从 **再漫画**、**拷贝漫画**、**Komiic** 检索并下载整话高清图片，经 **OneBot v11 (`aiocqhttp`)** 合并转发（**一张图片一条消息，严格保证漫画页码顺序**）发送给用户，并支持在最后附上单话评论 / 章末吐槽。

---

## ✨ 功能特性

- **多漫画源自由调整优先级**：内置支持 **再漫画 (`zaimanhua`)**、**拷贝漫画 (`copymanga`)**、**Komiic (`komiic`)**，可在 AstrBot WebUI 管理面板自由调整先后顺序与独立开关；高优先级源未收录、缺话或受限时自动平滑降级到下一源。
- **再漫画离线索引检索**：严格通过第三方静态索引站 [`zmh.shadows.de5.net`](https://zmh.shadows.de5.net/?needLogin=only1) 检索具体漫画 ID（支持需登录隐藏漫画与公开漫画，本地 SHA256 分片缓存毫秒级响应，**绝不调用官方搜索接口**）。
- **双源登录态持久化与失效自动重登**：
  - **再漫画**：支持配置账号密码登录（自动保存 Cookie/Token 至插件数据目录，过期或鉴权失效时自动重登刷新，可选开启每日自动签到）或直接配置浏览器 Cookie / Bearer Token。
  - **Komiic**：支持配置邮箱账号密码登录（自动保存会话 Cookie，临近过期优先 `/auth/refresh` 续期、失败自动重登，解除未登录免费读图上限）或直接配置 Cookie。
- **严格保证整话图片顺序**：
  - 有界并发预下载（自动携带各源防盗链 `Referer` / `Cookie` / `Authorization`），按固定页码槽位归并，**一张图片独占一条合并转发节点消息**；
  - 完整还原拷贝漫画 `/chapter2/` 接口 `words` 打乱页序映射，支持 Web 端 AES-128-CBC 解密双栈容灾；
  - 超多页或大体积章节自动按序分批合并转发，发送完成后立即清理本地临时文件，零磁盘残留。
- **单话评论 / 章末吐槽图片渲染**：当推送源为**再漫画**或**拷贝漫画**时，调用 **AstrBot 远程 HTML 渲染服务（`remote` / `astrbot-t2i-service`，默认复用本机已配置的 `remote` 渲染服务，也可在设置中自定义渲染端点与主题）** 按 **20 条一页**渲染为漫纸风格吐槽图片，追加在整话合并转发末尾。
- **全方位防内存溢出（Anti-OOM）与全自动垃圾/缓存清理**：
  - **64KB 流式下载落盘 + 逐批发送即时删图**：正文大图与渲染图全程 64KB 流式写入磁盘，不在内存驻留整图字节；分批合并转发每发完一批立即删除该批图片并释放 Base64 内存引用。
  - **再漫画索引空闲自动卸载**：离线索引在空闲超时（默认 10 分钟）后自动从内存卸载释放 RAM，保留本地分片按需秒级重载。
  - **每分钟自动 GC 巡检与崩溃残留自愈**：启动时自动清扫异常残留，运行期每 60 秒自动回收过期临时目录、`.tmp`/`.part` 碎片、AstrBot 全局截图缓存及超龄/超限索引分片，保障长期稳定运行零泄漏。
- **内置漫画更新订阅与 AstrBot Web-UI 可视化管理**：
  - **免外部依赖原生订阅引擎**：无需额外部署 RSSHub，直接复用内置三源解析、自动续期鉴权与跨源容灾；多群订阅同一部漫画自动合并检查与单次下载分发，首次订阅自动记录最新话基准水位不刷屏历史章节。
  - **整话合并转发主动推送**：检测到新正篇更新（自动过滤单行本卷、特典杂项与试看情报）时，默认发送更新通知并直接将最新整话以 **OneBot v11 合并转发（含 20 条/页章末吐槽卡片）** 推送到订阅群聊或私聊（亦可在设置中切换为仅文字提醒）。
  - **Web-UI 可视化订阅管理页面（Plugin Pages）**：在 AstrBot 管理面板插件卡片点击 **「漫画订阅管理」** 即可查看统计看板、在线选取 QQ 群聊或手动输入号码新增订阅、预检索候选漫画、批量启停/删除、一键测试推送、查看推送历史并重放失败记录。
- **智能指令、前 5 项候选选片、批量连发与简繁互通**：点播（`/manga`）与订阅（`/manga_sub`）仅输入漫画名时自动给出**最靠前的 5 个候选条目**供用户回复序号精确选择（亦支持 `/manga <漫画名>` 免输话数选条目后拉取最新话或回复 `序号 话数`）；支持单话与**批量多话发送**（如 `1-5话`、`1,3,5话`、`1,3-5话`、`最新3话`、`1-3卷`、逐话流式投递即发即清零内存堆积），内置简繁双向归一化、中文数字、小数话、多部/篇章前缀识别与单行本卷/连载话隔离。

---

## 📦 适用平台与环境要求

- **AstrBot 版本**：`>= 4.10.0`
- **支持平台适配器**：一期仅支持 **OneBot v11 (`aiocqhttp`)**（NapCat / Lagrange / LLOneBot 等协议端）

### 安装方式

在 AstrBot 插件市场搜索安装，或手动克隆至 `AstrBot/data/plugins/` 目录：

```bash
cd AstrBot/data/plugins
git clone https://github.com/Volundio/astrbot-plugin-manga-forward
```

随后在 AstrBot WebUI **扩展 → 插件** 页面重载或启用插件，按需配置账号凭据与漫画源优先级即可。

---

## 📖 指令用法

通过 `manga` 关键字触发（若 AstrBot 系统唤醒词为 `/`，则使用 `/manga`）：

```text
/manga <漫画名> <第几话>
```

### 常用示例

| 指令示例 | 说明 |
| --- | --- |
| `/manga 电锯人 第1话` | 按配置的源优先级检索《电锯人》第 1 话并整话合并转发 |
| `/manga 电锯人 1-5话` | **区间批量发送**：按序逐话解析并合并转发第 1～5 话（含区间内 `12.5话` 等附篇） |
| `/manga 电锯人 1,3,5话` | **列表/混合批量发送**：支持逗号/顿号多话或混合区间（如 `1,3-5话`） |
| `/manga 黑暗集会 最新3话` | **最近 N 话批量发送**：按时间正序连续发送最新 3 话（支持 `最新N话` / `最近N话`） |
| `/manga 葬送的芙莉莲 120` | 支持直接输入纯数字话数或中文数字（如 `第一百二十话`） |
| `/manga 电锯人 12.5话` | 支持小数番外/附篇话数精准匹配 |
| `/manga 孤独摇滚 第1卷` | 显式含“卷”时匹配单行本整卷（与“第1话”严格区分） |
| `/manga 药屋少女的呢喃 最新话` | 自动定位并推送当前连载最新一话 |
| `/manga 《电锯人 第二部》 135` | 漫画名含空格时可直接输入或用引号/书名号包裹 |
| `/manga 电锯人 1 -s komiic` | 可选通过 `-s` / `--source`（`再漫画` / `拷贝` / `komiic`）临时指定单次漫画源 |
| `/manga zmh:57069 第1话` | 支持通过 `zmh:<id>`、`copy:<path_word>`、`komiic:<id>` 直达指定漫画 ID |

### 🔔 漫画订阅推送指令与 Web 管理面板

> 群聊中增删/启停/测试订阅默认仅限**群主、群管理员或 Bot 管理员**操作（可在插件设置 `subscription.group_admin_only` 中改为全员可操作；私聊不限）。同时支持在 **AstrBot WebUI → 插件 → 漫画点播 →「漫画订阅管理」** 页面中进行可视化管理。

| 指令（含中文别名） | 说明 |
| --- | --- |
| `/manga_sub <漫画名> [-s 源]`<br>（别名：`/漫画订阅`、`/订阅漫画`） | 在当前群聊或私聊新增订阅，自动对齐当前最新正篇为基准水位（可选 `--mode full\|text` 单独指定推送模式） |
| `/manga_subs`<br>（别名：`/漫画订阅列表`、`/我的漫画订阅`） | 查看当前群聊或私聊已订阅的漫画列表、最新话水位与运行状态 |
| `/manga_unsub <ID \| 漫画名 \| all>`<br>（别名：`/取消漫画订阅`、`/退订漫画`） | 按订阅编号（如 `1`、`1,2`）、漫画名称或 `all` 取消当前会话订阅 |
| `/manga_sub_state <ID> <on\|off>`<br>（别名：`/漫画订阅状态`） | 暂停（`off`）或恢复（`on`）当前会话的指定订阅 |
| `/manga_sub_test <ID>`<br>（别名：`/测试漫画订阅`） | 立即向当前会话测试推送该订阅的当前最新一话 |
| `/manga_sub_check`<br>（别名：`/检查漫画更新`） | 立即手动检查当前会话所有启用订阅是否有新章节更新 |

---

## ⚙️ 插件配置说明

所有配置均可在 AstrBot WebUI 插件管理面板可视化调整，持久化数据统一存放在 `data/plugin_data/astrbot_plugin_manga_forward/`：

- **`source_priority`**：漫画源先后优先级列表（默认 `["zaimanhua", "copymanga", "komiic"]`）。
- **`zaimanhua`（再漫画配置）**：
  - `enabled`：是否启用再漫画源。
  - `search_site_url`：第三方静态索引站点地址（默认 `https://zmh.shadows.de5.net/?needLogin=only1`）。
  - `need_login_filter`：索引筛选范围（`any` 全部漫画、`only1` 仅需登录隐藏漫画、`only0` 仅公开漫画）。
  - `username` / `password`：再漫画账号与密码（自动登录保存 Cookie/Token，失效后自动重登刷新）。
  - `cookie` / `prefer_cookie`：直接配置再漫画 Cookie 或 Bearer Token。
  - `auto_sign_in`：登录态有效时每日自动执行一次再漫画签到。
- **`copymanga`（拷贝漫画配置）**：
  - `enabled`、`api_domain`、`web_domain`、`image_resolution`（`800` / `1200` / `1500`）、可选 `token`。
- **`komiic`（Komiic 配置）**：
  - `enabled`、`base_url`、`username`（邮箱） / `password`、`cookie`、`prefer_cookie`。
- **`comments`（单话评论 / 章末吐槽与远程渲染）**：
  - `enable_comments`：推送再漫画或拷贝漫画源时是否在末尾附上章末吐槽（默认开启）。
  - `comments_per_page`：每页章末吐槽图片包含的条数（默认 `20` 条一页）。
  - `max_comments`：最多拉取并渲染的吐槽总条数（默认 `60`）。
  - `t2i_endpoint`：自定义远程 HTML 渲染服务（`astrbot-t2i-service`）地址，留空默认使用本机 AstrBot 已配置好的 `remote` 渲染服务。
  - `theme`：吐槽卡片视觉主题（`paper` 漫纸暖白 / `light` 现代纯白 / `dark` 夜间深色）。
  - `fallback_to_text`：远程渲染不可用时是否自动回退为纯文本节点。
- **`subscription`（漫画订阅与自动更新推送）**：
  - `enabled`：是否开启后台定时检查漫画更新（默认开启）。
  - `check_interval_min`：检查间隔分钟数（默认 `30` 分钟）。
  - `push_mode`：检测到更新时的默认推送模式（默认 `full_chapter` 直接推送整话合并转发含章末吐槽，可选 `text_only` 仅发送文字提醒）。
  - `send_update_notice`：发送整话合并转发前是否附带发送简短更新通知（默认开启）。
  - `group_admin_only`：群聊订阅管理是否仅限群主、群管理员或 Bot 管理员操作（默认开启，可改为全员可操作）。
  - `max_catchup_chapters`：单次连更最大自动补推话数（默认 `0` 表示不限制，可按需设为正整数）。
- **`delivery` & `network`**：合并转发首条概览开关、单批最大页数（`max_pages_per_forward`，默认 `60`，可自由调整）、单批最大体积上限（`max_mb_per_forward`，默认 `28MB`，可自由调整）、单次最大批量发送话数（`max_batch_chapters`，默认 `10` 话，可自由调整）、解析等待提示与自动撤回、HTTP 代理、并发连接数与最大排队任务上限（`max_waiting_tasks`）、单张图片体积上限（`max_single_image_mb`，默认 `18MB`，可自由调整）、单话/单卷累计体积上限（`max_chapter_mb`，默认 `300MB`，可自由调整）、再漫画内存索引空闲卸载时间（`index_idle_unload_min`）及本地缓存最长保留时长（`cache_max_age_hours`）。

---

## 🙏 致谢与参考项目

本插件在接口协议梳理与合并转发设计过程中参考了以下优秀的开源项目与站点，特此致谢：

- [AstrBot 插件开发文档](https://docs.astrbot.app/dev/star/plugin-new.html)
- [再漫画第三方搜索索引站 (`zmh.shadows.de5.net`)](https://zmh.shadows.de5.net/?needLogin=only1)
- [DIYgod/RSSHub — 再漫画路由](https://github.com/DIYgod/RSSHub/blob/master/lib/routes/zaimanhua/comic.ts)、[拷贝漫画路由](https://github.com/DIYgod/RSSHub/blob/master/lib/routes/copymanga/comic.tsx)、[Komiic 路由](https://github.com/DIYgod/RSSHub/blob/master/lib/routes/komiic/comic.ts)
- [keiyoushi/extensions-source — Mihon 再漫画扩展](https://github.com/keiyoushi/extensions-source/tree/main/src/zh/zaimanhua/src/eu/kanade/tachiyomi/extension/zh/zaimanhua) 与 [Komiic 扩展](https://github.com/keiyoushi/extensions-source/tree/main/src/zh/komiic/src/eu/kanade/tachiyomi/extension/zh/komiic)
- [LittleSurvival/copymanga-copy20 — Mihon 拷贝漫画扩展](https://github.com/LittleSurvival/copymanga-copy20)
- [qd-today/templates — 再漫画签到模板](https://github.com/qd-today/templates/blob/master/%E5%86%8D%E6%BC%AB%E7%94%BB.har)
- [FlanChanXwO/astrbot_plugin_rsshub — AstrBot RSSHub 推送插件](https://github.com/FlanChanXwO/astrbot_plugin_rsshub)
