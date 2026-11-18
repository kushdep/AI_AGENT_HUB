"""OpenTelemetry setup and propagation through Redis stream messages (LLD 07 section 3.1).

Consumers start a new root span with a link to the producer context, because a run can
outlive the request that created it by hours.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.trace import Link, Span

_TRACE_FIELDS = ("traceparent", "tracestate")

tracer = trace.get_tracer("agent_hub")


def setup_tracing(service_name: str, otlp_endpoint: str | None) -> None:
    if not otlp_endpoint:
        return
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint, insecure=True), max_queue_size=2048)
    )
    trace.set_tracer_provider(provider)


def inject_trace(fields: MutableMapping[str, str]) -> None:
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    for key in _TRACE_FIELDS:
        if key in carrier:
            fields[key] = carrier[key]


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None


@contextmanager
def start_consumer_span(name: str, fields: Mapping[str, str], **attrs: Any) -> Iterator[Span]:
    carrier = {k: fields[k] for k in _TRACE_FIELDS if fields.get(k)}
    links: list[Link] = []
    if carrier:
        producer = trace.get_current_span(propagate.extract(carrier)).get_span_context()
        if producer.is_valid:
            links.append(Link(producer))
    attributes = {f"hub.{k}": v for k, v in attrs.items() if v is not None}
    with tracer.start_as_current_span(
        name, context=trace.set_span_in_context(trace.INVALID_SPAN), links=links, attributes=attributes
    ) as span:
        yield span


@contextmanager
def span(name: str, **attrs: Any) -> Iterator[Span]:
    attributes = {k if "." in k else f"hub.{k}": v for k, v in attrs.items() if v is not None}
    with tracer.start_as_current_span(name, attributes=attributes) as current:
        yield current
