# 库库 AI 每日签到助手

自动完成 **库库（kuku.baidu.com）30 天签到**活动：每日签到 → 领取连签奖励 → 补签 → 做任务 → 抽奖。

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

- **定时**：每天北京时间 **09:10** 和 **21:10** 各跑一次（双场兜底）
- **手动**：Actions → *Kuku AI Daily Checkin* → **Run workflow**

## 输出说明

- **Actions Summary**：每次运行都会生成签到结果摘要
- **Server酱推送**：配置 SendKey 后，推送标题为 `库库签到成功` / `库库签到异常(退出码)`
- **Artifact**：保留最近 7 天的 `run.log` 与 `summary.txt`

## 任务处理策略

| task_type | 任务 | 处理 |
|---|---|---|
| 249 | 与库库聊聊热门话题 | ✅ 自动 |
| 259 | 召唤任意专家并发起对话 | ✅ 自动 |
| 251 | 浏览 10s 知识广场 | ✅ 自动 |
| 250 / 252 / 260 / 261 / 263 | 邀请 / 客户端 / 网盘类 | ⏭️ 跳过（需人工） |

## 失败兜底

| 机制 | 说明 |
|---|---|
| 语法前置检查 | 执行前 `py_compile`，语法错误立刻暴露 |
| 步骤级隔离 | 签到 / 领奖 / 补签 / 任务 / 抽奖 各自 try-except，互不阻断 |
| 会话清理 | 每次对话任务后自动删除会话，避免残留 |
| 双场调度 | 早晚各跑一次，首场失败有第二场兜底 |
| 真实退出码 | 最终未签到 → 退出码 1 → Actions 变红 |
| 并发锁 | `concurrency` 防止定时与手动同时运行 |
| 日志留存 | Artifact 保存 7 天，便于回溯 |

## 本地运行

```bash
pip install -r requirements.txt
export KUKU_COOKIE="你的Cookie"
python scripts/kuku.py
```

或把 Cookie 写入项目根目录 `cookie.txt`。

## 免责声明

本项目仅供个人学习与自动化实践使用，请遵守目标站点的用户协议。
