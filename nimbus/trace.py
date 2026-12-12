import json
import os
import re
import time
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from .common import canonical

SECRET = re.compile(r"(?i)(bearer\s+|(?:password|token|пароль|токен|cvv)\s*[:=]\s*)[^\s,;\"]+")
EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
provider = TracerProvider(resource=Resource.create({"service.name": "nimbus-agent"}))
if os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(timeout=2)))
tracer = provider.get_tracer(__name__)


def safe(value):
    def redact(item):
        if isinstance(item, dict):
            return {key: redact(content) for key, content in item.items()}
        if isinstance(item, (list, tuple)):
            return [redact(content) for content in item]
        if not isinstance(item, str):
            return item
        item = EMAIL.sub("[email]", SECRET.sub(r"\1[redacted]", item))
        for name, secret in os.environ.items():
            if secret and (name.startswith("TOKEN_") or name in {"EVAL_KEY", "INTERNAL_KEY", "HF_TOKEN"}):
                item = item.replace(secret, "[redacted]")
        return item

    return canonical(redact(value))


class Trace:
    def __init__(self, request_id, version):
        self.started = time.perf_counter()
        self.id = request_id
        self.version = version
        self.events = []
        self.first_ms = None
        self.root = tracer.start_span("request")
        self.root.set_attribute("nimbus.request_id", request_id)
        self.root.set_attribute("nimbus.config", version)

    def ms(self):
        return round((time.perf_counter() - self.started) * 1000, 3)

    @contextmanager
    def step(self, stage, **details):
        start = self.ms()
        with tracer.start_as_current_span(stage, context=trace.set_span_in_context(self.root),
                                          record_exception=False, set_status_on_exception=False) as span:
            try:
                yield details
            except BaseException as exc:
                details["error"] = type(exc).__name__
                raise
            finally:
                span.set_attribute("nimbus.details", safe(details))
                self.events.append(dict(stage=stage, start_ms=start, duration_ms=round(self.ms()-start, 3),
                                        details=json.loads(safe(details))))

    def finish(self, state):
        self.root.set_attribute("nimbus.state", state)
        self.root.end()
        return dict(request_id=self.id, trace_id=f"{self.root.get_span_context().trace_id:032x}",
                    config=self.version, state=state, ttft_ms=self.first_ms,
                    duration_ms=self.ms(), events=self.events)
