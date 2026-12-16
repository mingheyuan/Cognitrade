"""Content-addressed, bounded reads of caller-supplied evidence. No I/O authority.

The caller must supply only its already verified Manifest materialization.
This class cannot resolve paths, URLs, database IDs, or retrieve newer data.
"""
from __future__ import annotations

import hashlib
import json
import re
from threading import Lock

from research_system.common.records import parse_required_list

VERSION = "frozen-reader-v1"
READ_CHARACTERS = 6000


def encoded(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _merge_spans(matches: list[dict], *, gap: int = 120) -> list[dict]:
    """Merge overlapping or adjacent search excerpts within the same document."""
    if not matches:
        return []
    ordered = sorted(matches, key=lambda row: (row["document_id"], row["start"], row["end"]))
    merged = [dict(ordered[0])]
    for item in ordered[1:]:
        prev = merged[-1]
        if item["document_id"] == prev["document_id"] and item["start"] <= prev["end"] + gap:
            # Excerpt will be re-sliced from body when merging; record merged bounds here.
            prev["end"] = max(prev["end"], item["end"])
        else:
            merged.append(dict(item))
    return merged


class FrozenDocuments:
    """Immutable bytes shared by groups; read journals belong to each session."""

    def __init__(
        self,
        entries: list[tuple[str, object]],
        *,
        input_hash: str,
        read_characters: int = READ_CHARACTERS,
        search_window_before: int = 100,
        search_window_after: int = 220,
        max_matches_per_document: int | None = None,
        max_tool_calls: int | None = None,
        enable_multi_search: bool = False,
        expose_list_tool: bool = True,
    ):
        self.read_characters = max(1, int(read_characters))
        self.search_window_before = max(0, int(search_window_before))
        self.search_window_after = max(0, int(search_window_after))
        self.max_matches_per_document = (
            max(1, int(max_matches_per_document)) if max_matches_per_document is not None else None
        )
        self.max_tool_calls = max(1, int(max_tool_calls)) if max_tool_calls is not None else None
        self.enable_multi_search = bool(enable_multi_search)
        self.expose_list_tool = bool(expose_list_tool)
        bodies, labels = {}, {}
        for label, value in entries:
            body = value if isinstance(value, str) else encoded(value)
            key = digest(body)
            bodies[key] = body
            labels.setdefault(key, []).append(label)
        self._bodies = bodies
        self._catalog = [{"id": key, "sha256": key, "characters": len(body),
                          "labels": sorted(set(labels[key]))} for key, body in sorted(bodies.items())]
        self.identity = {"version": VERSION, "input_hash": input_hash,
                         "catalog_hash": digest(encoded(self._catalog)), "documents": len(bodies)}

    def session(self):
        return FrozenReadSession(self)


class FrozenReadSession:
    def __init__(self, corpus: FrozenDocuments):
        self.corpus = corpus
        self._records = []
        self._lock = Lock()

    @property
    def tools(self):
        def spec(name, description, properties):
            return {"type": "function", "name": name, "description": description,
                    "inputSchema": {"type": "object", "properties": properties,
                                    "required": list(properties), "additionalProperties": False}}
        items = []
        if self.corpus.expose_list_tool:
            items.append(
                spec("frozen_list", "List fixed documents (8 per page); labels identify snapshots, raw text and source bindings. Never implies read coverage.",
                     {"offset": {"type": "integer", "minimum": 0}})
            )
        items.extend([
            spec("frozen_search", "Literal text search inside these fixed documents. Empty document_id searches all; at most 12 excerpts. Paginate with offset. No matches is not proof a fact is absent.",
                 {"query": {"type": "string", "minLength": 1, "maxLength": 100},
                  "document_id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}}),
            spec("frozen_read", f"Read exact character range of a fixed document (max {self.corpus.read_characters} chars). Follow next_offset for more; unread remainder stays available. Citation sources are in the document/bindings, not the document ID.",
                 {"document_id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0},
                  "length": {"type": "integer", "minimum": 1, "maximum": self.corpus.read_characters}}),
        ])
        if self.corpus.enable_multi_search:
            items.append(
                spec(
                    "frozen_search_multi",
                    "Multi-keyword OR literal search across fixed documents in one call (1-6 queries). Deduplicates overlapping spans and caps matches per document. Prefer this over repeated single-word frozen_search.",
                    {
                        "queries": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1, "maxLength": 80},
                            "minItems": 1,
                            "maxItems": 6,
                        },
                        "document_id": {"type": "string"},
                        "max_per_doc": {"type": "integer", "minimum": 1, "maximum": 4},
                    },
                )
            )
        return items

    def call(self, name: str, arguments: dict) -> dict:
        specs = {tool["name"]: tool for tool in self.tools}
        if name not in specs or not isinstance(arguments, dict):
            raise ValueError("frozen_tool_not_allowed")
        properties = specs[name]["inputSchema"]["properties"]
        if set(arguments) != set(properties):
            raise ValueError("frozen_tool_arguments_invalid")
        for key_name, spec in properties.items():
            value = arguments[key_name]
            if spec["type"] == "array":
                value = parse_required_list(value, lambda: ValueError("frozen_tool_arguments_invalid"))
                if not spec.get("minItems", 0) <= len(value) <= spec.get("maxItems", 100):
                    raise ValueError("frozen_tool_range_invalid")
                item_spec = spec.get("items") or {}
                min_len = int(item_spec.get("minLength", 1))
                max_len = int(item_spec.get("maxLength", 100))
                for element in value:
                    if type(element) is not str:
                        raise ValueError("frozen_tool_arguments_invalid")
                    if not min_len <= len(element.strip()) <= max_len:
                        raise ValueError("frozen_tool_query_invalid")
            else:
                expected = int if spec["type"] == "integer" else str
                if type(value) is not expected:
                    raise ValueError("frozen_tool_arguments_invalid")
                if expected is int and not spec.get("minimum", 0) <= value <= spec.get("maximum", 10**9):
                    raise ValueError("frozen_tool_range_invalid")
        if self.corpus.max_tool_calls is not None:
            with self._lock:
                used = len(self._records)
            if used >= self.corpus.max_tool_calls:
                return {
                    "budget_exhausted": True,
                    "remaining_tool_calls": 0,
                    "corpus_hash": self.corpus.identity["catalog_hash"],
                    "message": "已达本组工具检索预算上限，请立即基于已读冻结证据直接输出最终结构化 JSON，缺失事实按 unknown 披露。",
                }
        offset = arguments.get("offset", 0)
        key = arguments.get("document_id", "")
        if key and key not in self.corpus._bodies:
            raise ValueError("frozen_document_not_found")
        spans = []
        if name == "frozen_list":
            items = [{**item, "labels": [label[:140] for label in item["labels"][:3]],
                      "label_count": len(item["labels"])} for item in self.corpus._catalog[offset:offset + 8]]
            result = {"documents": items, "next_offset": offset + len(items)
                      if offset + len(items) < len(self.corpus._catalog) else None}
        elif name == "frozen_read":
            if not key:
                raise ValueError("frozen_document_not_found")
            body = self.corpus._bodies[key]
            if offset > len(body):
                raise ValueError("frozen_tool_range_invalid")
            end = min(offset + arguments["length"], len(body))
            spans = [{"document_id": key, "start": offset, "end": end}]
            result = {"document_id": key, "sha256": key, "start": offset, "end": end,
                      "characters": len(body), "text": body[offset:end],
                      "next_offset": end if end < len(body) else None}
        elif name == "frozen_search_multi":
            queries = [q.strip() for q in arguments["queries"]]
            max_per_doc = arguments["max_per_doc"]
            pattern = re.compile("|".join(re.escape(q) for q in queries), re.IGNORECASE)
            raw_matches = []
            for doc_id, body in self.corpus._bodies.items():
                if key and doc_id != key:
                    continue
                doc_spans = []
                for match in pattern.finditer(body):
                    start = max(0, match.start() - self.corpus.search_window_before)
                    end = min(len(body), match.end() + self.corpus.search_window_after)
                    if doc_spans and start <= doc_spans[-1]["end"] + 150:
                        doc_spans[-1]["end"] = max(doc_spans[-1]["end"], end)
                    else:
                        doc_spans.append({"document_id": doc_id, "start": start, "end": end})
                        if len(doc_spans) >= max_per_doc:
                            break
                raw_matches.extend(doc_spans)
                if len(raw_matches) >= 12:
                    raw_matches = raw_matches[:12]
                    break
            matches = [
                {
                    "document_id": sp["document_id"],
                    "sha256": sp["document_id"],
                    "start": sp["start"],
                    "end": sp["end"],
                    "text": self.corpus._bodies[sp["document_id"]][sp["start"]:sp["end"]],
                }
                for sp in raw_matches
            ]
            spans = [{"document_id": m["document_id"], "start": m["start"], "end": m["end"]} for m in matches]
            result = {
                "matches": matches,
                "matched_documents": len({m["document_id"] for m in matches}),
                "scope": "fixed_materialized_text_only_not_proof_of_absence",
            }
        else:
            query = arguments["query"]
            if not 1 <= len(query.strip()) <= 100:
                raise ValueError("frozen_tool_query_invalid")
            matches = []
            seen, more = 0, False
            pattern = re.compile(re.escape(query), re.IGNORECASE)
            merge_windows = self.corpus.search_window_before > 100 or self.corpus.search_window_after > 220
            per_doc_cap = None if key else self.corpus.max_matches_per_document
            for doc_id, body in self.corpus._bodies.items():
                if key and doc_id != key:
                    continue
                doc_count = 0
                doc_spans = []
                for match in pattern.finditer(body):
                    start = max(0, match.start() - self.corpus.search_window_before)
                    end = min(len(body), match.end() + self.corpus.search_window_after)
                    if merge_windows and doc_spans and start <= doc_spans[-1]["end"] + 120:
                        doc_spans[-1]["end"] = max(doc_spans[-1]["end"], end)
                        continue
                    seen += 1
                    if seen <= offset:
                        continue
                    if per_doc_cap is not None and doc_count >= per_doc_cap:
                        break
                    if len(matches) + len(doc_spans) >= 12 if merge_windows else len(matches) == 12:
                        more = True
                        break
                    doc_count += 1
                    span = {"document_id": doc_id, "sha256": doc_id, "start": start, "end": end}
                    if merge_windows:
                        doc_spans.append(span)
                    else:
                        matches.append({**span, "text": body[start:end]})
                        spans.append({"document_id": doc_id, "start": start, "end": end})
                if merge_windows and doc_spans:
                    for sp in doc_spans:
                        matches.append({**sp, "text": body[sp["start"]:sp["end"]]})
                        spans.append({"document_id": doc_id, "start": sp["start"], "end": sp["end"]})
                if more:
                    break
            result = {"matches": matches, "next_offset": offset + len(matches) if more else None,
                      "scope": "fixed_materialized_text_only_not_proof_of_absence"}
        result["corpus_hash"] = self.corpus.identity["catalog_hash"]
        # No text/query content in the audit trail. Response hash permits replay.
        with self._lock:
            self._records.append({"tool": name, "arguments_hash": digest(encoded(arguments)),
                                  "response_hash": digest(encoded(result)), "spans": spans})
            remaining = (
                max(0, self.corpus.max_tool_calls - len(self._records))
                if self.corpus.max_tool_calls is not None
                else None
            )
        if remaining is not None:
            result["remaining_tool_calls"] = remaining
            if remaining <= 3:
                result["budget_notice"] = "剩余检索次数有限，请尽快收敛并基于已核验事实输出最终 JSON。"
        from research_system.runtime.event_store import telemetry_event
        for span in spans:
            telemetry_event("report.document_read", attributes={
                "tool": name, "usage": "tool_returned", "document_id": span["document_id"],
                "range_start": span["start"], "range_end": span["end"],
                "corpus_hash": self.corpus.identity["catalog_hash"],
            })
        return result

    def audit(self):
        with self._lock:
            records = json.loads(encoded(self._records))
        intervals = {}
        for record in records:
            for span in record["spans"]:
                intervals.setdefault(span["document_id"], []).append((span["start"], span["end"]))
        coverage = []
        for key, spans in sorted(intervals.items()):
            merged = []
            for start, end in sorted(spans):
                if merged and start <= merged[-1][1]:
                    merged[-1][1] = max(end, merged[-1][1])
                else:
                    merged.append([start, end])
            count = sum(end - start for start, end in merged)
            coverage.append({"document_id": key, "ranges": merged, "read_characters": count,
                             "characters": len(self.corpus._bodies[key]),
                             "materialized_text_fully_read": count == len(self.corpus._bodies[key])})
        return {**self.corpus.identity, "tool_calls": len(records), "calls": records, "coverage": coverage,
                "original_document_fully_read_claimed": False}
