"""Request and call records from Grafana Loki.

Lamplighter reasons over individual requests (which release served it, what error it raised, what the
customer sent), so its record source is the log store, not a metrics store. Each service's stream must
carry one JSON object per line in this shape (the same shape the demo shop writes):

    {"kind": "request", "status": 502, "latency_ms": 41.2, "release": "1.8.3", "trace_id": "...",
     "method": "POST", "route": "/checkout",
     "error": {"type": "KeyError", "message": "...", "upstream": null, "stack": [{"file": ..., "line": ...,
               "func": ..., "in_release": true}]}}
    {"kind": "call", "target": "payments", "status": 200, "latency_ms": 33.0, "error": null}

`ts` (epoch seconds) and `service` are optional: the entry's Loki timestamp and the queried service are
used when they are absent. `release` falls back to a stream label (LAMPLIGHTER_LOKI_RELEASE_LABEL). The
edge service's request records may also carry `req` and `resp` (the captured request and response); they
are what fixes are rehearsed with, and without them a fix cannot be rehearsed, so nothing is acted on.

The reader is incremental: it keeps a window of records in memory per service and asks Loki only for
what is new since the last read.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from ..config import open_url, validate_url
from ..telemetry import _well_formed

SERVICE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
PAGE_LIMIT = 5000
MAX_PAGES = 40            # at most 200,000 new lines per service per refresh; more is reported, not hidden
OVERLAP_S = 5.0           # re-read this much on every refresh: log shippers deliver slightly late


class LokiError(Exception):
    pass


class LokiRecords:
    """requests() and calls() of the TelemetrySource interface, read from Loki's query_range API."""

    def __init__(self, base_url: str, allowed_hosts: frozenset[str], selector: str = '{service="$service"}',
                 token: str = "", tenant: str = "", release_label: str = "version", retention_s: float = 7200.0,
                 min_refresh_s: float = 1.0, timeout_s: float = 20.0,
                 clock: Callable[[], float] = time.time) -> None:
        self._base = validate_url(base_url, allowed_hosts, "Loki URL")
        if "$service" not in selector or not selector.strip().startswith("{"):
            raise LokiError("the Loki selector must be a stream selector containing $service")
        self._selector, self._token, self._tenant = selector, token, tenant
        self._release_label, self._retention = release_label, retention_s
        self._min_refresh, self._timeout, self._clock = min_refresh_s, timeout_s, clock
        self._lock = threading.Lock()
        self._requests: dict[str, list[dict]] = {}
        self._calls: dict[str, list[dict]] = {}
        self._cursor: dict[str, float] = {}       # newest timestamp fetched, per service
        self._refreshed: dict[str, float] = {}
        self._oldest: dict[str, float] = {}       # how far back the cache reaches, per service
        self._seen: dict[str, set] = {}           # identities of cached records, so a re-read line is kept once
        self.skipped = 0
        self.truncated = 0
        self.errors = 0

    # ---- Loki API ---------------------------------------------------------
    def _query(self, service: str, start: float, end: float) -> list[tuple[float, dict, dict]]:
        """(timestamp, stream labels, parsed line) for every JSON line in [start, end), oldest first."""
        query = self._selector.replace("$service", service)
        out: list[tuple[float, dict, dict]] = []
        start_ns, end_ns = int(start * 1e9), int(end * 1e9)
        for _ in range(MAX_PAGES):
            params = urllib.parse.urlencode({"query": query, "start": start_ns, "end": end_ns,
                                             "limit": PAGE_LIMIT, "direction": "forward"})
            headers = {"Accept": "application/json"}
            if self._token:
                headers["Authorization"] = f"Bearer {self._token}"
            if self._tenant:
                headers["X-Scope-OrgID"] = self._tenant
            request = urllib.request.Request(f"{self._base}/loki/api/v1/query_range?{params}", headers=headers)
            try:
                with open_url(request, self._timeout) as resp:
                    payload = json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                raise LokiError(f"Loki answered HTTP {exc.code}") from None
            except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError) as exc:
                raise LokiError(f"Loki request failed: {exc.__class__.__name__}") from None
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict) or data.get("resultType") != "streams":
                raise LokiError("unexpected Loki response (a log query must return streams)")
            count, newest = 0, start_ns
            for stream in data.get("result") or []:
                labels = stream.get("stream") or {}
                for entry in stream.get("values") or []:
                    count += 1
                    try:
                        ts_ns, line = int(entry[0]), entry[1]
                        record = json.loads(line)
                    except (ValueError, TypeError, IndexError):
                        self.skipped += 1
                        continue
                    newest = max(newest, ts_ns)
                    if isinstance(record, dict):
                        out.append((ts_ns / 1e9, labels, record))
                    else:
                        self.skipped += 1
            if count < PAGE_LIMIT:
                break
            start_ns = newest + 1      # next page starts just after the newest line seen
        else:
            self.truncated += 1
        out.sort(key=lambda item: item[0])
        return out

    # ---- cache --------------------------------------------------------------
    @staticmethod
    def _identity(record: dict) -> tuple:
        return (record["ts"], record["kind"], record.get("trace_id"), record.get("target"), record["status"])

    def _ingest(self, service: str, entries: list[tuple[float, dict, dict]]) -> None:
        seen = self._seen.setdefault(service, set())
        for ts, labels, record in entries:
            record.setdefault("ts", ts)
            record.setdefault("service", service)
            if record.get("kind") == "request" and record.get("release") is None and self._release_label in labels:
                record["release"] = labels[self._release_label]
            if record.get("service") != service or not isinstance(record["ts"], (int, float)) or not _well_formed(record):
                self.skipped += 1
                continue
            identity = self._identity(record)
            if identity in seen:       # the overlap re-reads lines; a record is kept once
                continue
            seen.add(identity)
            bucket = self._requests if record["kind"] == "request" else self._calls
            bucket.setdefault(service, []).append(record)

    def _refresh(self, service: str, start: float) -> None:
        """Bring the cache up to now, and extend it backwards when a caller asks for older data than it
        holds (never further back than the retention window)."""
        now = self._clock()
        floor = max(start, now - self._retention)
        first_read = service not in self._cursor
        entries: list[tuple[float, dict, dict]] = []
        try:
            if first_read:
                entries = self._query(service, floor, now + 1.0)
                self._oldest[service] = floor
            else:
                if floor < self._oldest[service] - 1e-6:
                    entries += self._query(service, floor, self._oldest[service] + OVERLAP_S)
                    self._oldest[service] = floor
                if now - self._refreshed.get(service, 0.0) >= self._min_refresh:
                    entries += self._query(service, self._cursor[service] - OVERLAP_S, now + 1.0)
                    self._refreshed[service] = now
                elif not entries:
                    return
        except LokiError:
            self.errors += 1
            self._refreshed[service] = now     # do not hammer a failing Loki on every call
            if first_read:
                raise                          # nothing cached: the caller must know there is no data
            return                             # keep serving what we have; the next refresh retries
        self._ingest(service, entries)
        self._cursor[service] = max([self._cursor.get(service, floor)] + [ts for ts, _, _ in entries])
        self._refreshed.setdefault(service, now)
        trimmed = False
        for bucket in (self._requests, self._calls):
            records = bucket.get(service)
            if records:
                records.sort(key=lambda r: r["ts"])
                if records[-1]["ts"] - records[0]["ts"] > self._retention * 1.5:
                    cutoff = records[-1]["ts"] - self._retention
                    bucket[service] = [r for r in records if r["ts"] >= cutoff]
                    self._oldest[service] = max(self._oldest[service], cutoff)
                    trimmed = True
        if trimmed:
            self._seen[service] = {self._identity(r) for b in (self._requests, self._calls) for r in b.get(service, [])}

    def _read(self, bucket: dict[str, list[dict]], service: str, start: float, end: float) -> list[dict]:
        if not SERVICE_RE.match(service):
            return []
        with self._lock:
            self._refresh(service, start)
            return [r for r in bucket.get(service, []) if start <= r["ts"] < end]

    def requests(self, service: str, start: float, end: float) -> list[dict]:
        return self._read(self._requests, service, start, end)

    def calls(self, service: str, start: float, end: float) -> list[dict]:
        return self._read(self._calls, service, start, end)

    def skipped_lines(self) -> int:
        return self.skipped
