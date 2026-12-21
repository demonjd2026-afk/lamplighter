"""Settings. Everything is read from the environment once, validated, and frozen."""
from __future__ import annotations

import os
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlparse

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Timing:
    """Windows and thresholds. Defaults follow the multi-window burn-rate practice
    for a fast-burn page (5 minute and 1 hour windows, burn rate 14.4)."""

    short_window_s: float = 300.0
    long_window_s: float = 3600.0
    burn_threshold: float = 14.4
    min_requests: int = 50          # do not judge a window with less traffic than this
    bucket_s: float = 10.0          # resolution of the onset search
    lookback_s: float = 3600.0      # how far back the onset search may go
    baseline_s: float = 1800.0      # healthy period compared against the incident
    change_lag_s: float = 1800.0    # a change older than this before onset is not a suspect
    hold_s: float = 120.0           # an alert must persist this long before any action
    recent_window_s: float = 60.0   # "is it still failing right now?"
    settle_s: float = 30.0          # ignore telemetry this long after an action
    verify_window_s: float = 60.0
    verify_checks: int = 3          # consecutive healthy windows needed as proof
    verify_timeout_s: float = 600.0
    verify_max_bad: float = 0.01
    verify_min_requests: int = 20
    approval_ttl_s: float = 900.0
    cooldown_s: float = 600.0
    max_step_attempts: int = 4

    @staticmethod
    def demo() -> "Timing":
        """The same logic with windows scaled to seconds, for the local demo."""
        return Timing(short_window_s=10, long_window_s=30, burn_threshold=10, min_requests=30, bucket_s=1,
                      lookback_s=120, baseline_s=45, change_lag_s=30, hold_s=6, recent_window_s=4,
                      settle_s=2, verify_window_s=4, verify_checks=2, verify_timeout_s=40,
                      verify_max_bad=0.02, verify_min_requests=20, approval_ttl_s=120, cooldown_s=20)


def _bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    if raw.lower() in ("1", "true", "yes", "on"):
        return True
    if raw.lower() in ("0", "false", "no", "off", ""):
        return False
    raise ConfigError(f"{name} must be a boolean")


def _secret(name: str, minimum: int = 24) -> str:
    value = os.environ.get(name, "")
    if value and len(value) < minimum:
        raise ConfigError(f"{name} must be at least {minimum} characters")
    return value


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def open_url(request: urllib.request.Request, timeout: float):  # type: ignore[no-untyped-def]
    """Open a request. Loopback targets never go through a system or environment proxy (a proxy cannot
    reach this machine's own localhost); anything else uses the normal proxy settings."""
    host = urlparse(request.full_url).hostname
    if host in LOOPBACK_HOSTS:
        return _DIRECT.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def validate_url(url: str, allowed_hosts: frozenset[str], what: str) -> str:
    """Only http(s) URLs to explicitly allowed hosts; https required off loopback."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ConfigError(f"{what}: not an http(s) URL")
    if parsed.username or parsed.password:
        raise ConfigError(f"{what}: credentials in the URL are not allowed")
    if parsed.hostname not in allowed_hosts:
        raise ConfigError(f"{what}: host {parsed.hostname!r} is not in the allowed list")
    if parsed.scheme == "http" and parsed.hostname not in LOOPBACK_HOSTS:
        raise ConfigError(f"{what}: plain http is only allowed on loopback")
    return url.rstrip("/")


@dataclass(frozen=True)
class Settings:
    data_dir: Path                       # telemetry root (JSONL adapter) and incident artefacts
    db_path: Path
    controlplane_url: str
    controlplane_token: str = field(repr=False)
    api_token: str = field(default="", repr=False)        # approve/reject; empty disables those routes
    webhook_secret: str = field(default="", repr=False)   # HMAC for POST /v1/alerts; empty disables it
    public_read: bool = False
    bind_host: str = "127.0.0.1"
    bind_port: int = 8088
    policy_file: Path | None = None
    releases_root: Path | None = None    # source of releases, for the fix-forward brief
    allowed_hosts: frozenset[str] = LOOPBACK_HOSTS
    noise_keys: frozenset[str] = frozenset({"order_id", "auth_id", "ts"})
    llm_provider: str = ""               # "", "anthropic" or "openai"
    llm_model: str = ""
    llm_api_key: str = field(default="", repr=False)
    llm_base_url: str = ""
    llm_api_version: str = "2026-10-21"  # value of the anthropic-version header
    llm_patch: bool = False              # let the model propose a code patch (sandbox-verified)
    telemetry_retention_s: float = 7200.0  # how much telemetry the JSONL adapter keeps in memory
    notify_url: str = ""
    # ---- connectors (see lamplighter.connectors) ----
    telemetry_backend: str = "jsonl"     # jsonl (files under data_dir) | loki
    platform: str = "controlplane"       # controlplane (the HTTP contract the demo shop implements) | kubernetes
    catalog_file: Path | None = None     # service catalogue; required for loki and kubernetes
    loki_url: str = ""
    loki_selector: str = '{service="$service"}'
    loki_token: str = field(default="", repr=False)
    loki_tenant: str = ""
    loki_release_label: str = "version"
    k8s_api_url: str = ""
    k8s_token_file: Path | None = None
    k8s_ca_file: Path | None = None
    k8s_namespace: str = ""
    k8s_rehearsal_namespace: str = ""
    k8s_rehearsal_url: str = ""
    k8s_rollout_timeout_s: float = 300.0
    timing: Timing = field(default_factory=Timing)

    def with_timing(self, timing: Timing) -> "Settings":
        return replace(self, timing=timing)

    @staticmethod
    def from_env() -> "Settings":
        env = os.environ
        data_dir = Path(env.get("LAMPLIGHTER_DATA_DIR", "./data")).resolve()
        extra_hosts = frozenset(h.strip() for h in env.get("LAMPLIGHTER_ALLOWED_HOSTS", "").split(",") if h.strip())
        allowed = LOOPBACK_HOSTS | extra_hosts
        backend = env.get("LAMPLIGHTER_TELEMETRY", "jsonl").lower()
        if backend not in ("jsonl", "loki"):
            raise ConfigError("LAMPLIGHTER_TELEMETRY must be jsonl or loki")
        platform = env.get("LAMPLIGHTER_PLATFORM", "controlplane").lower()
        if platform not in ("controlplane", "kubernetes"):
            raise ConfigError("LAMPLIGHTER_PLATFORM must be controlplane or kubernetes")
        catalog = env.get("LAMPLIGHTER_CATALOG_FILE")
        if (backend == "loki" or platform == "kubernetes") and not catalog:
            raise ConfigError("LAMPLIGHTER_CATALOG_FILE is required with the loki and kubernetes connectors")
        token = _secret("LAMPLIGHTER_CONTROLPLANE_TOKEN", 16)
        if platform == "controlplane" and not token:
            raise ConfigError("LAMPLIGHTER_CONTROLPLANE_TOKEN is required")
        loki_url = env.get("LAMPLIGHTER_LOKI_URL", "")
        if backend == "loki":
            loki_url = validate_url(loki_url, allowed | {urlparse(loki_url).hostname or ""}, "LAMPLIGHTER_LOKI_URL")
        k8s = {"api": "", "token": None, "ca": None, "namespace": "", "rehearsal_ns": "", "rehearsal_url": ""}
        if platform == "kubernetes":
            in_cluster = Path("/var/run/secrets/kubernetes.io/serviceaccount")
            k8s["api"] = env.get("LAMPLIGHTER_K8S_API_URL", "https://kubernetes.default.svc")
            validate_url(k8s["api"], allowed | {urlparse(k8s["api"]).hostname or ""}, "LAMPLIGHTER_K8S_API_URL")
            k8s["token"] = Path(env.get("LAMPLIGHTER_K8S_TOKEN_FILE", str(in_cluster / "token")))
            ca = env.get("LAMPLIGHTER_K8S_CA_FILE", str(in_cluster / "ca.crt"))
            k8s["ca"] = Path(ca) if Path(ca).is_file() else None
            k8s["namespace"] = env.get("LAMPLIGHTER_K8S_NAMESPACE", "")
            if not k8s["namespace"]:
                raise ConfigError("LAMPLIGHTER_K8S_NAMESPACE is required with the kubernetes platform")
            k8s["rehearsal_ns"] = env.get("LAMPLIGHTER_K8S_REHEARSAL_NAMESPACE", "")
            k8s["rehearsal_url"] = env.get("LAMPLIGHTER_K8S_REHEARSAL_URL", "")
            if bool(k8s["rehearsal_ns"]) != bool(k8s["rehearsal_url"]):
                raise ConfigError("set LAMPLIGHTER_K8S_REHEARSAL_NAMESPACE and LAMPLIGHTER_K8S_REHEARSAL_URL together")
            if k8s["rehearsal_url"]:
                host = urlparse(k8s["rehearsal_url"]).hostname or ""
                if host not in allowed:
                    raise ConfigError("the host of LAMPLIGHTER_K8S_REHEARSAL_URL must be listed in "
                                      "LAMPLIGHTER_ALLOWED_HOSTS: replays are sent there")
                validate_url(k8s["rehearsal_url"], allowed, "LAMPLIGHTER_K8S_REHEARSAL_URL")
        provider = env.get("LAMPLIGHTER_LLM_PROVIDER", "").lower()
        if provider not in ("", "anthropic", "openai"):
            raise ConfigError("LAMPLIGHTER_LLM_PROVIDER must be anthropic, openai or empty")
        model, api_key = env.get("LAMPLIGHTER_LLM_MODEL", ""), env.get("LAMPLIGHTER_LLM_API_KEY", "")
        base_url = env.get("LAMPLIGHTER_LLM_BASE_URL", "")
        if provider:
            if not model or not api_key:
                raise ConfigError("an LLM provider needs LAMPLIGHTER_LLM_MODEL and LAMPLIGHTER_LLM_API_KEY")
            if provider == "anthropic" and not base_url:
                base_url = "https://api.anthropic.com"
            if provider == "openai" and not base_url:
                base_url = "https://api.openai.com/v1"
            host = urlparse(base_url).hostname or ""
            base_url = validate_url(base_url, allowed | {host}, "LAMPLIGHTER_LLM_BASE_URL")
        notify = env.get("LAMPLIGHTER_NOTIFY_URL", "")
        if notify:
            notify = validate_url(notify, allowed | {urlparse(notify).hostname or ""}, "LAMPLIGHTER_NOTIFY_URL")
        profile = env.get("LAMPLIGHTER_PROFILE", "production")
        if profile not in ("production", "demo"):
            raise ConfigError("LAMPLIGHTER_PROFILE must be production or demo")
        policy = env.get("LAMPLIGHTER_POLICY_FILE")
        releases = env.get("LAMPLIGHTER_RELEASES_ROOT")
        try:
            port = int(env.get("LAMPLIGHTER_PORT", "8088"))
        except ValueError:
            raise ConfigError("LAMPLIGHTER_PORT must be an integer") from None
        return Settings(
            data_dir=data_dir,
            db_path=Path(env.get("LAMPLIGHTER_DB", str(data_dir / "lamplighter.db"))).resolve(),
            controlplane_url=(validate_url(env.get("LAMPLIGHTER_CONTROLPLANE_URL", ""), allowed,
                                           "LAMPLIGHTER_CONTROLPLANE_URL") if platform == "controlplane" else ""),
            controlplane_token=token,
            api_token=_secret("LAMPLIGHTER_API_TOKEN"),
            webhook_secret=_secret("LAMPLIGHTER_WEBHOOK_SECRET"),
            public_read=_bool("LAMPLIGHTER_PUBLIC_READ"),
            bind_host=env.get("LAMPLIGHTER_HOST", "127.0.0.1"),
            bind_port=port,
            policy_file=Path(policy).resolve() if policy else None,
            releases_root=Path(releases).resolve() if releases else None,
            allowed_hosts=allowed,
            llm_provider=provider, llm_model=model, llm_api_key=api_key, llm_base_url=base_url,
            llm_api_version=env.get("LAMPLIGHTER_ANTHROPIC_VERSION", "2026-10-21"),
            llm_patch=_bool("LAMPLIGHTER_LLM_PATCH"),
            notify_url=notify,
            telemetry_backend=backend, platform=platform,
            catalog_file=Path(catalog).resolve() if catalog else None,
            loki_url=loki_url, loki_selector=env.get("LAMPLIGHTER_LOKI_SELECTOR", '{service="$service"}'),
            loki_token=env.get("LAMPLIGHTER_LOKI_TOKEN", ""), loki_tenant=env.get("LAMPLIGHTER_LOKI_TENANT", ""),
            loki_release_label=env.get("LAMPLIGHTER_LOKI_RELEASE_LABEL", "version"),
            k8s_api_url=k8s["api"], k8s_token_file=k8s["token"], k8s_ca_file=k8s["ca"],
            k8s_namespace=k8s["namespace"], k8s_rehearsal_namespace=k8s["rehearsal_ns"],
            k8s_rehearsal_url=k8s["rehearsal_url"],
            timing=Timing.demo() if profile == "demo" else Timing(),
        )
