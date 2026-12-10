---
name: "amazon-daily-monitor"
description: "Executes Amazon daily product monitor, syncs ratings to Feishu sheet, and sends report. Invoke when user asks to run or check Amazon daily monitor."
---

# Amazon Daily Monitor

执行亚马逊商品每日监控的全套标准化流程。

## 适用场景
当用户请求执行、重跑、触发亚马逊每日监控任务，或询问今日监控运行情况时调用此技能。

## 前置准备（环境重置后必做）
工作区环境可能在会话切换后被重置，每次开始前先校验：
```bash
cd /workspace && git fetch origin && git reset --hard origin/main
python3 -c "import httpx, curl_cffi" || python3 -m pip install httpx curl_cffi
```

## 执行步骤

### 1. 同步远程最新代码
```bash
cd /workspace && git fetch origin && git reset --hard origin/main
```
确保 `amazon_monitor.py` 与 `fetching/` 模块为 GitHub 最新代码。

### 2. 校验依赖并启动监控脚本
确认 `httpx`、`curl_cffi` 可导入后，在后台运行（切勿阻塞或中途强杀）：
```bash
python3 -u amazon_monitor.py
```
* **执行时间**：正常全量运行约 15~25 分钟（235+ 个 ASIN，6 个工作表）。
* **重要特性**：
  - 内置 omkar 防封驱动及 Akamai PoW 求解、会话预热。
  - 每 20 个 ASIN 分批写回飞书表格，完成后对比昨日数据标黄变动单元格。
  - 连续拦截触发熔断（退出码 3），自动安全保存已抓取数据。
  - 任务结束时自动调用飞书 Webhook 推送群卡片。

### 3. 等待与结果核验
等待后台任务自然完成（用系统完成通知，避免高频轮询），读取终端输出摘要，确认：
- 抓取日期、耗时
- 成功数、无评分(-)数、失败数及 404 下架商品
- 6 个工作表写回状态与标黄对比情况
- 飞书群卡片通知状态（若遇 11232 频控限制需向用户说明）
- 若退出码为 3，说明触发反爬风控熔断，告知用户当前网络出口触发亚马逊风控熔断，已安全中止并保存已成功数据，建议稍后换会话/IP重试。

### 4. 规范约束
- 不要擅自修改脚本核心抓取逻辑与飞书表格结构。
- 遇 lark-cli 认证失效时提示用户重新授权，不进行交互式登录。
