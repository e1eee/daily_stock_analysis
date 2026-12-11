# 面板推荐筛查（fork 专属）

> Fork-specific note. 上游文档描述的是完整产品；本文件只记录本 fork 为股票面板接推荐筛查所加的东西。

## 链路（当前实际运行方式）

```
工作日约 16:10 北京时间，面板宿主定时任务 gu-piao-mian-ban-screening-feed
  → scripts/run_panel_screening.py（本地克隆，main 已同步）
  → reports/screening/panel_recommendations_YYYYMMDD.json
  → saverecommendations → 推荐页（随后 getrecommendations 核对）
```

> GitHub Actions 链路：`01-screening.yml` 已推上仓库（工作日 16:00 北京时间）跑同一 runner，上传同一 JSON 为 artifact。面板喂数目前仍走本地定时任务（上面那条）；改成拉取 artifact 再喂是下一步，届时本地定时任务退役。

## 补跑

- `01-screening.yml` 在工作日 17:00 和 20:00 各有一次补跑；补跑前先由 `scripts/screening_today_status.py` 查最新一次成功运行的 artifact 里有没有今天的有效文件（`panel_recommendations_<今天>.json` 且 picks 非空），有了就跳过，没有才跑；手动触发不检查，直接跑。
- 同一时间只跑一个筛查（concurrency group `stock-screening`，不取消进行中的任务）：16:00 那次如果晚启动，补跑会排队等它跑完，检查时就能看到刚出的文件。

## 策略

- `balanced_alpha`（均衡多因子），纯因子排序（`use_llm=False`），不花 LLM 费用。
- L1 硬筛（策略 YAML 内置）：剔除 ST/退市、成交额 < 1 亿、市值 < 50 亿、PE 0–80、PB 0–8、涨跌幅 -4%~8.5%、股价 3–220 元。
- L2 九因子加权综合分 0–100：价值、流动性、动量、反转、活跃度、稳定性、规模、题材热度、主题匹配。
- 只保留沪深 A 股（北交所代码 43xxxx/92xxxx 在出结果后剔除）；候选池取前 15 只，再按行业分散筛到 3 只。
- 不需要 Tushare token 或其他额外密钥：快照与日 K 均走免 key 数据源（sina/akshare/baostock/tencent）。

## 行业分散

- 行业对照表 `data/screening/industry_map_sw.csv`（申万一级，约 5200 行），由 `scripts/update_industry_map.py` 从 akshare 生成；每月 1 日 `02-industry-map.yml` 自动更新，更新失败直接报错、旧表原样保留。
- 选股时每个行业最多 1 只；再用已有 120 日数据算两只股票近 60 日涨跌相关度，相关度 > 0.8 视为同类，只留分高的；不够 3 只往下顺延。
- 快照自带的行业字段如果和对照表不一致，以对照表为准。

## 点位公式（`scripts/run_panel_screening.py` 内）

- 支撑 = 20 日最低价；压力 = 60 日最高价
- 回踩买点 = 支撑（现价下方）；突破买点 = 前 20 日高点（现价上方）；`buy_point` 保留为突破买点（兼容旧字段）
- 目标 = 60 日最高价（若等于买点，则取买点 × 1.08，保证目标高于买点）
- 止损 = 支撑 × 0.97
- 形态：突破前 20 日高点 → 突破前高；20 日量比 ≥ 1.5 → 放量启动；否则多因子优选

## 理由标签与题材因子

- 每只推荐取贡献最大的 2–3 个因子，翻译成人话标签（`reason_tags`），如放量、估值低、站上 20 日线、超跌反弹、成交活跃；标签只在数据满足条件时才出现。
- 题材热度、主题匹配这两项如果数据缺失（现在都是 50.0 默认值），就从打分里拿掉、按剩余因子权重重新归一，不用默认值凑数；输出里 `themeHeat`/`themeMatch` 为 null，`theme_factors_available` 为 false。

## 输出（`panel_recommendations_<date>.json`）

- 每只推荐新增：`industry`（申万一级）、`reason_tags`（2–3 个）、`buy_point_pullback`（回踩买点）/`buy_point_breakout`（突破买点）及各自相对现价的距离 `pullback_distance_pct`/`breakout_distance_pct`、`themeHeat`/`themeMatch`（缺失为 null）。
- 文件级新增：`generated_at`（ISO 时间）、`theme_factors_available`、`industry_map`（对照表行数/行业数/更新日期）、`correlation_threshold`（0.8）。

## 成绩单

- 每天推荐出来自动存档：`reports/screening/archive/recommendations.jsonl`（一行一只：日期、代码、两个买点、目标、止损；同一天同一只不重复记）。存档由 `01-screening.yml` 提交进仓库。
- 收盘后回算：`03-scorecard.yml` 工作日 17:30 跑 `scripts/backtest_recommendations.py`，对每只存档推荐算买点触发没有（回踩看 20 个交易日内盘中最低价是否碰到回踩买点 × 1.01，突破看收盘价是否站上突破买点）、触发后 5/10/20 个交易日涨跌、目标和止损谁先到，并和沪深 300 同期涨跌对比；结果存 `reports/screening/scorecard.json`（汇总，含按分数段的 20 日胜率，样本 < 20 个已结算时标“样本还少，先别下结论”）和 `reports/screening/scorecard_detail.jsonl`（逐只明细），两个文件都提交进仓库。
- 回算增量进行：已结算的行不再重算，未结算的重新评估；历史取数 250 日，沪深 300 走新浪指数接口（股票取数接口取不了指数）。

## 相关

- 每日分析主流程：`.github/workflows/00-daily-analysis.yml`（工作日 09:00/15:30），筛查不改动它。
- 面板推荐页的数据源现为本筛查；面板原有的 `refreshrecommendations`（自带快速筛查）不再定时运行，只保留手动触发入口。
