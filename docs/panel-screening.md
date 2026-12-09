# 面板推荐筛查（fork 专属）

> Fork-specific note. 上游文档描述的是完整产品；本文件只记录本 fork 为股票面板接推荐筛查所加的东西。

## 链路

```
GitHub Actions 01-screening.yml（工作日 16:00 北京时间）
  → scripts/run_panel_screening.py
  → reports/screening/panel_recommendations_YYYYMMDD.json（artifact）
  → Muse 面板定时任务取 artifact → saverecommendations → 推荐页
```

## 策略

- `balanced_alpha`（均衡多因子），纯因子排序（`use_llm=False`），不花 LLM 费用。
- L1 硬筛（策略 YAML 内置）：剔除 ST/退市、成交额 < 1 亿、市值 < 50 亿、PE 0–80、PB 0–8、涨跌幅 -4%~8.5%、股价 3–220 元。
- L2 九因子加权综合分 0–100：价值、流动性、动量、反转、活跃度、稳定性、规模、题材热度、主题匹配。
- 只保留沪深 A 股（北交所代码 43xxxx/92xxxx 在出结果后剔除）；取前 3 只。
- 不需要 Tushare token 或其他额外密钥：快照与日 K 均走免 key 数据源（sina/akshare/baostock/tencent）。

## 点位公式（`scripts/run_panel_screening.py` 内）

- 买点 = 前 20 日高点；支撑 = 20 日最低价；压力 = 60 日最高价
- 目标 = 60 日最高价（若等于买点，则取买点 × 1.08，保证目标高于买点）
- 止损 = 支撑 × 0.97
- 形态：突破前 20 日高点 → 突破前高；20 日量比 ≥ 1.5 → 放量启动；否则多因子优选

## 相关

- 每日分析主流程：`.github/workflows/00-daily-analysis.yml`（工作日 09:00/15:30），筛查不改动它。
- 面板推荐页的数据源现为本筛查；面板原有的 `refreshrecommendations`（自带快速筛查）不再定时运行，只保留手动触发入口。
