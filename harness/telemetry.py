"""Trace Runtime requests, Bedrock streams and DSH tool calls without recording content."""
import json
from contextlib import contextmanager

from opentelemetry import baggage, context, propagate, trace
from opentelemetry.trace import Status, StatusCode

tracer = trace.get_tracer("personal.assistant")
# Runtime serializes invocations with TURN_LOCK. Its loopback model server runs on
# a separate thread and needs the active invocation's parent explicitly.
model_parent = None


@contextmanager
def invocation(headers, action, session):
    global model_parent
    parent = propagate.extract({k.lower():v for k,v in headers.items()})
    ctx = baggage.set_baggage("session.id",session,context=parent)
    operation = "invoke_agent" if action == "chat" else "personal_operation"
    with tracer.start_as_current_span(operation+" personal-assistant",context=ctx,
            attributes={"gen_ai.operation.name":operation,"gen_ai.agent.name":"personal-assistant",
                        "session.id":session,"gen_ai.conversation.id":session,"personal.action":action},
            record_exception=False) as span:
        model_parent = context.get_current()
        try:
            yield span
        finally:
            model_parent = None


def trace_headers():
    headers = {}
    propagate.inject(headers)
    return {"PERSONAL_TRACE_PARENT":headers.get("traceparent","")}


def failed(span, error_type):
    span.set_attribute("error.type",error_type)
    span.set_status(Status(StatusCode.ERROR))


def record_tools(path):
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        entry = json.loads(line)
        name = entry["name"]
        span = tracer.start_span("execute_tool "+name, start_time=entry["start"]*1_000_000,
                attributes={"gen_ai.operation.name":"execute_tool","gen_ai.tool.name":name,
                            "tool.outcome":entry["outcome"]})
        if entry["outcome"] in ("error","unavailable"):
            failed(span, entry["outcome"])
        span.end(end_time=entry["end"]*1_000_000)
