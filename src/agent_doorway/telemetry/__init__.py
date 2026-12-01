"""Observability: traces (OpenTelemetry, exported over OTLP) and metrics (Prometheus), ADR 0010.

Nothing here may carry text: span attributes and metric labels hold names, ids, counts and
outcomes only, never prompts, responses, tool arguments or results, or keys.
"""
