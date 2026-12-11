# 面板自选分析（fork 专属）

> Fork-specific note. 上游文档描述的是完整产品；本文件只记录本 fork 为股票面板接自选分析所加的东西：规则分、早盘补充、面板分析 JSON。

## 规则分（面板等级）

- 自选股等级由固定公式算，不走模型：`src/services/panel_rule_score.py`（`compute_rule_score`）。
- 输入是最近 61 个交易日的 K 线（均线、离支撑/压力的距离、量能、近期涨跌、波动）：
  - 趋势 35 分：收盘 > MA20（12）、> MA60（10）、MA5 > MA20（7）、MA20 > MA60（6）
  - 位置 20 分：收盘在 20 日支撑与 60 日压力之间的相对位置
  - 量能 15 分：最新量比（< 0.8 得 5、< 1.2 得 10、< 2 得 15、< 3 得 10、≥ 3 得 5；大跌放量封顶 5）
  - 动量 20 分：5 日与 20 日涨跌幅线性映射
  - 稳定 10 分：20 日波动率分档
- 等级：≥ 60 偏强，40–59 观望，< 40 偏弱。分数越过界线 3 分以上才换等级（`grade_for_score`，含两档跳变）；上次等级存在 `data/panel/grade_state.json`，由收盘那次运行提交进仓库。
- 模型只负责写一句话解读和给自己的等级判断：提示词里（`src/analyzer.py` 的 `RULE_SCORE_PROMPT_ZH`/`_EN`，四处提示词共用）已说明规则分不要重打、不要修正；模型自己的等级由 `sentiment_score` 按同一口径（≥ 60 偏强、40–59 观望、< 40 偏弱）换算。
- 可信度：规则等级与模型等级一致 ●●●，差一档 ●●○，相反 ●○○；模型没给等级时 ●●○。
- 规则分在趋势分析后、同一份 K 线上算出（`src/core/pipeline.py` 的 Step 3），进模型上下文（`rule_score` 字段），再挂到分析结果上（`rule_score`/`rule_grade`/`rule_score_detail`/`rule_grade_changed`/`model_grade`/`rule_model_confidence`/`rule_model_confidence_note`）。Agent 模式那条链路不挂规则分。
- K 线不足 61 根时规则分为空，面板沿用上次等级并标过期。Step 3 的取数窗口已从 89 天放宽到 100 天（约 70 个交易日），给节假日留余量。

## 等级只在收盘后更新

- 只有北京时间 12:00 之后的运行（即 15:30 收盘那次）才加载和保存 `grade_state.json`；09:00 那次不碰它，等级不动。
- 09:00 那次改为早盘补充（见下），不再完整分析。

## 早盘补充（09:00）

- `main.py --morning-supplement`：不重新分析、不更新等级，只补隔夜消息、外盘、公告，附在收盘结论下面。
- 流程（`src/services/morning_supplement.py`）：读最近一次收盘的 `panel_analysis_<date>.json` 当底稿；每只自选股搜一次隔夜消息，有消息才调一次模型（短调用，`max_tokens` 600、`temperature` 0，不超过 100 字）；再调一次模型写市场补充（美股隔夜表现 + A 股隔夜消息）；写 `reports/morning_supplement_<date>.json`。
- 没搜到消息的股票不调模型，补充写“隔夜无新消息，沿用昨日收盘结论。”；市场没消息时同理。
- `00-daily-analysis.yml` 里定时触发是 09:00（`github.event.schedule == '0 1 * * 1-5'`）时传 `--morning-supplement`，15:30 照常完整分析；手动触发默认完整分析。
- 费用：早盘补充每次最多 5 次短调用（4 只股 + 市场），替换掉原来 09:00 的完整分析（4 只股 + 大盘复盘），调用只少不多。

## 输出（`panel_analysis_<date>.json`）

- 收盘那次运行写 `reports/panel_analysis_<date>.json`（北京时间日期），面板自选页读它；09:00 不写这个文件。
- 每只股票：`code`、`name`、`sentiment_score`、`trend_prediction`、`operation_advice`、`rule_score`、`rule_grade`、`rule_grade_changed`、`rule_score_detail`（分项分 + 输入值：收盘价、MA5/20/60、支撑、压力、量比、5/20 日涨跌、20 日波动）、`model_grade`、`rule_model_confidence`（●●●/●●○/●○○）、`rule_model_confidence_note`、`one_sentence`（模型一句话解读）、`current_price`、`change_pct`、`support`、`resistance`。
- 文件级：`date`、`generated_at`、`report_type`、`stocks`。

## 输出（`morning_supplement_<date>.json`）

- 每只股票：`code`、`name`、`supplement`（不超过 100 字的早盘补充）、`news_count`、`llm_called`。
- 市场：`market.supplement`、`market.news_count`、`market.llm_called`。
- 文件级：`date`、`base_date`（所附的收盘结论是哪天的）、`generated_at`、`stocks`。

## 相关

- 推荐筛查见 `docs/panel-screening.md`（含成绩单与补跑）。
- `LLM_TEMPERATURE` 默认 0（`00-daily-analysis.yml` 里 `vars.LLM_TEMPERATURE || secrets.LLM_TEMPERATURE || '0'`，变量可覆盖）。
