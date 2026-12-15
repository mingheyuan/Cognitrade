"""Industry membership and business segment calculations on dated AKShare rows."""

from __future__ import annotations

from datetime import date
from typing import TypedDict

from research_system.adapters.akshare.mapping import coerce_numeric


class Classification(TypedDict):
    security_name: object
    symbol: object
    classification_standard: object
    classification_standard_code: object
    industry_code: object
    industry_section: object
    industry_large: object
    industry_middle: object
    industry_small: object
    industry_name: object
    effective_date: str


class IndustryMetrics(TypedDict, total=False):
    industry_name: object
    industry_code: object
    industry_level: object
    data_date: str
    company_count: float | None
    included_company_count: float | None
    market_cap_yi: float | None
    net_profit_yi: float | None
    pe_weighted: float | None
    pe_median: float | None
    pe_average: float | None


class IndustryGrowth(TypedDict, total=False):
    metric: str
    value_pct: float
    current_net_profit_yi: float
    previous_net_profit_yi: float
    current_date: str | None
    comparison_date: str | None


class Segment(TypedDict):
    name: object
    value: float | None
    revenue: float | None
    profit: float | None
    gross_margin: float | None
    classification_type: str
    report_date: object
    published_at: object


# These are industry-level relationships, not claims about named suppliers or
# customers.  Every emitted row carries that scope so a report cannot present
# the deterministic taxonomy as company-specific due diligence.
_CHAIN_TAXONOMY: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "芯片设计",
        ("EDA 工具与半导体 IP", "设计服务与研发基础设施", "芯片验证"),
        ("晶圆代工", "封装测试", "消费电子、汽车电子与 AI 算力"),
    ),
    (
        "集成电路制造",
        ("半导体设备", "硅片、光刻胶与电子特气", "工艺零部件"),
        ("封装测试", "芯片设计企业", "电子与算力终端"),
    ),
    (
        "半导体",
        ("半导体材料", "核心零部件", "精密制造与检测"),
        ("晶圆制造", "封装测试", "消费电子、汽车电子与 AI 算力"),
    ),
    (
        "电子",
        ("电子材料", "芯片与元器件", "精密结构件"),
        ("消费电子", "汽车电子", "通信与工业终端"),
    ),
    (
        "专用设备",
        ("金属材料", "核心零部件", "控制与检测系统"),
        ("制造业客户", "工程服务", "设备维护与升级"),
    ),
    (
        "医药",
        ("原料药", "医药研发", "生产设备与耗材"),
        ("医院", "药店与流通商", "患者与公共卫生体系"),
    ),
    (
        "汽车",
        ("原材料", "汽车零部件", "动力与电子系统"),
        ("整车制造", "经销与售后", "终端消费者"),
    ),
    (
        "电气",
        ("有色金属", "电子元件", "机械与电气部件"),
        ("电网与电站", "工业客户", "新能源终端"),
    ),
    (
        "食品",
        ("农产品", "包装材料", "生产设备"),
        ("经销商", "商超与餐饮", "终端消费者"),
    ),
    (
        "酒",
        ("粮食与水源", "包装材料", "酿造设备"),
        ("经销商", "零售与餐饮", "终端消费者"),
    ),
    (
        "银行",
        ("存款与同业资金", "资本金", "金融基础设施"),
        ("公司客户", "零售客户", "政府与金融机构"),
    ),
)


def _standard_priority(standard: str) -> int:
    if "申银万国" in standard and "旧" not in standard:
        return 50
    if "巨潮" in standard:
        return 40
    if "证监会" in standard:
        return 30
    if "中证" in standard and "旧" not in standard:
        return 20
    return 10


def select_classifications(history: list[Classification]) -> list[Classification]:
    # The archive reader has already applied the cutoff. Keep the first row for equal dates.
    selected: dict[str, Classification] = {}
    for row in history:
        standard = str(row["classification_standard"] or "").strip()
        if not standard:
            continue
        current = selected.get(standard)
        if current is None or current["effective_date"] < row["effective_date"]:
            selected[standard] = row
    return sorted(
        selected.values(),
        key=lambda row: (_standard_priority(str(row["classification_standard"])), row["effective_date"]),
        reverse=True,
    )


def classification_evidence(
    primary: Classification, current: IndustryMetrics
) -> list[dict[str, object]]:
    evidence: list[dict[str, object]] = [
        {
            "title": "巨潮资讯上市公司行业归属变动",
            "url": "https://webapi.cninfo.com.cn/#/apiDoc",
            "date": primary["effective_date"],
            "provider": "cninfo.industry_change",
        }
    ]
    if current:
        evidence.append(
            {
                "title": "巨潮资讯行业市盈率",
                "url": "http://webapi.cninfo.com.cn/#/thematicStatistics",
                "date": current.get("data_date"),
                "provider": "cninfo.industry_pe",
            }
        )

    return evidence


def business_breakdown(rows: list[dict[str, object]]) -> list[Segment]:
    for classification in ("按产品分类", "按行业分类", "按地区分类"):
        selected = [row for row in rows if row.get("分类类型") == classification]
        if not selected:
            continue
        return [
            {
                "name": row.get("主营构成"),
                "value": coerce_numeric(row.get("收入比例")),
                "revenue": coerce_numeric(row.get("主营收入")),
                "profit": coerce_numeric(row.get("主营利润")),
                "gross_margin": coerce_numeric(row.get("毛利率")),
                "classification_type": classification,
                "report_date": row.get("report_date"),
                "published_at": row.get("published_at"),
            }
            for row in selected
            if row.get("主营构成")
        ]
    return []


def chain_roles(
    *,
    industry: str,
    as_of_date: date,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    match = next((row for row in _CHAIN_TAXONOMY if row[0] in industry), None)
    if match is None:
        return [], []

    def rows(values: tuple[str, ...]) -> list[dict[str, object]]:
        return [
            {
                "name": value,
                "scope": "industry_level",
                "basis": "dated_industry_classification_taxonomy",
                "classification": industry,
                "as_of_date": as_of_date.isoformat(),
                "company_specific": False,
            }
            for value in values
        ]

    return rows(match[1]), rows(match[2])


def segment_concentration(
    breakdown: list[Segment],
    *,
    report_date: date,
) -> dict[str, object]:
    shares = [value for row in breakdown if (value := row["value"]) is not None and 0 <= value <= 1]
    if not shares:
        return {}
    total = sum(shares)
    normalized = [share / total for share in shares] if total > 0 else []
    return {
        "metric": "business_segment_revenue_concentration",
        "segment_count": len(normalized),
        "top_segment_share": round(max(normalized), 6),
        "hhi": round(sum(share * share for share in normalized), 6),
        "report_date": report_date.isoformat(),
        "client_concentration_available": False,
        "supplier_concentration_available": False,
    }


def industry_growth(
    *,
    current: IndustryMetrics,
    previous: IndustryMetrics,
) -> IndustryGrowth:
    current_profit = coerce_numeric(current.get("net_profit_yi"))
    previous_profit = coerce_numeric(previous.get("net_profit_yi"))
    if current_profit is None or previous_profit is None or previous_profit == 0:
        return {}
    return {
        "metric": "industry_aggregate_net_profit_yoy",
        "value_pct": round((current_profit / previous_profit - 1) * 100, 2),
        "current_net_profit_yi": current_profit,
        "previous_net_profit_yi": previous_profit,
        "current_date": current.get("data_date"),
        "comparison_date": previous.get("data_date"),
    }


def industry_cycle(growth: IndustryGrowth) -> dict[str, object]:
    value = coerce_numeric(growth.get("value_pct"))
    if value is None:
        return {}
    stage = (
        "expansion"
        if value >= 10
        else "recovery"
        if value > 0
        else "contraction"
        if value <= -10
        else "stable"
    )
    return {
        "stage": stage,
        "basis": "industry_aggregate_net_profit_yoy",
        "growth_pct": value,
        "as_of_date": growth.get("current_date"),
    }
