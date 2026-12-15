"""Observability: metrics, tracing and structured logs.

All three degrade rather than fail. A missing collector means spans go nowhere and metrics
are still collected in process; an observability outage must not become a service outage.
"""
