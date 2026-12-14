# Enzonic 免费机器人自动签到（续期）

参考 [katabump-Renewal](https://github.com/wff0325/katabump-Renewal) 的思路，针对
**Enzonic 面板**（`beta.panel.enzonic.com`）重写。两者机制不同，原脚本不能直接用。

当前目标服务器：`hongguo`（ID `73305716`，Node 16 - London Bots）

---

## 一、先说 API 密钥的结论

面板的 API 密钥（`hydro_` 前缀）**能登录、能读状态，但不能签到**。实测：

| 操作 | 结果 |
|---|---|
| `GET /api/client/account` | ✅ 200，返回账号信息 |
| `GET /api/client/servers/73305716/bot` | ✅ 200，返回完整签到状态（含 `can_renew`、`next_renew_at`） |
| `POST /api/client/servers/73305716/bot/renew` | ❌ **403** `api_key_not_allowed` |

403 的原文：

```json
{"error":"Keep your bot online from the panel website or the Enzonic app.",
 "reason":"api_key_not_allowed"}
```

也就是说面板**故意**不允许用 API 密钥做签到（防止白嫖脚本），必须用「账号会话」。
前端代码里也写了这个分支：`403 + code=api_key_not_allowed` → 提示用户去网页/App 操作。

所以本脚本采用**混合模式**：

1. **API 密钥**：只用来读状态做前置判断 —— 未到签到时间就直接退出，不启动浏览器（省时省流量）；
2. **浏览器 + 已登录会话**：真正点签到按钮，走的是账号会话，面板认这个。

## 二、签到机制（实测数据）

从 `GET .../bot` 的 `renewal` 字段读到的真实规则：

```
renew_days       = 7      每次签到把在线计时器重置为 7 天
max_days         = 7      最多只能存 7 天，不能囤
cooldown_hours   = 12     两次签到之间冷却 12 小时
min_dwell_seconds= 3      页面至少停留 3 秒，按钮才可点（反脚本）
can_renew        = false  冷却期内为 false，此时 renew_token 为 null
next_renew_at    = 冷却结束时间
```

超过 7 天没签到 → 机器人离线（`state: expired`），需要重新签到才能启动。

本次实测签到：**在线至 12月21日 15:05 → 12月21日 15:52**，提示
「已续费。下一次签到将在 11 h 59 min 后开放（周二 03:52）」。

## 三、验证码怎么办（已解决）

登录卡在「新设备邮箱验证码」。该账号绑定的是一个临时邮箱，
它有一套 HTTP 接口，脚本可以直接取码，**现在登录是完全自动的**：

```
提交密码 → Clerk 发码 → 脚本轮询邮箱接口 → 抓到 6 位码 → 自动填入 → 登录成功
```

实测耗时：发码后 1 秒内抓到。

接口（cloudflare_temp_email 系）：

```
GET https://mailapi.431234.xyz/api/mails?limit=6&offset=0
Authorization: Bearer <ENZ_MAIL_TOKEN>
```

两个坑：

1. **验证码邮件长什么样**：`Enzonic <notifications@enzonic.com>`，
   主题 `186970 is your verification code`，正文纯文本里就是那 6 位数。
   ⚠️ 别搞混另一种 `no-reply@enzonic.com` 的 `Your Enzonic confirmation code` ——
   那是账号邮箱验证码，不是登录码，填错会失败。
2. **worker 域名本机 curl 解析不了**（DNS 被拦），但 Chromium 能通。
   所以脚本用**浏览器上下文**去拉邮件，而不是 `requests`。

另外，取码前会先记录邮箱当前最新邮件 id，只认比它更新的那封，
避免把上一次的旧验证码填进去。

## 四、本机使用

```bash
pip install patchright requests
python -m patchright install chromium
```

**第一步：登录一次**

```bash
python enz_renew.py --login
```

有 `ENZ_MAIL_TOKEN` 时全自动（无头也能跑）；没有则弹浏览器让你手输验证码。
成功后会话写入 `state.json`，以后不用再登录（每次运行都会自动续期这个会话）。

**第二步：日常签到**

```bash
python enz_renew.py          # 签到（未到时间会自动跳过）
python enz_renew.py --status # 只看状态，打印完整 JSON
```

复制 `.env.example` 为 `.env` 并填上账号、API 密钥、邮箱凭证。
`.env` 和 `state.json` 都在 `.gitignore` 里，不会进仓库。

## 五、GitHub Actions 部署

登录现在能全自动，所以 CI 里**不需要**再传会话文件了，只要账号密码 + 邮箱凭证。

| Secret | 必填 | 说明 |
|---|---|---|
| `ENZ_MAIL_TOKEN` | ✅ | 临时邮箱地址 JWT，自动取验证码 |
| `ENZ_EMAIL` / `ENZ_PASSWORD` | ✅ | 账号密码 |
| `ENZ_API_KEY` | ✅ 强烈建议 | 前置判断用，未到时间直接退出，不烧时长 |
| `ENZ_SERVER` | ✅ | `73305716` |
| `ENZ_STATE_B64` | ❌ | 想省掉登录步骤时用：`state.json` 的 base64 |
| `TG_BOT_TOKEN` / `TG_CHAT_ID` | ❌ | Telegram 通知 |
| `TG_API_BASE`（变量） | ❌ | Telegram Bot API 反代地址，如 `http://host:port`，留空用官方 |
| `ENZ_PROXY` | ❌ | 本地代理，如 `http://127.0.0.1:1081` |
| `NODE_LINK` | ❌ | 分享链接形式的代理节点（`hysteria2://` `vless://` `vmess://` `socks5://` 等），用于可选代理 |

`.github/workflows/renew.yml` 默认每 6 小时跑一次（`xvfb` + 有头浏览器，抗 CF 更稳）。

> `ENZ_STATE_B64` 生成方式：
> `python -c "import base64;print(base64.b64encode(open('state.json','rb').read()).decode())"`

### 代理（可选）

实测 GitHub 机房 IP **直连就能过 CF**，所以代理默认关闭。需要时二选一：

- 仓库 **Variables** 里加 `USE_PROXY=true`（定时任务也生效）；
- 手动运行时勾选 `use_proxy`。

代理节点配在 Secret `NODE_LINK`，格式为分享链接，例如
`hysteria2://uuid@server:port?sni=...&insecure=1#备注`。
工作流会用 sing-box 起本地 socks5，并导出 `IS_PROXY` / `PROXY_SERVER`，
脚本自动接管。**代理失败会自动降级为直连**，不会让整次运行失败。

> ⚠️ 已知坑：部分节点会拦 `*.workers.dev`（临时邮箱接口），表现为
> `net::ERR_CONNECTION_CLOSED`，导致拿不到验证码。脚本已把邮箱域名加进
> 浏览器代理的 `bypass` 列表，让它走直连，其余流量仍走节点。

### 通知

签到成功 / 失败会发 Telegram；「未到签到时间」不发（每 6 小时一次会刷屏）。

`api.telegram.org` 在国内直连不通，所以支持 Bot API 反代：
在仓库 **Variables** 里设 `TG_API_BASE=http://host:port`，脚本会请求
`${TG_API_BASE}/bot<token>/sendMessage`。通知**不走签到代理**，直连反代地址。

### 运行记录与时间戳

- 工作流倒数第二步会提交 `time.txt`（北京时间），避免仓库长期无提交被 GitHub 暂停定时任务；
- 最后一步自动删除历史运行记录，**只保留最近一次**，Actions 页面不会堆积。

## 六、代码结构

```
enz_renew.py              主脚本（API 前置判断 + 浏览器签到）
.github/workflows/renew.yml  定时任务
requirements.txt
time.txt                  每次运行自动更新的时间戳
.env                      账号 / API 密钥（不提交）
state.json                登录会话（不提交）
```

主流程：

```
api_status()  ── can_renew=false ──> 直接退出（不发通知打扰，或发「未到时间」）
     │
     └─ can_renew=true / API 不可用
              ↓
        浏览器载入 state.json → /s/73305716/bot
              ↓
        会话失效？→ 账号密码 + 验证码登录
              ↓
        等按钮 disabled 消失（dwell 3s）→ 点击
              ↓
        以 expires_at 真的变化为成功判据（不看提示语，避免 429 误判）
```

## 七、几个坑（已处理）

- **未登录时 URL 不会跳转**：SPA 在原 URL 上渲染营销页 + 登录表单，
  判断登录态必须看 DOM（`#identifier-field` / 「登录或创建账户」），不能只看 URL；
- **不能用提示语判断签到成功**：冷却期内点按钮返回 429，页面提示同样是「已续费…」，
  只认「在线至」时间是否变化；
- **API 密钥不能签到**：别指望纯 requests 方案，403 是写死的；
- **不能囤时长**：`max_days = 7`，每天点也不会累积到 14 天，12 小时一次足够；
- **按钮有 dwell 校验**：`min_dwell_seconds=3`，脚本轮询 `disabled` 属性再点，
  而不是 page load 后立刻点；
- **验证码要认邮件主题**：只取 `is your verification code` 那封，
  别抓成 `Your Enzonic confirmation code`。
