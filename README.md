# 库库 AI 每日签到助手

自动完成 **库库（kuku.baidu.com）30 天签到**活动：每日签到 → 领取连签奖励 → 补签 → 做任务 → 抽奖。

签到 / 领奖 / 补签 / 抽奖 / 任务上报默认走 **Playwright 真浏览器**：打开活动页 → 点「立即签到」→ 从 network 里拿 signin 响应；其余写操作在活动页里调用前端自己的请求实例，由前端 AntiRequest 生成真实的 `jt` / `jsToken`。查询类接口（homepage、任务列表、抽奖次数）仍用 requests。

## 目录结构

```
.
├── .github/workflows/checkin.yml   # GitHub Actions 工作流
├── scripts/kuku.py                 # 主脚本
├── requirements.txt
└── README.md
```

## 部署步骤

### 1. 获取 Cookie

1. 浏览器登录 <https://kuku.baidu.com>
2. 打开开发者工具 → Network → 任意请求 → 复制请求头里的完整 `Cookie`
3. 只需保留与 `kuku.baidu.com` / `baidu.com` 相关的键值

### 2. 配置仓库 Secret

仓库 → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**

| Secret 名称 | 必填 | 说明 |
|---|---|---|
| `KUKU_COOKIE` | ✅ | 上一步复制的 Cookie |
| `SERVERCHAN_SENDKEY` | 可选 | Server酱 SendKey，配置后推送签到结果 |

### 3. 运行

- **定时**：每天北京时间 **09:10** 和 **21:10** 各跑一次（双场兜底）；21:10 那场会先查一下，今天已签就整场跳过，避免每天两次同 IP 的特征
- **手动**：Actions → *Kuku AI Daily Checkin* → **Run workflow**

## 输出说明

- **Actions Summary**：每次运行都会生成签到结果摘要（今日签到 / 下一档奖励 / 任务 / 抽奖）
- **Server酱推送**：配置 SendKey 后，推送标题为 `库库签到成功` / `库库签到：账号被风控(8002)` / `库库签到异常(退出码)`；正文去掉了 request_id
- **Artifact**：保留最近 7 天的 `run.log` 与 `summary.txt`

## 任务处理策略

| task_type | 任务 | 处理 |
|---|---|---|
| 249 | 与库库聊聊热门话题 | ✅ 自动 |
| 259 | 召唤任意专家并发起对话 | ✅ 自动 |
| 251 | 浏览 10s 知识广场 | ✅ 自动 |
| 250 / 252 / 260 / 261 / 263 | 邀请 / 客户端 / 网盘类 | ⏭️ 跳过（需人工） |

## 反作弊参数说明（重要）

签到 / 领奖 / 抽奖三个接口需要携带 AntiRequest 参数 `hjs / aid / ev / js_env / app / clienttype / jt`，否则返回 `errno 8001 账号异常`。

**现在默认由真浏览器生成这些参数**（实测真浏览器拿到的 `jt` 是 `31$...` 开头、近 800 字符，`jsToken` 是 96 位十六进制串，和下面纯 HTTP 伪造的完全不同）。下面两节是旧的纯 HTTP 模式（`KUKU_MODE=http`）的说明，只作留档，不推荐再用。

### errno 8002

`8002「账号异常，无法参与活动」` 是风控，不是 Cookie 失效。实测同一账号、同一出口 IP 下，纯 HTTP 伪造参数的 signin 返回 8002，真浏览器生成的参数则正常通过风控（返回业务结果）。如果真浏览器下仍出现 8002，多半是出口 IP 被标记（GitHub 托管 runner 的 Azure 机房 IP 很可能被拉黑），最稳的办法是换成家宽 IP 的 self-hosted runner。

脚本会把 8002 单独记成 `risk`，退出码为 `3`，workflow 打 `::warning::`、job 保持绿色，不会被当成「签到失败」刷屏。

### jsToken 的处理

服务端 `/operation/activitys/api/getJsToken` 目前返回 `{"jsToken": null}`。

前端逻辑为：

```javascript
jsTokenStringFn = res && res.data && res.data.jsToken;
jsTokenStringFn && eval(decodeURIComponent(jsTokenStringFn));
```

即 **token 为 null 时整个参数不会出现在请求里**。

因此脚本采用：**有值才传 `jsToken`，无值则完全省略该参数**。曾经传空串 `jsToken=` 会导致 8001。

### jt 的处理

`jt` 使用 v30 编码格式（`30$CODED--v30` + 逐字符偏移的 base64）。

⚠️ 不要在原文里写入 `dfxaf3 failed to load` 之类的失败痕迹，会被风控识别为非真实浏览器环境。

## 失败兜底

| 机制 | 说明 |
|---|---|
| 语法前置检查 | 执行前 `py_compile`，语法错误立刻暴露 |
| 步骤级隔离 | 签到 / 领奖 / 补签 / 任务 / 抽奖 各自 try-except，互不阻断 |
| 会话清理 | 每次对话任务后自动删除会话，避免残留 |
| 双场调度 | 早晚各跑一次，首场失败有第二场兜底 |
| 真实退出码 | 最终未签到 → 退出码 1 → Actions 变红；只是被风控（8002）→ 退出码 3 → 打 warning，job 保持绿色 |
| 并发锁 | `concurrency` 防止定时与手动同时运行 |
| 日志留存 | Artifact 保存 7 天，便于回溯 |

## 字段语义说明

活动返回的 `continuous` / `total_days` 字段**语义未被验证**，与签到日历亮格数量并不一致，因此脚本不再将其展示为「连签天数」。

对外展示统一使用活动方自己的口径：

- `signed_today`：今日是否已签（布尔，可靠）
- `next_reward_award` / `next_reward_days`：下一档奖励及还需天数（可靠）
- `continuous_awards[].state`：`1` 可领、`2` 已领（可靠）

## 本地运行

```bash
pip install -r requirements.txt
python -m playwright install --with-deps chromium
export KUKU_COOKIE="你的Cookie"
python scripts/kuku.py
```

可选环境变量：`KUKU_MODE=http` 退回纯 HTTP 模式；`KUKU_HEADFUL=1` 显示浏览器窗口（调试用）。

或把 Cookie 写入项目根目录 `cookie.txt`。

## 免责声明

本项目仅供个人学习与自动化实践使用，请遵守目标站点的用户协议。
