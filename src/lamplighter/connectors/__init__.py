"""Connectors to real systems, behind the same two interfaces the demo shop uses.

    TelemetrySource  <- loki.LokiRecords (requests and calls) + kubernetes.ChangeJournal (changes)
                        + a catalogue file, joined by telemetry.Composite
    Actuator         <- kubernetes.KubernetesActuator

Standard library only: plain HTTPS against the Loki and Kubernetes APIs.
"""
