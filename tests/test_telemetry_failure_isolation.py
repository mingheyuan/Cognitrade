"""Exporter faults must never obscure a business exception or leave the caller's scope installed."""

from __future__ import annotations

from unittest.mock import Mock, call, patch

import pytest

from research_system.runtime import event_store


def test_finalization_faults_do_not_replace_the_original_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    span = Mock()
    span.end.side_effect = RuntimeError("private-exporter-message")
    tracer = Mock()
    tracer.start_span.return_value = span
    logger = Mock()
    failure = ValueError("business error")
    with (
        patch.object(event_store, "_TELEMETRY", {"tracer": tracer, "logger": logger}),
        patch("opentelemetry.context.attach", return_value="scope"),
        patch(
            "opentelemetry.context.detach", side_effect=OSError("private-token")
        ) as detach,
    ):
        with (
            pytest.raises(ValueError) as caught,
            event_store.telemetry_span("unit", run_id="private-run") as result,
        ):
            raise failure
        event_store.telemetry_event("next")
    assert caught.value is failure
    assert result["outcome"] == "failed"
    assert result["error_type"] == "ValueError"
    detach.assert_called_once_with("scope")
    assert "cognitrade.run_id" not in logger.emit.call_args.kwargs["attributes"]
    assert "telemetry.end_span failed type=RuntimeError" in caplog.text
    assert "telemetry.detach failed type=OSError" in caplog.text
    assert "private-" not in caplog.text


def test_exporters_flush_independently_and_clear_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    logs, traces = Mock(), Mock()
    logs.force_flush.side_effect = RuntimeError("cannot flush")
    with patch.object(event_store, "_TELEMETRY", {"traces": traces, "logs": logs}):
        event_store.shutdown_telemetry()
        assert not event_store.telemetry_enabled()
        event_store.shutdown_telemetry()
    assert logs.method_calls == [call.force_flush(timeout_millis=3000)]
    assert traces.method_calls == [
        call.force_flush(timeout_millis=3000),
        call.shutdown(),
    ]
    assert "telemetry.flush_provider failed" in caplog.text


def test_aborted_configuration_still_closes_both_exporters(
    caplog: pytest.LogCaptureFixture,
) -> None:
    logs, traces = Mock(), Mock()
    logs.add_log_record_processor.side_effect = ValueError("setup")
    traces.shutdown.side_effect = RuntimeError("cleanup")
    with (
        patch.dict("os.environ", {"COGNITRADE_OTEL_ENABLED": "true"}),
        patch.object(event_store, "_TELEMETRY", {}),
        patch("opentelemetry.sdk.trace.TracerProvider", return_value=traces),
        patch("opentelemetry.sdk._logs.LoggerProvider", return_value=logs),
        patch("opentelemetry.sdk.trace.export.BatchSpanProcessor"),
        patch("opentelemetry.sdk._logs.export.BatchLogRecordProcessor"),
        patch("opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter"),
        patch("opentelemetry.exporter.otlp.proto.http._log_exporter.OTLPLogExporter"),
    ):
        assert not event_store.configure_telemetry()
        assert not event_store.telemetry_enabled()
    logs.shutdown.assert_called_once_with()
    traces.shutdown.assert_called_once_with()
    assert "telemetry.configure failed" in caplog.text
    assert "telemetry.rollback_provider failed" in caplog.text


def test_exporter_interrupt_is_not_an_ordinary_failure() -> None:
    logger = Mock()
    logger.emit.side_effect = KeyboardInterrupt
    with (
        patch.object(event_store, "_TELEMETRY", {"logger": logger}),
        pytest.raises(KeyboardInterrupt),
    ):
        event_store.telemetry_event("unit")
