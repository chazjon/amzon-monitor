---
name: "amazon-daily-monitor"
description: "Executes Amazon daily product monitor, syncs ratings to Feishu sheet, and sends report. Invoke when user asks to run or check Amazon daily monitor."
---

# Amazon Daily Monitor

执行亚马逊商品每日监控的全套标准化流程。

## 适用场景
当用户请求执行、重跑、触发亚马逊每日监控任务，或询问今日监控运行情况时调用此技能。

## 执行步骤

### 1. 同步远程最新代码
在终端执行：
```bash
cd /workspace && git fetch origin && git reset --hard origin/main
```
确保 `amazon_monitor.py` 与 `fetching/` 模块为 GitHub 最新代码。

### 2. 检查依赖与启动监控脚本
在后台运行脚本，切勿直接阻塞或中途强制终止：
```bash
python3 -u amazon_monitor.py
```
* **执行时间**：正常全量运行约 15~25 分钟（235+ 个 ASIN 分布在 6 个工作表）。
* **重要特性**：
  - 脚本已内置 omkar 防封驱动及 Akamai PoW 求解。
  - 每 20 个 ASIN 分批写回飞书表格，并在完成后标黄变动单元格。
  - 连续拦截触发熔断（退出码 3），自动安全保存已抓取数据。
  - 任务结束时自动调用飞书 Webhook 推送群卡片。

### 3. 等待与结果核验
等待后台任务自然完成，读取终端输出摘要，确认：
- 抓取日期、耗时
- 成功数、无评分(-)数、失败数及 404 下架商品
- 6 个工作表写回状态与标黄对比情况
- 飞书群卡片通知状态（若遇 11232 频控限制需向用户说明）
- 若退出码为 3，说明触发反爬风控熔断，告知用户稍后重试。

### 4. 规范约束
- 不要擅自修改脚本核心抓取逻辑与飞书表格结构。
- 遇 lark-cli 认证失效时提示用户重新授权，不进行交互式登录。
