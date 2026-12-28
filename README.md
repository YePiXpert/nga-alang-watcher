# NGA 特定作者高频监控与多渠道推送（默认追踪 `-阿狼-`）

纯 Python 3 标准库（**零第三方依赖**），支持 **Linux VPS 24 小时守护运行 + 手机网页管理后台**，也支持 Windows 桌面图形界面与命令行。默认监控 NGA 帖子 `tid=47288722` 中 `-阿狼-`（UID `150058`）的新发言（所有 `tid`、`author_id` 均可自由修改）。

## 核心特性

- **交易时段高频 + 连发爆发跟盯**：A 股交易时段（周一至周五 `09:15–11:35`、`12:55–15:30`）默认 `18–28s` 轮询；捕获新发言后 3 分钟内自动切入 `10–15s` 爆发跟盯；非交易时段与周末自动降频至 `5–10 分钟`（不漏周末复盘）。
- **卡审乱序不漏帖 & 原楼编辑检测**：通过 `baseline_pid + seen_pids` 杜绝 NGA 审核延迟放行导致的漏帖；记录最近发言内容指纹，原楼二次补充编辑自动补推 `[补充编辑]`。
- **Bark + Server酱·Max 双强推送**：
  - **Bark**：命中重点操作词（如 `加仓/减仓/清仓/止损/二买/170/半导体/放量/跳水`）自动走 `timeSensitive` 穿透专注模式，支持自定义重点铃声；自动提取 `img.nga.cn` 图片直链在锁屏通知直接看图。
  - **Server酱·Max / SC3 / Turbo 全兼容**：自动识别 **Server酱·Max（`scx-<uid>-<token>`，走官方专属域名 `/v1/send` + Bearer 鉴权）**、**Server酱³（`sctp...`）** 与 **Server酱·Turbo（`SCT...`）**，Markdown 排版并内嵌原帖图片。
  - 同时兼容飞书、钉钉、企业微信、PushPlus 与 Windows 桌面弹窗。
- **盘面发言附带实时行情**：推送 `[盘面]` 发言时自动附带一行 `科创50 / 588170 / 两市成交额`（代码可自定义，超快不阻塞主流程）。
- **箱体、止损、止盈跟着行情算**：网页「盘面 → 关键价位」里的线不用自己填。箱体是最近 5 个走完的交易日的最高和最低，止损线在箱体下沿再往下 3%，每天收盘后重算（盘中跟着跑的话，价格跌多少它就让多少，永远跌不破）；上证防线是 20 日线，止盈线是 5 日线（赚着的时候才有），和当天最高往下 3%、当天最低往上 3% 一起跟着现价动。
  - 下面有一张表：最近 13 个交易日里哪天买的、止损在哪、破了没有，附他的原话和楼号。往前找 5 天是程序定的，他没说过几天；碰到箱体的边不叫买卖，因为试下来碰到以后往哪走没有准头；
  - 想用自己的数，在「设置 → 持仓与价位」里关掉「跟着行情自动算」再填。悬浮窗「预警」里给主标的设的涨到、跌到不受影响，到了照样推送，同一个价一天一次。
- **指数实时对比**：网页「指数」页把上证50、沪深300、中证500 / 1000 / 2000、创业板指、科创50 / 100 / 综指并排，盘中约 3 秒一更新，看谁强谁弱、比选定的基准差多少；指数可增减，手机和电脑共用一份名单。
- **指数基金异动**：同一页盯着 44 只宽基与半导体 ETF，哪只突然放量就列出来：几点到几点、成交多少、是平时的几倍、主动买占几成、价格动了多少（一分钟成交达到平时同一时段 10 倍且不少于 5000 万、一段合计满 2 亿才算；看不出是谁在买）。一段满 10 亿时推送到手机和桌面端，每段只推一次，页面上可以关。
- **AI 阿狼（默认关，在网页「AI 阿狼」页打开）**：盘中每 3 秒把他反复看的几样东西算一遍（两市成交和昨天同一时刻比、大光稳没稳、谁主动拉、170 的日均线和二次冲高），DeepSeek 每 1～3 分钟按他写过的规矩重看一次，提前说「到什么条件、做什么」。
  - 条件到没到由程序盯，到了马上推送，不等 AI；做 T 买卖、加仓的提醒必须有他说过的条件到着才算数；大光破前低这种要小心的事说一声，不叫人减仓，因为他自己没减过 170。买要程序和 AI 都同意，他说一天只做一次 T，所以一天最多叫一次；做 T 的卖点他说「果断走」，到了就一定提醒，AI 不同意也不拦；当天先叫过卖、后面再叫买的是接回，接回这次 T 就做完了，当天不再叫卖；没推出去会接着推，行情断了也会说一声；
  - 每个判断都附他的原话、日期和楼号，原话由程序按楼号取，AI 改不了一个字；和他反复说的相反的新发言先不用，标出来；
  - 页面最前面是 170 的分时图，标着 AI 提醒过的买卖、他本人的买卖（看他贴的成交截图人工记的，在规矩文件的 `trades` 里）和他说到盘面的时刻，点一下看当时说了什么、依据他哪句话；近五天的都能翻。每一页的顶上也看得到它现在的说法；
  - **成绩单**：叫过的每一笔、他盯的每个条件，后来是赚是亏、对没对，都记着，叫买叫卖的推送里也带一句以前这么做的战绩；上线以前的，是拿 40 天行情把程序从头跑一遍得来的（`tools/alang_replay.py`，改了规矩要重跑），准不准拿「随便挑一刻」来比；
  - **仓位和关键价位**：总仓位放多少按他说的两档（熊市放牛市的 1/4，上证收盘连着 3 天站上 3700 才加到一半，到了第二天一开盘推送一次）；170 和上证离 20 日线、5 日线、前一天最高最低还差多少，列成一张小表，盘中跟着现价动；做 T 叫买的时候，推送里直接写到哪个价止盈、跌破哪个价止损；
  - 每条提醒之后 170 走成什么样，页面上都有。这是 AI 按他的话推演，不是他本人，会错；规矩在 `server/alang_rules.json`。用的是「设置 → AI 接口」里填的密钥，一天大约一两元，页面上看得到花了多少，没有上限；持仓不会发给 AI。想让它答得更快更稳，可以在同一处的「AI 阿狼盯盘专用」另填一家，例如 Fireworks 的 Ultra-fast（一天大约两三元）；它没答上来会马上换回平时那家。「全天成交预估」的算法来自 [ashare-volpulse](https://github.com/LostMoonkin/ashare-volpulse)（MIT 协议）。
- **晚间复盘（工作日 20:30，时间可改）**：AI 按收盘数据和你的持仓写一份明天的条件单剧本。里面他说过的话只能是原文：AI 只挑句子、报楼层号，原文由程序从他的帖子里取，单独列成一块；转述他的、对不上帖子的、把楼友的话算到他头上的，一律删掉，并注明删了几处。
- **全楼观察、高赞干货过滤与 AI 总结**：
  - 后台低频（90s）抓全楼最近 2 页（带空页容错），可在 Web 后台查看情绪温度条、热议焦点与楼友讨论，并一键关注副观察高手；
  - **高赞降噪防刷屏**：默认仅推送赞数 ≥12 且满足最小字数（35 字）/盘面相关的高赞干货（短句段子与闲聊留网页端展示不打扰手机），同轮多条高赞自动合并成 1 条推送；
  - **可选 AI 情绪与干货总结（OpenAI 兼容接口）**：零第三方依赖接入 DeepSeek / Gemini / OpenAI 等兼容接口，在 `10:30 / 11:32 / 14:40 / 15:08` 定时简报，或在网页 **「盘面 → 研判 → 盘中解读」** 手动生成时，识别反话/FOMO 与核心分歧；未填写 Key 时自动沿用免费规则简报。
- **防轰炸与高可用**：单次积压 ≥3 条自动合并摘要推送；网络/SSL 抖动前两次 `6s/12s` 快重试（交易时段退避上限 `90s`），连续异常 ≥3 次发送告警、恢复后自动发恢复通知；低频巡检作者是否新开主题帖并提醒；日志自动 `5MB × 3` 轮转，Web 后台重启自动回填最近 100 条历史发言。

---

## 一、Linux VPS 一键部署（推荐）

任意 Ubuntu / Debian / CentOS / Rocky / AlmaLinux VPS（需 Python 3.9+，内存仅约 15–25 MB），SSH 登录后执行一条命令即可安装并注册 `systemd` 开机自启服务：

```bash
curl -fsSL https://raw.githubusercontent.com/YePiXpert/nga-alang-watcher/main/deploy/install.sh | sudo bash
```

安装过程中可直接填写端口、后台密码、NGA UID/CID、**Bark URL** 与 **Server酱 SendKey**（也可一路回车跳过，装完在网页后台填）。

也支持环境变量免交互一键部署：

```bash
curl -fsSL https://raw.githubusercontent.com/YePiXpert/nga-alang-watcher/main/deploy/install.sh | \
  sudo WEB_PORT=8765 WEB_PASSWORD='你的强密码' \
  NGA_UID='你的UID' NGA_CID='你的CID' \
  BARK_URL='https://api.day.app/你的Key' \
  SERVERCHAN_SENDKEY='scx-你的UID-你的Token' bash
```

安装完成后自带全局命令 `nga-watcher`：

```bash
nga-watcher status       # 查看服务状态
nga-watcher logs         # 实时查看日志
nga-watcher update       # 一键从 GitHub 拉取最新版并重启（无损保留配置与状态）
nga-watcher test         # 验证 VPS 线路是否能直连 NGA 抓取最新 3 条
nga-watcher test-notify  # 立即向 Bark / Server酱 发送测试通知
nga-watcher restart      # 重启服务
```

更多安全组、Nginx HTTPS 反代说明见 [VPS_DEPLOY.md](VPS_DEPLOY.md)。

---

## 二、获取 NGA Cookie 与配置推送

### 1. 获取 NGA `ngaPassportUid` & `ngaPassportCid`
1. 电脑浏览器登录 `https://bbs.nga.cn`；
2. 按 `F12` → **Application（应用）** → **Cookies** → `https://bbs.nga.cn`；
3. 复制 `ngaPassportUid` 和 `ngaPassportCid` 填入网页后台或本地 `config.json`。

### 2. 推荐手机推送渠道
| 渠道 | 配置项 | 说明 |
| :--- | :--- | :--- |
| **Bark（iPhone 强烈推荐）** | `bark_url`、`bark_urgent_sound` | 填入 `https://api.day.app/你的Key`，支持锁屏直接看图、重点消息 `timeSensitive` 强提醒 |
| **Server酱·Max / SC3 / Turbo** | `serverchan_sendkey` | 自动识别 Server酱·Max (`scx-<uid>-<token>` 专属域名 `/v1/send`)、Server酱³ (`sctp...`) 与 Turbo (`SCT...`)，Markdown 排版并嵌图 |
| **其他渠道（选填）** | `pushplus_token` / `feishu_webhook` / `dingtalk_webhook` / `wecom_webhook` | 留空即关闭，填多个则同时推送 |

---

## 三、本地 Windows / 命令行运行

```bash
# 复制示例配置并填入你的 Cookie 与推送参数
cp config.example.json config.json

# 1. 测试 Bark / Server酱 通知连通性
python3 watcher.py --test-notify

# 2. 试抓最新 3 条发言（不修改 state.json）
python3 watcher.py --show-latest

# 3. 启动 Web 管理后台（默认 http://127.0.0.1:8765）
python3 web_ui.py

# 4. 或直接启动纯命令行守护监控 / Windows 桌面 GUI
python3 watcher.py
python3 gui.py
```

---

## 四、运行测试

```bash
python3 -m unittest discover -s tests -v
```

> **隐私安全提示**：`config.json`、`state.json` 与 `logs/` 已通过 `.gitignore` 屏蔽，切勿手动将包含你个人 Cookie 或推送密钥的文件提交到公开仓库。
