# VPS 一键部署与运维指南（24 小时后台监控 + 网页后台）

本程序**零第三方依赖**（纯 Python 3.9+ 标准库），内存占用约 15–25 MB，电脑与手机浏览器均可随时修改 UID/CID、配置 Bark / Server酱推送、查看图文发言流与下载存档。

---

## 一、一条命令一键安装（推荐）

SSH 登录到 Linux VPS（Ubuntu / Debian / CentOS / Rocky / AlmaLinux），直接执行：

```bash
curl -fsSL https://raw.githubusercontent.com/YePiXpert/nga-alang-watcher/main/deploy/install.sh | sudo bash
```

脚本会自动完成：
1. 校验 Python 3.9+ 并从 GitHub 拉取代码到 `/opt/nga-alang-watcher`；
2. 首次安装交互设置 Web 端口（默认 `8765`）、后台登录密码（留空自动生成随机强密码），并可选直接录入 NGA UID/CID、Bark URL、Server酱 SendKey；
3. 自动关闭 Windows 桌面弹窗、开启 VPS 重启自启监控、设置 `config.json` 权限为 `600`；
4. 注册 `systemd` 守护服务并安装全局命令 `nga-watcher`。

### 免交互环境变量一键部署示例

```bash
curl -fsSL https://raw.githubusercontent.com/YePiXpert/nga-alang-watcher/main/deploy/install.sh | \
  sudo WEB_PORT=8765 WEB_PASSWORD='你的强密码' \
  NGA_UID='你的UID' NGA_CID='你的CID' \
  BARK_URL='https://api.day.app/你的Key' \
  SERVERCHAN_SENDKEY='scx-你的UID-你的Token' bash
```

---

## 二、放行端口 & 登录网页后台

1. **放行防火墙端口**（以默认 `8765` 为例）：
   - 在云厂商控制台安全组放行 **TCP 8765**；
   - 若开启 `ufw`：`sudo ufw allow 8765/tcp`；
   - 若开启 `firewalld`：`sudo firewall-cmd --permanent --add-port=8765/tcp && sudo firewall-cmd --reload`。
2. 手机或电脑浏览器打开：`http://你的VPS公网IP:8765`，输入安装完成时打印的密码即可登录。
3. 首次验收顺序：
   - 先在 **「发言」** 页点 **「拉取最新 5 条」**（或在 SSH 运行 `nga-watcher test`），确认 VPS 机房 IP 可正常访问 NGA 无 403/校验；
   - 到 **「设置 → 推送渠道」** 填入 **Bark URL** 与 **Server酱·Max SendKey**（支持 `scx-<uid>-<token>`、Server酱³ `sctp...` 与 Turbo `SCT...`），点 **「发送测试推送」**（会先自动保存）；
   - （可选）在 **「设置」** 里按需微调：重点关键词在 **推送渠道**，全楼高赞过滤阈值（默认 `12` 赞 / `35` 字，防段子刷屏）在 **全楼与简报**，在 **AI 接口** 填写 OpenAI 兼容的接口地址、API Key 与模型名称可开启盘中/收盘 AI 全楼解读简报（留空默认走免费规则）；
   - 点 **「启动监控」**（配置好 Cookie 后服务重启也会自动拉起）。

> **重要提醒**：切到 VPS 后请关闭本地电脑桌面版监控（或关掉本地版的 Bark/Server酱），避免同一条发言手机重复推送两遍。

---

## 三、日常运维与一键更新

```bash
nga-watcher status       # 查看服务运行状态
nga-watcher logs         # 实时查看监控日志
nga-watcher update       # 一键从 GitHub 拉取最新版并重启（无损保留 config.json / state.json / logs）
nga-watcher test         # 试抓最新 3 条验证 VPS 线路连通性
nga-watcher test-notify  # 发送 Bark / Server酱测试通知
nga-watcher password     # 查看当前端口与登录密码
nga-watcher restart      # 重启服务
nga-watcher uninstall    # 卸载 systemd 服务（保留 /opt/nga-alang-watcher 数据）
```

> **安全建议**：如果长期公网访问网页后台，建议设置强密码，有条件可配合 `deploy/nginx.conf.example` + Certbot 挂一层 HTTPS 证书，并将 `/opt/nga-alang-watcher/config.json` 中的 `web.host` 改为 `127.0.0.1`。
