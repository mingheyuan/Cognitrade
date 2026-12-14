"""Offline checks of accounting, field coverage and context (no model/network)."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from research_system.runtime import event_store as otel
from research_system.runtime.providers import codex_transport as transport
from research_system.runtime.providers.errors import LLMProviderError
from research_system.runtime.providers.frozen_documents import FrozenDocuments
from domain_packs.finance_ashare.subagents.uzi_llm_support import submit_uzi_stage
from tests.codex_fakes import sdk_factory


@pytest.fixture
def telemetry(monkeypatch):
    spans, logs = InMemorySpanExporter(), InMemoryLogRecordExporter()
    traces, logger = TracerProvider(), LoggerProvider()
    traces.add_span_processor(SimpleSpanProcessor(spans))
    logger.add_log_record_processor(SimpleLogRecordProcessor(logs))
    monkeypatch.setattr(otel, "_TELEMETRY", {"tracer": traces.get_tracer("test"), "logger": logger.get_logger("test")})
    yield spans, logs
    traces.shutdown()
    logger.shutdown()


def records(telemetry, event):
    return [dict(row.log_record.attributes) for row in telemetry[1].get_finished_logs()
            if row.log_record.attributes.get("cognitrade.event") == event]


def run_codex(monkeypatch, events, *, wait=False):
    sdk = {"events": events, "wait_after_events": wait}
    monkeypatch.setattr(transport, "AsyncCodex", sdk_factory(sdk))
    monkeypatch.setattr(transport, "runtime_config", lambda cwd: {"cwd": cwd})
    return asyncio.run(transport.execute(model="offline", instructions="secret instruction",
        prompt="secret input", output_schema=None, effort=None, timeout=0.05 if wait else 2))


def usage_event(input_tokens, output_tokens):
    return ("thread/tokenUsage/updated", {"tokenUsage": {"total": {
        "inputTokens": input_tokens, "outputTokens": output_tokens,
        "cachedInputTokens": 3, "reasoningOutputTokens": 2}}})


def test_final_cumulative_tokens_counted_once_and_subsets_not_added(telemetry, monkeypatch):
    with otel.report_telemetry(run_id="report-1", request=SimpleNamespace(slots={})):
        run_codex(monkeypatch, [usage_event(10, 2), usage_event(20, 7),
            ("item/completed", {"item": {"type": "agentMessage", "text": "done"}}),
            ("turn/completed", {"turn": {"status": "completed"}})])
    report = records(telemetry, "report.generate")[0]
    assert report["cognitrade.total_tokens"] == 27
    assert report["cognitrade.input_tokens"] == 20
    assert report["cognitrade.output_tokens"] == 7
    assert report["cognitrade.cached_input_tokens"] == 3
    assert report["cognitrade.usage_complete"] is True
    assert report["cognitrade.calls"] == 1
    assert report["cognitrade.duration_seconds"] > 0
    model, root = telemetry[0].get_finished_spans()
    assert model.parent.span_id == root.context.span_id
    assert "secret" not in str(telemetry[1].get_finished_logs())


def test_timeout_tokens_are_partial_and_absent_usage_is_not_zero(telemetry, monkeypatch):
    with otel.report_telemetry(run_id="timeout", request=SimpleNamespace(slots={})):
        with pytest.raises(LLMProviderError):
            run_codex(monkeypatch, [usage_event(20, 7)], wait=True)
        with pytest.raises(LLMProviderError):
            run_codex(monkeypatch, [], wait=True)
    calls = records(telemetry, "codex.generate")
    assert [r["cognitrade.usage_state"] for r in calls] == ["partial", "unknown"]
    assert "cognitrade.total_tokens" not in calls[1]
    report = records(telemetry, "report.generate")[0]
    assert report["cognitrade.total_tokens"] == 27
    assert report["cognitrade.partial_calls"] == 1
    assert report["cognitrade.unknown_calls"] == 1
    assert report["cognitrade.usage_complete"] is False


def test_fields_cover_nested_arrays_absent_required_and_precise_provenance(telemetry):
    otel.observe_data_fields(payload={"price": 0, "listed": False, "industry": "manufacturing",
            "history": [{"close": 3}, {"close": None}, {}]},
        field_sources={"$": "vendor", "price": "exchange", "industry": {
            "origin": "profile_revision_v1", "source_snapshot_ids": ["source-1"],
            "evidence_ids": ["proof-1"], "derived_at": "2026-10-02"}},
        attributes={"snapshot_id": "snapshot-1", "origin": "provider", "availability": "available"},
        required_fields=("unreturned",), row_requirements=(SimpleNamespace(path="history", item_required_keys=("close",)),),
        evidence=[{"provider": "vendor", "source_url": "https://user:secret@example.com/facts?token=secret#secret"}])
    fields = {r["cognitrade.field_path"]: r for r in records(telemetry, "data.field")}
    assert fields["price"]["cognitrade.data_missing"] is False
    assert fields["listed"]["cognitrade.data_missing"] is False
    assert fields["industry"]["cognitrade.origin_type"] == "derived"
    assert fields["price"]["cognitrade.provider"] == "exchange"
    assert fields["history.*.close"]["cognitrade.value_count"] == 3
    assert fields["history.*.close"]["cognitrade.missing_count"] == 2
    assert fields["unreturned"]["cognitrade.field_state"] == "absent"
    source = records(telemetry, "data.source")[0]
    assert source["cognitrade.source_url"] == "https://example.com/facts"
    assert "manufacturing" not in str(telemetry[1].get_finished_logs())
    assert "secret" not in str(telemetry[1].get_finished_logs())


def test_verified_empty_is_distinct_from_missing_metadata(telemetry):
    otel.observe_data_fields(payload={"events": [], "name": None}, field_sources={},
        attributes={"availability": "verified_empty"}, required_fields=("symbol",),
        allowed_empty_fields={"events": "ingestion_query_proof"})
    fields = {r["cognitrade.field_path"]: r for r in records(telemetry, "data.field")}
    assert fields["events"]["cognitrade.field_status"] == "allowed_empty"
    assert fields["events"]["cognitrade.data_missing"] is False
    assert fields["name"]["cognitrade.field_status"] == "unknown_empty"
    assert fields["name"]["cognitrade.data_missing"] is False
    assert fields["symbol"]["cognitrade.data_missing"] is True


def test_diagnostic_fields_remain_visible_without_creating_business_gaps(telemetry):
    request = SimpleNamespace(slots={"snapshots": [{"snapshot_id": "snapshot-1", "dimension": "0_basic", "facts": {
        "_uzi_raw_result": {"data": {"name": "company", "price": None, "volume": 0}, "error": None, "source": ""},
        "_uzi_execution": {"error": "private failure text"}, "availability": "available"}}]})
    with otel.report_telemetry(run_id="report-1", request=request):
        pass
    fields = {r["cognitrade.field_path"]: r for r in records(telemetry, "data.field")}
    error = fields["_uzi_raw_result.error"]
    assert error["cognitrade.field_role"] == "diagnostic"
    assert error["cognitrade.field_state"] == "empty"
    assert error["cognitrade.empty_count"] == 1
    assert error["cognitrade.missing_count"] == 0
    assert error["cognitrade.data_missing"] is False
    assert fields["_uzi_raw_result.source"]["cognitrade.field_role"] == "metadata"
    assert fields["_uzi_raw_result.data.price"]["cognitrade.data_missing"] is True
    assert fields["_uzi_raw_result.data.volume"]["cognitrade.data_missing"] is False
    assert records(telemetry, "report.generate")[0]["cognitrade.missing_input_field_count"] == 1
    assert "private failure text" not in str(telemetry[1].get_finished_logs())


def test_historical_disclosure_is_not_derived_business_data(telemetry):
    from research_system.market_data.ingestion import observe_snapshot
    snapshot = SimpleNamespace(id="gap", content_hash="hash", dimension="0_basic", symbol="TEST",
        as_of_date="2026-10-02", status="data_gap", origin="derived", collection_task_id="task-1",
        source_version="cognitrade-historical-disclosure-v1", validation_json={},
        payload_json={"availability": "historically_unavailable", "reason_code": "unavailable",
                      "message": "", "excluded_from_scoring": True},
        field_sources_json={"$": "cognitrade.historical.0_basic"},
        query_manifest_json={"pit_mode": "historical_unavailable_disclosure"})
    registry = SimpleNamespace(get=lambda dimension: SimpleNamespace(required_fields=("price",), field_value_requirements=()))
    observe_snapshot(snapshot, registry=registry)
    fields = {r["cognitrade.field_path"]: r for r in records(telemetry, "data.field")}
    assert fields["message"]["cognitrade.record_kind"] == "gap_disclosure"
    assert fields["message"]["cognitrade.field_role"] == "metadata"
    assert fields["message"]["cognitrade.data_missing"] is False
    assert fields["price"]["cognitrade.field_role"] == "data"
    assert fields["price"]["cognitrade.data_missing"] is True
    assert records(telemetry, "data.snapshot")[0]["cognitrade.missing_field_count"] == 2  # Native name and price.


def test_parallel_reports_and_reused_worker_context_do_not_mix(telemetry):
    def model(tokens):
        with otel.telemetry_span("codex.generate") as observation:
            otel.record_codex_usage({"status": "completed", "usage": {"total": {
                "inputTokens": tokens, "outputTokens": 1}}}, observation)
    with ThreadPoolExecutor(max_workers=3) as workers:
        def report(identifier, tokens):
            with otel.report_telemetry(run_id=identifier, request=SimpleNamespace(slots={})):
                futures = [submit_uzi_stage(workers, model, tokens) for _ in range(4)]
                for future in futures:
                    future.result()
        with ThreadPoolExecutor(max_workers=2) as reports:
            list(reports.map(lambda pair: report(*pair), [("a", 10), ("b", 100)]))
        workers.submit(model, 999).result()  # Outside either report; must not inherit context.
    summaries = {r["cognitrade.run_id"]: r for r in records(telemetry, "report.generate")}
    assert summaries["a"]["cognitrade.total_tokens"] == 44
    assert summaries["b"]["cognitrade.total_tokens"] == 404
    assert "cognitrade.run_id" not in records(telemetry, "codex.generate")[-1]
    spans = telemetry[0].get_finished_spans()
    roots = {s.attributes["cognitrade.run_id"]: s for s in spans if s.name == "report.generate"}
    for span in spans:
        if span.name == "codex.generate" and "cognitrade.run_id" in span.attributes:
            assert span.parent.span_id == roots[span.attributes["cognitrade.run_id"]].context.span_id


def test_document_reads_and_report_inputs_are_different_usage_evidence(telemetry):
    request = SimpleNamespace(slots={"snapshots": [{"snapshot_id": "snapshot-1", "facts": {"price": 5},
        "field_sources": {"$": "vendor"}}], "report_data_manifest": {"manifest_id": "manifest-1",
        "input_preflight": {"stocks": [{"symbol": "TEST", "evidence_gaps": [
            {"dimension": "financial", "reason_code": "research_source_unavailable"}]}]}}})
    corpus = FrozenDocuments([("price", "private value")], input_hash="frozen")
    session = corpus.session()
    with otel.report_telemetry(run_id="report-1", request=request):
        listing = session.call("frozen_list", {"offset": 0})
        assert not records(telemetry, "report.document_read")
        key = listing["documents"][0]["id"]
        session.call("frozen_read", {"document_id": key, "offset": 0, "length": 4})
        otel.observe_report_gaps("TEST", {"tasks": [{"dim": "financial", "field": "revenue", "status": "acknowledged"}]})
    assert records(telemetry, "report.input")[0]["cognitrade.usage"] == "report_input"
    assert records(telemetry, "report.input_gap")[0]["cognitrade.gap_reason"] == "research_source_unavailable"
    assert records(telemetry, "report.document_read")[0]["cognitrade.usage"] == "tool_returned"
    assert records(telemetry, "report.generate")[0]["cognitrade.reported_gap_count"] == 1
    assert "private value" not in str(telemetry[1].get_finished_logs())


def test_disabled_and_broken_exporter_do_not_change_business_result(monkeypatch):
    monkeypatch.setattr(otel, "_TELEMETRY", {})
    monkeypatch.delenv("COGNITRADE_OTEL_ENABLED", raising=False)
    assert otel.configure_telemetry() is False
    with otel.report_telemetry(run_id="disabled", request=SimpleNamespace(slots={})):
        otel.observe_data_fields(payload={"x": 1}, field_sources={}, attributes={})
    class Broken:
        def emit(self, **kwargs):
            raise RuntimeError("offline")
        def start_span(self, *args):
            raise RuntimeError("offline")
    monkeypatch.setattr(otel, "_TELEMETRY", {"tracer": Broken(), "logger": Broken()})
    with otel.telemetry_span("test"):
        otel.telemetry_event("test")
    with pytest.raises(ValueError, match="business"):
        with otel.telemetry_span("test"):
            raise ValueError("business")


def test_snapshot_hook_covers_series_and_derived_lineage(telemetry):
    from research_system.market_data.ingestion import observe_snapshot
    snapshot = SimpleNamespace(id="derived", content_hash="hash", dimension="0_basic", symbol="TEST",
        as_of_date="2026-10-02", status="available", origin="derived", collection_task_id="task-1",
        source_version="v1", validation_json={}, payload_json={"price": 2},
        field_sources_json={"$": "vendor", "price": "exchange"}, query_manifest_json={
            "company_profile_revision": {"version": "v1", "input_snapshot_id": "original",
                "input_snapshot_hash": "original-hash", "source_snapshot_inputs": [
                    {"snapshot_id": "source", "snapshot_hash": "source-hash"}]}})
    registry = SimpleNamespace(get=lambda dimension: SimpleNamespace(required_fields=(), field_value_requirements=()))
    observe_snapshot(snapshot, registry=registry, usage="ingestion_validated", series=[
        SimpleNamespace(series_key="daily_price", value={"close": 1, "volume": None}),
        SimpleNamespace(series_key="daily_price", value={"close": 2})])
    lineage = records(telemetry, "data.lineage")
    assert {r["cognitrade.input_snapshot_id"] for r in lineage} == {"original", "source"}
    fields = {r["cognitrade.field_path"]: r for r in records(telemetry, "data.field")}
    assert fields["price"]["cognitrade.origin_type"] == "direct"
    assert fields["_series_points.*.volume"]["cognitrade.missing_count"] == 0
    assert fields["_series_points.*.volume"]["cognitrade.unknown_empty_count"] == 1
    assert fields["_series_points.*.volume"]["cognitrade.value_count"] == 1


def test_sdk_reader_thread_keeps_report_and_trace_context(telemetry):
    from research_system.runtime.providers.codex_frozen_tools import FrozenToolBridge, install_handler
    corpus = FrozenDocuments([("document", "private data")], input_hash="frozen")
    session = corpus.session()
    key = session.call("frozen_list", {"offset": 0})["documents"][0]["id"]
    client = SimpleNamespace(_client=SimpleNamespace(_sync=SimpleNamespace()))
    bridge = FrozenToolBridge(session, lambda: None)
    bridge.thread_id = "thread-1"
    with otel.report_telemetry(run_id="reader-thread", request=SimpleNamespace(slots={})):
        install_handler(client, bridge)
        with ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(client._client._sync._approval_handler, "item/tool/call", {
                "threadId": "thread-1", "callId": "read-1", "tool": "frozen_read",
                "arguments": {"document_id": key, "offset": 0, "length": 4}}).result()
        assert result["success"] is True
    assert records(telemetry, "report.document_read")[0]["cognitrade.run_id"] == "reader-thread"
    root = telemetry[0].get_finished_spans()[0]
    read = next(row.log_record for row in telemetry[1].get_finished_logs()
                if row.log_record.attributes.get("cognitrade.event") == "report.document_read")
    assert read.span_id == root.context.span_id


def test_real_otlp_http_export_flushes_logs_and_spans(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    payloads = {}
    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            payloads[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        def log_message(self, *args):
            pass
    receiver = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = Thread(target=receiver.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(otel, "_TELEMETRY", {})
    monkeypatch.setenv("COGNITRADE_OTEL_ENABLED", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{receiver.server_port}")
    try:
        assert otel.configure_telemetry()
        with otel.telemetry_span("report.generate", run_id="otlp-test"):
            otel.telemetry_event("data.field", attributes={"field_path": "close", "data_missing": False})
        otel.shutdown_telemetry()
        logs = ExportLogsServiceRequest.FromString(payloads["/v1/logs"])
        spans = ExportTraceServiceRequest.FromString(payloads["/v1/traces"])
        span = spans.resource_spans[0].scope_spans[0].spans[0]
        rows = logs.resource_logs[0].scope_logs[0].log_records
        assert len(rows) == 3
        assert all(row.trace_id == span.trace_id and row.span_id == span.span_id for row in rows)
    finally:
        receiver.shutdown()
        receiver.server_close()
        thread.join(timeout=2)
