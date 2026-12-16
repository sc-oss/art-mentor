"""各省艺术类综合分（排序成绩/投档成绩）折算公式表。

新增省份只需在 `PROVINCE_FORMULAS` 里加一条记录：

    "XX": {
        "default": {"culture": 0.30, "province": 0.70,
                     "label": "综合成绩 = 文化成绩×30% + 专业统考成绩×70%"},
        "播音与主持类": {"culture": 1.0, "province": 1.0,
                        "label": "综合成绩 = 文化成绩 + 专业统考成绩"},
        "decimals": 1,
        "note": "XX 2026：...",
    }

字段说明：
  * `default`：未在类别特例里列出的类别统一用这条；
  * 类别特例：键是标准科类名（如「播音与主持类」）；
  * `culture` / `province`：文化成绩与专业统考成绩的权重；
  * `decimals`：最终结果保留的小数位；
  * `note`：口径备注（比如“专业成绩用原始分，不做 750 折算”）。

重要提醒（已核实的官方口径）：
  * 湖南（2026 艺术类招生实施办法 第 23 条）：
      音乐/舞蹈/表(导)演/美术与设计/书法/戏曲(专科)：文化×30% + 专业统考×70%
      播音与主持类：文化成绩 + 专业统考成绩
    且专业统考成绩用**原始分**（满分 300），不做 750 折算。
  * 不同省份公式差异很大（有的是 750 制、有的是百分制、有的文化+专业直接相加），
    所以**绝不能把某省的公式套到另一省**。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

#: 各省官方综合分公式（已核实的省份）。
PROVINCE_FORMULAS: Dict[str, Dict[str, Any]] = {
    "湖南": {
        "default": {
            "culture": 0.30,
            "province": 0.70,
            "label": "综合成绩 = 文化成绩×30% + 专业统考成绩×70%",
        },
        "播音与主持类": {
            "culture": 1.0,
            "province": 1.0,
            "label": "综合成绩 = 文化成绩 + 专业统考成绩",
        },
        "decimals": 1,
        "note": "湖南 2026：专业统考成绩为原始分（满分300），不做750折算",
    },
}


def has_province_formula(province: Optional[str]) -> bool:
    """该省是否已配置官方公式。"""
    return bool(province) and province in PROVINCE_FORMULAS


def get_province_formula(province: str, category: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """取某省某类别的公式 spec；未配置返回 None。"""
    spec = PROVINCE_FORMULAS.get(province or "")
    if not spec:
        return None
    cat_rule = spec.get(category or "") or spec.get("default")
    if not cat_rule:
        return None
    return {
        "culture": float(cat_rule["culture"]),
        "province": float(cat_rule["province"]),
        "label": cat_rule.get("label", ""),
        "decimals": int(spec.get("decimals", 1)),
        "note": spec.get("note", ""),
    }


def compute_province_score(
    culture_score: float, province_score: float, *, province: str, category: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """用该省官方公式计算综合分；未配置该省公式时返回 None。"""
    spec = get_province_formula(province, category)
    if spec is None:
        return None
    raw = culture_score * spec["culture"] + province_score * spec["province"]
    return {
        "rule": f"province:{province}:{category or 'default'}",
        "label": spec["label"],
        "formula": spec["label"],
        "comprehensive_score": round(raw, spec["decimals"]),
        "culture_score": culture_score,
        "province_score": province_score,
        "province": province,
        "category": category,
        "decimals": spec["decimals"],
        "note": spec["note"],
        "disclaimer": "按生源省当年艺术类招生工作实施办法计算；具体以官方文件为准。",
    }


def supported_provinces() -> list[str]:
    """已配置官方公式的省份列表。"""
    return sorted(PROVINCE_FORMULAS)


__all__ = [
    "PROVINCE_FORMULAS",
    "has_province_formula",
    "get_province_formula",
    "compute_province_score",
    "supported_provinces",
]
