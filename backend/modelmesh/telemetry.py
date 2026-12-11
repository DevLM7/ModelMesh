import json
import logging
from contextlib import nullcontext

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram


class Telemetry:
    def __init__(self, endpoint: str):
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "modelmesh_requests", "Completed gateway requests", ["status"], registry=self.registry
        )
        self.inflight = Gauge(
            "modelmesh_active", "Active inference requests on this process", registry=self.registry
        )
        self.latency = Histogram(
            "modelmesh_duration_seconds", "End-to-end duration", registry=self.registry
        )
        self.ttft = Histogram(
            "modelmesh_ttft_seconds", "Time to first content", registry=self.registry
        )
        self.attempt = Counter(
            "modelmesh_attempts", "Provider attempts", ["kind", "outcome"], registry=self.registry
        )
        self.upstream = Histogram(
            "modelmesh_provider_seconds",
            "Provider attempt duration",
            ["kind"],
            registry=self.registry,
        )
        self.cache = Counter(
            "modelmesh_cache", "Exact cache outcomes", ["outcome"], registry=self.registry
        )
        self.tokens = Counter(
            "modelmesh_tokens", "Token usage", ["direction", "source"], registry=self.registry
        )
        self.cost = Counter(
            "modelmesh_cost_usd", "Provider attempt cost", ["source"], registry=self.registry
        )
        self.tracer = None
        self.provider = None
        if endpoint:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            self.provider = TracerProvider(resource=Resource.create({"service.name": "modelmesh"}))
            self.provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint))
            )
            self.tracer = self.provider.get_tracer("modelmesh")

    def span(self, name: str):
        return (
            self.tracer.start_as_current_span(
                name, record_exception=False, set_status_on_exception=False
            )
            if self.tracer
            else nullcontext()
        )

    @staticmethod
    def log(id: str, status: str, latency: float) -> None:
        logging.getLogger("modelmesh").info(
            json.dumps(
                {
                    "event": "inference_complete",
                    "request_id": id,
                    "status": status,
                    "latency_ms": latency,
                }
            )
        )
