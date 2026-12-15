from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from datetime import date, timedelta
from typing import TYPE_CHECKING, TypedDict, cast

import akshare as ak
import requests

from research_system.adapters.akshare import queries
from research_system.adapters.akshare.mapping import normalize_row
from research_system.adapters.akshare.queries import TABLE_ERRORS, record_table_failure
from research_system.adapters.vendors.akshare_utils import call_with_retry

if TYPE_CHECKING:
    from pandas import DataFrame


class _Match(TypedDict):
    matched_keyword: str
    matched_terms: list[str]
    match_scope: str


def _parse_text(value: object) -> str:
    return str(value or "")


def _parse_research_listing(payload: object, code: str, start: date, as_of: date) -> list[dict[str, object]]:
    match payload:
        case dict() as response if isinstance(response.get("data"), list):
            rows = response["data"]
        case _:
            raise ValueError("research_listing_response_invalid")
    if not rows and response.get("hits") != 0:
        raise ValueError("research_listing_empty_without_zero_count")
    result: list[dict[str, object]] = []
    for row in rows:
        match row:
            case dict():
                result.append(_parse_report(row, code, start, as_of))
            case _:
                raise ValueError("research_listing_row_invalid")
    return result


def _parse_report(row: dict[str, object], code: str, start: date, as_of: date) -> dict[str, object]:
    try:
        published = date.fromisoformat(_parse_text(row.get("publishDate"))[:10])
    except ValueError as exc:
        raise ValueError("research_listing_date_missing") from exc
    doc_id = _parse_text(row.get("infoCode"))
    if _parse_text(row.get("stockCode")) != code or not start <= published <= as_of:
        raise ValueError("research_listing_outside_requested_scope")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", doc_id) or not row.get("title"):
        raise ValueError("research_listing_document_identity_missing")
    return {
        "股票代码": code,
        "股票简称": row.get("stockName"),
        "报告名称": row["title"],
        "机构": row.get("orgSName"),
        "东财评级": row.get("emRatingName"),
        "日期": published.isoformat(),
        "published_at": published.isoformat(),
        "source_document_id": doc_id,
        "报告PDF链接": f"https://pdf.dfcfw.com/pdf/H3_{doc_id}_1.pdf",
    }


def _add_symbols(symbols: list[str], rows: Sequence[dict[str, object]], key: str) -> None:
    for row in rows:
        name = _parse_text(row.get("name")).strip()
        code = _parse_text(row.get(key)).strip()
        if name or code:
            symbols.append(f"{name}({code})" if name and code else name or code)


def _titles(rows: Sequence[dict[str, object]], keys: tuple[str, ...], keywords: Counter[str]) -> list[str]:
    titles = []
    for row in rows:
        title = _parse_text(next((row[k] for k in keys if row.get(k)), None)).strip()
        if title:
            titles.append(title)
            keywords.update(_extract_keywords(title))
    return titles


def _extract_keywords(text: str) -> list[str]:
    normalized = str(text).strip()
    if not normalized:
        return []
    candidates = [
        "创新药",
        "减肥药",
        "AI",
        "算力",
        "机器人",
        "订单",
        "业绩",
        "盈利",
        "回暖",
        "恢复",
        "增长",
        "催化",
        "集采",
        "注册证书",
        "临床试验",
        "政府补助",
        "复牌",
        "终止",
        "控制权",
        "出海",
        "CDMO",
        "CRO",
        "合作",
        "授权",
    ]
    hits = [keyword for keyword in candidates if keyword in normalized]
    if hits:
        return hits
    return [normalized[:12]]


class AkShareCatalystAdapter:
    vendor_name = "akshare"

    def get_symbol_news(self, *, symbol: str, limit: int = 3) -> list[dict[str, object]]:
        news_df = call_with_retry(lambda: ak.stock_news_em(symbol=symbol), retries=2, delay_seconds=0.5)
        return [normalize_row(item) for item in news_df.head(limit).to_dict("records")]

    def get_symbol_research_reports(
        self, *, symbol: str, limit: int = 3, as_of_date: date | None = None
    ) -> list[dict[str, object]]:
        from research_system.contracts.instruments import StockIdentityResolver

        code = StockIdentityResolver().resolve_stock(symbol).code
        if as_of_date is not None:
            return self._historical_research_reports(code, as_of_date, limit=limit)
        report_df = call_with_retry(
            lambda: ak.stock_research_report_em(symbol=code), retries=2, delay_seconds=0.5
        )
        return [normalize_row(item) for item in report_df.head(limit).to_dict("records")]

    @staticmethod
    def _historical_research_reports(code: str, as_of: date, *, limit: int) -> list[dict[str, object]]:
        """Query the source period, not today's first N reports then filter.

        Same public endpoint as AkShare and the document archive. Preserve
        document identity; today's rolling EPS forecasts are not historical
        report facts and are deliberately not imported into this listing.
        """
        start = as_of - timedelta(days=365)
        response = requests.get(
            "https://reportapi.eastmoney.com/report/list",
            params={
                "industryCode": "*",
                "industry": "*",
                "rating": "*",
                "ratingChange": "*",
                "beginTime": start.isoformat(),
                "endTime": as_of.isoformat(),
                "pageSize": str(max(1, min(int(limit), 50))),
                "pageNo": "1",
                "qType": "0",
                "code": code,
            },
            timeout=(10, 20),
        )
        try:
            response.raise_for_status()
            payload = response.json()
        finally:
            response.close()
        result = _parse_research_listing(payload, code, start, as_of)
        return result[: max(1, min(int(limit), 50))]

    def get_theme_news(
        self, *, theme: str, constituents: list[dict[str, object]], limit: int = 6
    ) -> list[dict[str, object]]:
        theme_token = str(theme).strip()
        if not theme_token:
            return []

        try:
            main_df = queries.call_with_retry(ak.stock_news_main_cx, retries=2, delay_seconds=0.5)
        except TABLE_ERRORS as exc:
            record_table_failure("theme_news", exc)
            main_df = None

        news_items: list[dict[str, object]] = []
        if main_df is not None and not main_df.empty:
            for row in main_df.to_dict("records"):
                normalized = normalize_row(row)
                summary = _parse_text(normalized.get("summary"))
                tag = _parse_text(normalized.get("tag"))
                if theme_token in summary or theme_token in tag:
                    news_items.append(
                        {
                            "source_type": "theme_main_news",
                            "matched_on": "theme",
                            **normalized,
                        }
                    )
                    if len(news_items) >= limit:
                        break

        if len(news_items) >= limit:
            return news_items[:limit]

        return self._add_constituent_news(news_items, theme_token, constituents, limit)

    def _add_constituent_news(
        self,
        news_items: list[dict[str, object]],
        theme_token: str,
        constituents: list[dict[str, object]],
        limit: int,
    ) -> list[dict[str, object]]:
        seen_links = {_parse_text(item.get("url") or item.get("新闻链接")) for item in news_items}
        for item in constituents[:5]:
            symbol = _parse_text(item.get("code")).strip()
            name = _parse_text(item.get("name")).strip()
            if not symbol:
                continue
            try:
                symbol_news = self.get_symbol_news(symbol=symbol, limit=3)
            except TABLE_ERRORS as exc:
                record_table_failure("symbol_news", exc)
                continue
            for news in symbol_news:
                title = _parse_text(news.get("新闻标题"))
                content = _parse_text(news.get("新闻内容"))
                link = _parse_text(news.get("新闻链接"))
                if (
                    theme_token not in title
                    and theme_token not in content
                    and name not in title
                    and name not in content
                ):
                    continue
                if link and link in seen_links:
                    continue
                seen_links.add(link)
                news_items.append(
                    {
                        "source_type": "constituent_news",
                        "matched_on": name if name and name in title + content else theme_token,
                        "symbol": symbol,
                        "name": name,
                        **news,
                    }
                )
                if len(news_items) >= limit:
                    return news_items[:limit]

        return news_items[:limit]

    def get_policy_signals(
        self,
        *,
        theme: str,
        constituents: list[dict[str, object]] | None = None,
        limit: int = 6,
    ) -> list[dict[str, object]]:
        if constituents is None:
            constituents = []
        theme_terms = self._theme_terms(theme)

        try:
            main_df = queries.call_with_retry(ak.stock_news_main_cx, retries=2, delay_seconds=0.5)
        except TABLE_ERRORS as exc:
            record_table_failure("policy_news", exc)
            main_df = None

        if main_df is None or main_df.empty:
            return []

        raw_signals: list[dict[str, object]] = []
        seen_links: set[str] = set()
        self._select_policy_rows(main_df, theme, theme_terms, constituents, raw_signals, seen_links)
        raw_signals.sort(
            key=lambda item: (
                int(cast(int, item["policy_priority"]) or 0),
                self._policy_time_score(_parse_text(item.get("tag")), _parse_text(item.get("summary"))),
                len(_parse_text(item.get("summary"))),
            ),
            reverse=True,
        )
        return raw_signals[:limit]

    def _select_policy_rows(
        self,
        main_df: DataFrame,
        theme: str,
        theme_terms: list[str],
        constituents: list[dict[str, object]],
        raw_signals: list[dict[str, object]],
        seen_links: set[str],
    ) -> None:
        for row in main_df.to_dict("records"):
            normalized = normalize_row(row)
            summary = _parse_text(normalized.get("summary")).strip()
            tag = _parse_text(normalized.get("tag")).strip()
            link = _parse_text(normalized.get("url")).strip()
            if not summary or (link and link in seen_links):
                continue

            match_info = self._match_policy_signal(
                theme=theme,
                theme_terms=theme_terms,
                constituents=constituents,
                summary=summary,
                tag=tag,
            )
            if match_info is None:
                continue

            policy_type = self._classify_policy_signal(summary, tag)
            priority = self._policy_priority(
                theme=theme,
                summary=summary,
                tag=tag,
                matched_terms=match_info["matched_terms"],
                policy_type=policy_type,
            )
            if priority < 3:
                continue

            seen_links.add(link)
            raw_signals.append(
                {
                    "source_type": "policy_signal",
                    "policy_type": policy_type,
                    "policy_priority": priority,
                    "matched_keyword": match_info["matched_keyword"],
                    "matched_terms": match_info["matched_terms"],
                    "match_scope": match_info["match_scope"],
                    **normalized,
                }
            )

    def get_regulatory_signals(
        self,
        *,
        theme: str,
        constituents: list[dict[str, object]],
        limit: int = 8,
        as_of_date: date | None = None,
        diagnostics: list[dict[str, object]] | None = None,
    ) -> list[dict[str, object]]:
        scopes = self._disclosure_scopes(theme, constituents, as_of_date)
        raw_signals: list[dict[str, object]] = []
        seen_links: set[str] = set()
        end_date = as_of_date or date.today()
        start_date = end_date - timedelta(days=30)

        for requested_code, keyword in scopes:
            diagnostic = {
                "source_id": "cninfo",
                "symbol": requested_code or None,
                "keyword": keyword,
                "query_window": {"start": start_date.isoformat(), "end": end_date.isoformat()},
            }

            def fetch_disclosures(keyword: str = keyword, requested_code: str = requested_code) -> DataFrame:
                return ak.stock_zh_a_disclosure_report_cninfo(
                    symbol=requested_code,
                    market="沪深京",
                    keyword=keyword,
                    category="日常经营",
                    start_date=start_date.strftime("%Y%m%d"),
                    end_date=end_date.strftime("%Y%m%d"),
                )

            try:
                df = call_with_retry(fetch_disclosures, retries=2, delay_seconds=0.5)
            except TABLE_ERRORS as exc:
                record_table_failure("regulatory_disclosures", exc)
                if diagnostics is not None:
                    diagnostics.append(
                        {**diagnostic, "status": "provider_unavailable", **describe_disclosure_error(exc)}
                    )
                continue
            if df.empty:
                if diagnostics is not None:
                    diagnostics.append(
                        {**diagnostic, "status": "no_data", "result_count": 0, "matched_count": 0}
                    )
                continue
            matched_before = len(raw_signals)
            self._select_disclosures(df, theme, constituents, keyword, seen_links, raw_signals)
            if diagnostics is not None:
                diagnostics.append(
                    {
                        **diagnostic,
                        "status": "available",
                        "result_count": len(df),
                        "matched_count": len(raw_signals) - matched_before,
                    }
                )

        raw_signals.sort(
            key=lambda item: (
                cast(int, item["signal_priority"]),
                _parse_text(item.get("公告时间")),
            ),
            reverse=True,
        )
        return raw_signals[:limit]

    def _disclosure_scopes(
        self, theme: str, constituents: list[dict[str, object]], as_of_date: date | None
    ) -> list[tuple[str, str]]:
        keyword_candidates = self._disclosure_keywords(theme)
        codes = list(
            dict.fromkeys(
                _parse_text(item.get("code"))
                for item in constituents
                if re.fullmatch(r"\d{6}", _parse_text(item.get("code")))
            )
        )
        # A historical single-stock request must not scan the whole market
        # using its orchestration instruction as a keyword.
        return (
            [(code, "") for code in codes[:10]]
            if as_of_date is not None and codes
            else [("", keyword) for keyword in keyword_candidates if keyword]
        )

    def _select_disclosures(
        self,
        df: DataFrame,
        theme: str,
        constituents: list[dict[str, object]],
        keyword: str,
        seen_links: set[str],
        raw_signals: list[dict[str, object]],
    ) -> None:
        for row in df.to_dict("records"):
            normalized = normalize_row(row)
            title = self._strip_markup(_parse_text(normalized.get("公告标题")))
            name = self._strip_markup(_parse_text(normalized.get("简称")))
            symbol = _parse_text(normalized.get("代码")).strip()
            link = _parse_text(normalized.get("公告链接"))
            if not title or (link and link in seen_links):
                continue
            if not self._matches_theme_or_constituent(
                theme=theme,
                title=title,
                name=name,
                symbol=symbol,
                constituents=constituents,
            ):
                continue
            signal_type = self._classify_regulatory_signal(title)
            priority = self._regulatory_priority(signal_type, title)
            if priority < 3:
                continue
            seen_links.add(link)
            raw_signals.append(
                {
                    "source_type": "regulatory_signal",
                    "matched_keyword": keyword,
                    "signal_type": signal_type,
                    "signal_priority": priority,
                    "代码": symbol,
                    "简称": name,
                    "公告标题": title,
                    "公告时间": normalized.get("公告时间"),
                    "公告链接": link,
                }
            )

    def build_catalyst_digest(
        self,
        *,
        theme: str,
        constituents: list[dict[str, object]],
        catalyst_samples: list[dict[str, object]],
        theme_news: list[dict[str, object]],
        policy_signals: list[dict[str, object]] | None = None,
        regulatory_signals: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        policies = policy_signals if policy_signals is not None else []
        notices = regulatory_signals if regulatory_signals is not None else []
        keywords: Counter[str] = Counter()
        representatives: list[str] = []
        news_titles = _titles(theme_news[:4], ("summary", "新闻标题"), keywords)
        _add_symbols(representatives, theme_news[:4], "symbol")
        policy_titles = _titles(policies[:3], ("summary",), keywords)
        policy_types = Counter(
            name for row in policies[:3] if (name := _parse_text(row.get("policy_type")).strip())
        )
        regulatory_titles = _titles(notices[:3], ("公告标题",), keywords)
        report_titles: list[str] = []
        report_count = 0
        _add_symbols(representatives, catalyst_samples, "symbol")
        for sample in catalyst_samples:
            reports = cast(list[dict[str, object]] | None, sample.get("recent_reports"))
            if reports:
                recent = reports[:2]
                report_count += len(recent)
                report_titles.extend(_titles(recent, ("报告名称",), keywords))
        if not representatives:
            _add_symbols(representatives, constituents[:3], "code")
        return {
            "theme": theme,
            "headline_count": len(theme_news),
            "report_count": report_count,
            "policy_signal_count": len(policies),
            "regulatory_signal_count": len(notices),
            "top_news_titles": news_titles,
            "top_report_titles": report_titles[:4],
            "top_policy_titles": policy_titles,
            "top_regulatory_titles": regulatory_titles,
            "policy_signal_types": [name for name, _ in policy_types.most_common(3)],
            "representative_symbols": list(dict.fromkeys(representatives))[:5],
            "catalyst_keywords": [item for item, _ in keywords.most_common(8)],
        }

    def _theme_terms(self, theme: str) -> list[str]:
        theme = str(theme).strip()
        mapping = {
            "创新药": [
                "创新药",
                "创新药企",
                "新药",
                "药品",
                "医药",
                "临床",
                "药监",
                "医保",
                "集采",
                "出海",
                "授权",
                "BD",
            ],
            "医疗器械": ["医疗器械", "器械", "耗材", "注册证", "医疗设备", "集采"],
            "医疗服务": ["医疗服务", "医院", "诊疗", "医保", "医疗"],
        }
        terms = mapping.get(theme, [theme])
        return [term for term in terms if term]

    def _policy_keywords(self, theme: str) -> list[str]:
        mapping = {
            "创新药": ["创新药", "医药", "药品", "医保", "药监", "集采", "出海", "授权", "合作", "临床"],
            "医疗器械": ["医疗器械", "器械", "医疗", "注册证", "集采"],
            "医疗服务": ["医疗服务", "医疗", "医保", "医院", "诊疗"],
        }
        return mapping.get(theme, [theme, "政策", "产业"])

    def _disclosure_keywords(self, theme: str) -> list[str]:
        mapping = {
            "创新药": ["药品", "医药", "临床试验", "注册证书", "创新"],
            "医疗器械": ["医疗", "器械", "注册证", "备案"],
            "医疗服务": ["医疗", "服务", "医院", "诊疗"],
        }
        return mapping.get(theme, [theme, "经营"])

    def _match_policy_signal(
        self,
        *,
        theme: str,
        theme_terms: list[str],
        constituents: list[dict[str, object]],
        summary: str,
        tag: str,
    ) -> _Match | None:
        text = f"{tag} {summary}"
        matched_terms: list[str] = []
        matched_scope = "broad"

        matched_terms.extend(term for term in self._policy_keywords(theme) if term and term in text)

        for term in theme_terms:
            if term and term in text:
                matched_terms.append(term)
                matched_scope = "theme"

        for item in constituents[:10]:
            name = _parse_text(item.get("name")).strip()
            code = _parse_text(item.get("code")).strip()
            if name and name in text:
                matched_terms.append(name)
                matched_scope = "constituent"
            if code and code in text:
                matched_terms.append(code)
                matched_scope = "constituent"

        matched_terms = list(dict.fromkeys(matched_terms))
        if not matched_terms:
            return None

        if any(noise in text for noise in self._policy_noise_keywords()):
            return None

        if not self._is_theme_relevant_policy_text(theme=theme, text=text, matched_terms=matched_terms):
            return None

        return {
            "matched_keyword": matched_terms[0],
            "matched_terms": matched_terms[:5],
            "match_scope": matched_scope,
        }

    def _is_theme_relevant_policy_text(self, *, theme: str, text: str, matched_terms: list[str]) -> bool:
        text = str(text)
        if theme and theme in text:
            return True
        if any(
            term in text
            for term in (
                "创新药",
                "新药",
                "药品",
                "医药",
                "临床",
                "药监",
                "医保",
                "集采",
                "出海",
                "授权",
                "BD",
                "CRO",
                "CDMO",
            )
        ):
            return True
        return any(
            term in matched_terms
            for term in (
                "创新药",
                "新药",
                "药品",
                "医药",
                "医保",
                "药监",
                "集采",
                "出海",
                "授权",
                "合作",
                "临床",
            )
        )

    def _policy_noise_keywords(self) -> tuple[str, ...]:
        return (
            "住房",
            "楼市",
            "房地产",
            "住宅",
            "公积金",
            "货币政策",
            "利率路径",
            "主权债",
            "汇率",
            "铁矿石",
            "白银",
            "航空业",
            "文旅",
            "OpenAI",
            "芯片",
            "食品和药品",
        )

    def _classify_policy_signal(self, summary: str, tag: str) -> str:
        text = f"{tag} {summary}"
        if any(keyword in text for keyword in ("医保", "药监", "集采", "审批", "审评", "注册", "指南")):
            return "regulation_policy"
        if any(keyword in text for keyword in ("出海", "订单", "合作", "授权", "BD", "海外")):
            return "industry_development"
        if any(keyword in text for keyword in ("投融资", "融资", "并购", "产业链")):
            return "industry_capital"
        return "theme_policy"

    def _policy_priority(
        self,
        *,
        theme: str,
        summary: str,
        tag: str,
        matched_terms: list[str],
        policy_type: str,
    ) -> int:
        text = f"{tag} {summary}"
        score = 0

        if theme and theme in text:
            score += 3
        if any(term in text for term in matched_terms):
            score += 2
        if any(term in text for term in ("创新药", "新药", "医药", "药品", "临床", "药监", "医保", "集采")):
            score += 2
        if any(term in text for term in ("出海", "海外", "授权", "合作", "BD", "订单")):
            score += 2
        if any(term in text for term in ("政策", "监管", "指南", "审批", "审评", "准入", "支付")):
            score += 1

        type_bonus = {
            "regulation_policy": 2,
            "industry_development": 2,
            "industry_capital": 1,
            "theme_policy": 0,
        }
        score += type_bonus[policy_type]

        if "周刊提前读" in tag:
            score += 1

        return score

    def _policy_time_score(self, tag: str, summary: str) -> int:
        score = 0
        if "周刊提前读" in tag:
            score += 2
        if "研报精华" in tag:
            score += 1
        if "市场动态" in tag:
            score += 1
        if any(term in summary for term in ("近期", "最新", "下一程", "应对", "趋势")):
            score += 1
        return score

    def _classify_regulatory_signal(self, title: str) -> str:
        rules = [
            ("注册证书", "registration"),
            ("注册批件", "registration"),
            ("临床试验", "clinical"),
            ("IND", "clinical"),
            ("政府补助", "subsidy"),
            ("合作", "partnership"),
            ("授权", "partnership"),
            ("许可", "partnership"),
            ("股权", "equity"),
            ("控制权", "control"),
            ("自愿披露", "voluntary_disclosure"),
        ]
        for keyword, label in rules:
            if keyword in title:
                return label
        return "business_disclosure"

    def _regulatory_priority(self, signal_type: str, title: str) -> int:
        if any(noise in title for noise in ("H股公告-翌日披露报表", "董事会", "股东会", "章程", "工商变更")):
            return 0
        priority_map = {
            "registration": 5,
            "clinical": 5,
            "partnership": 4,
            "subsidy": 3,
            "control": 3,
            "equity": 2,
            "voluntary_disclosure": 2,
            "business_disclosure": 1,
        }
        return priority_map.get(signal_type, 1)

    def _matches_theme_or_constituent(
        self,
        *,
        theme: str,
        title: str,
        name: str,
        symbol: str,
        constituents: list[dict[str, object]],
    ) -> bool:
        if theme and theme in title:
            return True
        for item in constituents[:10]:
            constituent_name = _parse_text(item.get("name")).strip()
            constituent_symbol = _parse_text(item.get("code")).strip()
            if constituent_name and constituent_name in title:
                return True
            if constituent_symbol and constituent_symbol == symbol:
                return True
            if constituent_name and constituent_name == name:
                return True
        return False

    def _strip_markup(self, value: str) -> str:
        return re.sub(r"</?em>", "", value)


def describe_disclosure_error(exc: Exception) -> dict[str, str]:
    """Keep useful failure details without query strings or credentials."""
    message = re.sub(r"https?://[^\s]+", "[upstream URL]", " ".join(str(exc).split()))
    message = re.sub(
        r"(?i)(api[_-]?key|token|authorization|cookie|password)[\"']*\s*[:=].*", r"\1=[redacted]", message
    )
    return {"error_type": type(exc).__name__, "error_message": message[:320]}
