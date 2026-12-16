# 湖南艺术类投档线 · 数据处理说明

> 输入：`docs/` 下 6 个 xlsx（2024/2025/2026 × 本科提前批 / 高职专科批）
> 输出：`data/hunan_scores.sqlite`（结构化）+ `data/corpus_hunan/`（56 篇 RAG 摘要）
> 脚本：`scripts/build_hunan_scores.py` → `scripts/analyze_hunan_scores.py` → `scripts/gen_hunan_corpus.py`

---

## 1. 处理了什么

| 问题 | 处理方式 |
| --- | --- |
| 6 个文件列结构 3 年不同（列序/新增列/缺列） | **按表头名**取列，不按列号 |
| 2026 专科表是 **Strict OOXML**，openpyxl 读不了 | 回退 `zip + xml` 手工解析 |
| 类别写法有 22 种（含简称/截断） | 归一化到 10 个标准类别 + 1 个「方向未细分」 |
| 「投档线为空」= 生源不足 | 语义化为 `status='empty'`，**不删行** |
| 跨年混算风险 | `is_primary` / `is_reference` 双字段隔离 |
| 类别名被截断（`(音乐`、`(音乐教`） | 归入「音乐类（方向未细分）」，**不猜测**声乐/器乐 |

**总计 6517 行**：2024 年 2250 行、2025 年 2141 行、2026 年 2126 行。

---

## 2. 关键规则：2026 是主年，2024/2025 只作参考

```sql
-- 任何“分差计算”只能用 2026
SELECT ... FROM admission_scores WHERE is_primary = 1;

-- 2024/2025 是参考年，禁止与 2026 混算
SELECT ... FROM admission_scores WHERE is_reference = 1;
```

字段含义：

| 字段 | 2026 | 2024 / 2025 |
| --- | --- | --- |
| `is_primary` | 1 | 0 |
| `is_reference` | 0 | 1 |

该规则同时写进了：
- 数据库 `meta` 表的 `rule` 行；
- 每篇 RAG 摘要文档的 front-matter（`is_primary: true/false`）与「使用限制」段落；
- 本文档与 `scripts/analyze_hunan_scores.py` 的用法说明。

> ⚠️ 注意：`is_primary` 只是**数据标记**，不会自动阻止跨年查询。做任何分差/趋势计算时，
> 必须显式带上 `WHERE is_primary = 1`。

---

## 3. 类别归一化映射（22 种 → 11 种）

| 原始写法 | 标准类别 |
| --- | --- |
| 美术与设计类 / 美术 | 美术与设计类 |
| 舞蹈类 / 舞蹈 | 舞蹈类 |
| 书法类 | 书法类 |
| 播音与主持类 | 播音与主持类 |
| 戏剧影视表演类 / 服装表演类 / 戏剧影视导演类 | 表演类 |
| 音乐表演类（声乐） / 声乐 | 音乐表演类（声乐） |
| 音乐表演类（器乐） / 器乐 | 音乐表演类（器乐） |
| 音乐教育类（声乐主项） / 音教声乐 / 声乐主项 | 音乐教育类（声乐主项） |
| 音乐教育类（器乐主项） / 音教器乐 / 器乐主项 | 音乐教育类（器乐主项） |
| 戏曲形体 | 戏曲类 |
| 音乐 / 音乐教 / 高中教师（截断） | 音乐类（方向未细分） |

归一化后分布：美术与设计类 2089、舞蹈类 931、音乐表演类（器乐）746、
音乐教育类（声乐主项）659、音乐表演类（声乐）589、音乐教育类（器乐主项）505、
表演类 395、播音与主持类 369、书法类 204、**音乐类（方向未细分）29**、戏曲类 1。

**「方向未细分」29 条怎么来的**：公费师范生/优师专项的专业组名在源文件里被截断成
`(音乐`、`(音乐教`，原表**没有保留声乐/器乐主项信息**。我们选择如实标注而不是猜。

---

## 4. 一个容易误判的坑：`首选科目`列里是数字

源表中 `首选科目` 列的值是 62、51 这类数字，**不是**「历史/物理」。
因为官方「说明」第 1 条写明：表中的「文化成绩、语数之和、语数最高、外语、**首选科目**、
再选最高、志愿序号」都是**同分排序项**。所以这不是错位，而是官方表头命名。
本库原样保留该列，不要拿它当科类过滤条件。

---

## 5. 数据质量核对结果

- 无「院校代号+专业组编号」重复组合（各年均为 0）
- 投档线无非法字符串
- 投档线 > 600 的**全部是播音与主持类**（公式是 文化+专业 直接相加，上限约 1050）
  ——这是口径差异，不是数据错误
- 各年空值率：2024 9.9%、2025 9.3%、2026 13.3%（含本科+专科）

---

## 6. 怎么看这些数据

```powershell
# 2026 各类别统计
.venv\Scripts\python.exe scripts\analyze_hunan_scores.py --stats

# 2026 分档
.venv\Scripts\python.exe scripts\analyze_hunan_scores.py --bands

# 某校某类别（按年分开显示，2026 标「主年」，其余标「参考」）
.venv\Scripts\python.exe scripts\analyze_hunan_scores.py --school 湖南大学 --category 美术与设计类

# 重新生成（源文件更新后）
.venv\Scripts\python.exe scripts\build_hunan_scores.py
.venv\Scripts\python.exe scripts\gen_hunan_corpus.py
```

SQL 直查示例：

```sql
-- 2026 年美术与设计类、分数 ≥ 300 的院校专业组
SELECT school, group_no, score FROM admission_scores
WHERE is_primary = 1 AND batch = '本科提前批'
  AND category = '美术与设计类' AND score >= 300
ORDER BY score DESC;
```

---

## 7. 录取控制分数线（新增 `score_lines` 表）

来源：湖南省教育考试院《湖南省 20XX 年普通高校招生录取控制分数线（二）》表格截图
（原图已归档 `data/sources/hunan/control_lines/`）。

**投档线 vs 控制线**（两者不同，别混）：

| | 投档线 | 控制线 |
| --- | --- | --- |
| 作用 | 院校专业组的投档最低分 | 全省统一**资格线**（文化、专业各一条） |
| 表 | `admission_scores` | `score_lines` |
| 判断什么 | 能不能被这个专业组投档 | 有没有资格填这个批次 |

两条控制线**都过**才有资格。本科线只适用于**本科提前批平行组**（统考类）；
非平行组（校考）由院校自定；戏曲类按省际联考规定。

数据（2026 本科提前批）：音乐 320/209、舞蹈 300/174、服装表演 300/221、
戏剧表演 300/231、戏剧影视导演 300/233、播音 400/189、美术 320/197、书法 320/222；
高职专科 160/155（全部艺术类）。

**降分投档规则**：生源不足时，专业成绩最多降 **6 分**、文化成绩**不降分**，且以征集志愿为依据。

工具函数（`app/agent/scores.py`）：

```python
get_control_lines(year=2026, batch="本科提前批")   # 查控制线
check_eligibility(culture=300, major=190, category="美术与设计类")
# → {"ok": True, "eligible": False, "culture_ok": False, "major_ok": False, ...}
```

`_structured_recommend` 已接入资格判断：**未过控制线时不给出冲稳保推荐**，
而是明确告知未过线（`gaps` 里带「未过录取控制分数线」）。
类别回退：投档线的细分类别（如「音乐表演类（器乐）」）自动回退到控制线大类「音乐类」。

RAG 也有对应摘要：`hn-2024/2025/2026-control-lines.md`（已灌库）。

统计：`score_lines` 共 **27 行**（2024/2025/2026 × 9 条）。

---

## 8. 综合分公式模块（`app/agent/scoring.py`）

省份官方的综合分公式已从 `tools.py` 拆到独立模块 `app/agent/scoring.py`，**新增省份只需加一条记录**：

```python
"XX": {
    "default": {"culture": 0.30, "province": 0.70,
                 "label": "综合成绩 = 文化成绩×30% + 专业统考成绩×70%"},
    "播音与主持类": {"culture": 1.0, "province": 1.0,
                    "label": "综合成绩 = 文化成绩 + 专业统考成绩"},
    "decimals": 1,
    "note": "XX 2026：...",
},
```

- `supported_provinces()` 可查当前已配置的省份
- `compute_province_score(...)` 计算；未配置该省时返回 `None`
- `estimate_comprehensive_score(..., province="湖南")` 仍可用（内部调用官方公式）

**通用分支已标记 deprecated**：传给 `estimate_comprehensive_score` 的 `province` 若未配置公式，
会退回到百分制的通用估算，返回结果带 `deprecated=True` + `warning`；
`_structured_recommend` 会**拒绝使用 deprecated 结果**查投档线（量纲不一致）。

---

## 9. 依赖

处理 xlsx 需要 `openpyxl`（已加入 requirements 的建议项；项目 venv 已安装）。

> 本说明中的所有数字与结论均来自脚本执行结果，可重跑复现。
