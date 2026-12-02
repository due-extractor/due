"""Spec v1 models (frozen; SPEC_V1.md is normative).

Models carry NO default values for tunable behaviour (ADR-011): the loader merges
`defaults.yaml` underneath user files before validation, so every field arrives filled.
`None` means "not set / off", never a hidden default.

Every field has an attribute docstring: it becomes the field description used by the field
catalog (`due spec fields`), the editor JSON Schema and the UI (Change 7).
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)

from due.units import ByteSize, Duration, parse_size

SPEC_VERSION = 1
_SECRET_REF = re.compile(r"\$\{[^}]+\}")
_HOOK_RE = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")

# ---------------------------------------------------------------- shared types

Name = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
# Project names never become lake paths, so hyphens are allowed (SPEC §5, clarification C1).
ProjectName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
# Placeholder names follow environment-variable rules (SPEC §4a).
ParamName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


def _check_secret(value: str | None, info: ValidationInfo) -> str | None:
    """Secret-bearing fields must use `${…}` references (SPEC §5) unless explicitly allowed."""
    if value is None or _SECRET_REF.search(value):
        return value
    if info.context and info.context.get("allow_literal_secrets"):
        return value
    raise ValueError(
        "literal secret values are not allowed; use a reference like ${MY_TOKEN} "
        "(or pass --allow-literal-secrets for local experiments)"
    )


def _check_hook(value: str) -> str:
    if not _HOOK_RE.match(value):
        raise ValueError("hook must look like 'module.path:function', e.g. 'hooks.mycorp:sign'")
    return value


SecretStr = Annotated[str, AfterValidator(_check_secret)]
OptSecretStr = Annotated[str | None, AfterValidator(_check_secret)]
HookRef = Annotated[str, AfterValidator(_check_hook)]
Action = Literal["warn", "fail"]


def is_secret_annotation(metadata: list[Any]) -> bool:
    """True when a field's metadata carries the secret-reference validator."""
    return any(getattr(m, "func", None) is _check_secret for m in metadata)


class Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, populate_by_name=True, use_attribute_docstrings=True
    )


# ---------------------------------------------------------------- request / http


class Request(Model):
    method: Literal["GET", "POST", "PUT", "PATCH"]
    """HTTP method."""
    path: str
    """Path appended to `source.base_url`; may contain `{{ … }}` expressions."""
    url: str | None
    """Absolute URL that replaces base_url + path (e.g. a download link from a previous step)."""
    params: dict[str, Any]
    """Query parameters; values may contain `{{ … }}` expressions."""
    headers: dict[str, str]
    """Extra headers for this request (merged over `source.headers`)."""
    json_body: Any = Field(alias="json")
    """JSON request body (for POST/PUT/PATCH)."""
    conditional: Literal["none", "etag", "last_modified"]
    """Conditional requests to skip unchanged resources (HTTP 304)."""


class Backoff(Model):
    initial: Duration
    """Wait before the first retry."""
    max: Duration
    """Upper bound for any single wait."""
    multiplier: float = Field(ge=1)
    """Growth factor between retries."""
    jitter: Literal["full", "equal", "none"]
    """Randomisation of waits, to avoid thundering herds."""


class CircuitBreaker(Model):
    failures: int = Field(ge=1)
    """Consecutive failures per host before requests fail fast."""
    cooldown: Duration
    """How long the circuit stays open before one trial request."""


class Timeouts(Model):
    connect: Duration
    """TCP/TLS connect timeout."""
    read: Duration
    """Timeout waiting for response data."""


class Retry(Model):
    max_attempts: int = Field(ge=1)
    """Attempts per request, including the first try."""
    backoff: Backoff
    """Wait strategy between attempts."""
    retry_on: list[int | Literal["timeout", "connect"]]
    """HTTP statuses and error kinds that are retried."""
    circuit_breaker: CircuitBreaker
    """Fail-fast protection for a failing host."""
    stream_attempts: int = Field(ge=1)
    """Whole-stream attempts after request retries are exhausted."""
    on_poison_page: Literal["fail", "skip"]
    """A page that keeps failing: fail the stream, or skip it to `_rejected/` with an alert."""
    timeout: Timeouts
    """Network timeouts."""


class RateLimit(Model):
    requests_per_second: float | None = Field(gt=0)
    """Token-bucket rate; null = unlimited (adaptive limits still apply)."""
    burst: int | None = Field(ge=1)
    """Token-bucket burst size; null = half the rate (at least 1), which leaves the API some margin."""
    max_concurrency: int = Field(ge=1)
    """Maximum parallel requests to this host."""
    adaptive: bool
    """Obey Retry-After, X-RateLimit-* headers and a body backoff field."""
    backoff_field: str | None
    """JMESPath to a 'wait N seconds' field in the response body (e.g. Stack Exchange `backoff`)."""
    scope: Literal["machine", "process"] = "machine"
    """`machine`: one limit per API host for every DUE process here (parallel tasks); `process`: per run."""


class ClientCert(Model):
    cert: str
    """Path to the client certificate (PEM)."""
    key: str
    """Path to the client private key (PEM)."""
    password: OptSecretStr = None
    """Key password, as a `${…}` reference."""


class Network(Model):
    proxy: str | None
    """HTTP(S) proxy URL; HTTP(S)_PROXY / NO_PROXY environment variables are also honoured."""
    ca_bundle: str | None
    """Path to a custom CA bundle (corporate TLS inspection)."""
    client_cert: ClientCert | None
    """mTLS client certificate."""
    verify: bool
    """Verify TLS certificates; false logs a warning on every run."""
    http2: bool
    """Use HTTP/2 when the server offers it."""


class Limits(Model):
    max_requests: int | None = Field(ge=1)
    """Stop cleanly (no commit) after this many requests."""
    max_pages: int | None = Field(ge=1)
    """Stop cleanly after this many pages."""
    max_records: int | None = Field(ge=1)
    """Stop cleanly after this many records."""
    max_runtime: Duration | None
    """Stop cleanly after this long."""


# ---------------------------------------------------------------- auth


class NoAuth(Model):
    type: Literal["none"]
    """No authentication."""


class ApiKeyAuth(Model):
    type: Literal["api_key"]
    """API key sent in a header or query parameter."""
    in_: Literal["header", "query"] = Field(alias="in")
    """Where the key is sent."""
    name: str
    """Header or query-parameter name."""
    value: SecretStr
    """The key, as a `${…}` reference."""


class BearerAuth(Model):
    type: Literal["bearer"]
    """`Authorization: Bearer <token>`."""
    token: SecretStr
    """The token, as a `${…}` reference."""


class BasicAuth(Model):
    type: Literal["basic"]
    """HTTP Basic authentication."""
    username: str
    """User name."""
    password: SecretStr
    """Password, as a `${…}` reference."""


class OAuth2ClientCredentials(Model):
    type: Literal["oauth2_client_credentials"]
    """OAuth2 client-credentials grant; tokens are fetched and refreshed automatically."""
    token_url: str
    """Token endpoint URL."""
    client_id: str
    """OAuth2 client id."""
    client_secret: SecretStr
    """OAuth2 client secret, as a `${…}` reference."""
    scopes: list[str]
    """Requested scopes."""
    audience: str | None
    """Audience parameter, for providers that require one."""


class ChainStep(Model):
    request: Request
    """The request of this step (e.g. a login call)."""
    extract: dict[str, str] | None = None
    """Values to pick from the response (name → JMESPath) for later steps."""


class ApplyHeader(Model):
    header: str
    """Header name to set on every request."""
    value: str
    """Header value; usually an expression such as `Bearer {{ steps.login.token }}`."""


class ChainAuth(Model):
    type: Literal["chain"]
    """Request chaining: log in, then apply the obtained token."""
    steps: dict[Name, ChainStep] = Field(min_length=1)
    """Ordered steps; outputs are available as `{{ steps.<name>.… }}`."""
    apply: ApplyHeader
    """How the obtained token is applied to every request."""
    ttl: Duration | None
    """Re-run the chain after this long; null = only on refresh_on statuses."""
    refresh_on: list[int]
    """Statuses that trigger one re-authentication and a retry."""


class HookAuth(Model):
    type: Literal["hook"]
    """Custom authentication in Python."""
    hook: HookRef
    """`module.path:function` receiving (request, ctx) and returning the request."""


Auth = Annotated[
    NoAuth | ApiKeyAuth | BearerAuth | BasicAuth | OAuth2ClientCredentials | ChainAuth | HookAuth,
    Field(discriminator="type"),
]

# ---------------------------------------------------------------- pagination


class NonePaginator(Model):
    type: Literal["none"]
    """A single request; no pagination."""


class PageNumberPaginator(Model):
    type: Literal["page_number"]
    """Numbered pages (?page=1,2,3…)."""
    param: str
    """Query parameter carrying the page number."""
    size_param: str | None
    """Query parameter carrying the page size; null = do not send."""
    size: int | None = Field(ge=1)
    """Page size to request; also used to detect the last (short) page."""
    start: int = Field(ge=0)
    """Number of the first page."""
    total_pages_path: str | None
    """JMESPath to the total page count; enables reconcile_total."""


class OffsetLimitPaginator(Model):
    type: Literal["offset_limit"]
    """Offset/limit pagination (?offset=0&limit=100)."""
    offset_param: str
    """Query parameter carrying the offset."""
    limit_param: str
    """Query parameter carrying the limit."""
    limit: int = Field(ge=1)
    """Records per page."""
    start: int = Field(ge=0)
    """First offset (use 1 for 1-based APIs)."""
    total_path: str | None
    """JMESPath to the total record count; enables reconcile_total."""


class CursorPaginator(Model):
    type: Literal["cursor"]
    """Cursor/token pagination."""
    cursor_path: str
    """JMESPath to the next cursor in the response."""
    param: str
    """Parameter that carries the cursor in the next request."""
    has_more_path: str | None
    """JMESPath to a boolean 'more pages' flag, if the API has one."""
    in_: Literal["query", "body", "variables"] = Field(alias="in")
    """Where the cursor is sent: query string, JSON body, or GraphQL variables."""
    variable: str | None
    """GraphQL variable name for the cursor (when in: variables)."""


class NextUrlPaginator(Model):
    type: Literal["next_url"]
    """The response contains the URL of the next page."""
    next_path: str
    """JMESPath to the next-page URL."""


class LinkHeaderPaginator(Model):
    type: Literal["link_header"]
    """RFC 5988 `Link` header pagination (e.g. GitHub)."""
    rel: str
    """Link relation that points to the next page."""


class TimeWindowPaginator(Model):
    type: Literal["time_window"]
    """Split the incremental range into time slices."""
    window_size: Duration | None
    """Slice length (e.g. 1d)."""
    inner: Paginator | None
    """Paginator used inside each slice."""


class HookPaginator(Model):
    type: Literal["hook"]
    """Custom pagination in Python."""
    hook: HookRef
    """`module.path:function` returning the next request or None."""


Paginator = Annotated[
    NonePaginator
    | PageNumberPaginator
    | OffsetLimitPaginator
    | CursorPaginator
    | NextUrlPaginator
    | LinkHeaderPaginator
    | TimeWindowPaginator
    | HookPaginator,
    Field(discriminator="type"),
]

# ---------------------------------------------------------------- decode


class XmlOptions(Model):
    inherit_attributes: list[str] = Field(default_factory=list)
    """Ancestor attributes copied onto each record (e.g. ECB `time`)."""


class Decode(Model):
    """Format options left as None use the decoder's documented behaviour for that format."""

    format: Literal["auto", "json", "ndjson", "xml", "csv", "tsv", "excel", "parquet", "avro", "text", "hook"]
    """Response format; auto = decided from Content-Type and file extension."""
    archive: Literal["zip", "gzip"] | None = None
    """Unpack an archive first (auto-detected when omitted)."""
    member: str | None = None
    """Glob selecting files inside a zip archive."""
    namespaces: dict[str, str] | None = None
    """XML namespace prefixes used by the XPath selector."""
    xml: XmlOptions | None = None
    """XML-specific options."""
    delimiter: str | None = None
    """CSV delimiter."""
    header: bool | None = None
    """CSV has a header row."""
    encoding: str | None = None
    """Text encoding (e.g. utf-8, latin-1)."""
    quotechar: str | None = None
    """CSV quote character."""
    sheet: str | int | None = None
    """Excel sheet name or index."""
    header_row: int | None = None
    """Excel header row number."""
    line_regex: str | None = None
    """Regex with named groups turning text lines into records."""
    hook: HookRef | None = None
    """`module.path:function` parsing the body into records (format: hook)."""

    @model_validator(mode="after")
    def _hook_iff_hook_format(self) -> Decode:
        if self.format == "hook" and not self.hook:
            raise ValueError("decode.format 'hook' requires decode.hook")
        if self.hook and self.format != "hook":
            raise ValueError("decode.hook is only valid with format 'hook'")
        return self


# ---------------------------------------------------------------- stream building blocks


class Incremental(Model):
    cursor_field: str
    """Record field (dotted path) that increases when a record changes, e.g. updated_at."""
    cursor_type: Literal["iso8601", "epoch", "epoch_ms", "int", "date"]
    """How cursor values are compared."""
    param: str | None
    """Request parameter that receives the window start; null = filter client-side only."""
    param_format: str
    """Format of the window start sent in `param` (iso, epoch, date('%Y-%m-%d'))."""
    end_param: str | None
    """Request parameter for the window end, if the API supports an upper bound."""
    start: str | datetime | date | int | None
    """Where the first run starts (literal or expression)."""
    lookback: Duration
    """Overlap re-read on every run, to catch late updates (exact duplicates are skipped)."""
    safety_lag: Duration
    """Window end stays this far behind 'now', to avoid in-flight writes."""
    window_size: Duration | None
    """Split long ranges into windows of this size."""


class FullRefresh(Model):
    grain: Literal["day", "hour", "run"]
    """Snapshot granularity: a rerun within the same grain replaces that snapshot."""


class Deletes(Model):
    mode: Literal["snapshot_diff"]
    """Detect deletes by comparing full key snapshots."""
    every: Duration
    """How often the extra snapshot pass runs."""


class Parent(Model):
    stream: Name
    """Parent stream whose records drive this stream's requests."""
    key: str
    """Parent field used in the child request, as `{{ parent.<key> }}`."""
    max_concurrency: int = Field(ge=1)
    """Parallel child requests."""
    mode: Literal["separate", "embed"]
    """Land children as their own dataset, or embed them into the parent record."""


class MatrixFrom(Model):
    stream: Name
    """Stream whose latest data provides the partition values."""
    field: str
    """Field of that stream used as the partition value."""


class GraphQL(Model):
    endpoint: str
    """GraphQL endpoint path."""
    query: str
    """GraphQL query text."""
    variables: dict[str, Any]
    """Query variables; values may contain expressions."""


class Soap(Model):
    endpoint: str
    """SOAP service path."""
    action: str
    """SOAPAction value."""
    version: Literal["1.1", "1.2"]
    """SOAP protocol version."""
    envelope: str
    """Request envelope template (XML, may contain expressions)."""


class Step(Model):
    request: Request
    """The request of this step."""
    extract: dict[str, str] | None = None
    """Values to pick from the response (name → JMESPath) for later steps."""


class PollStep(Model):
    request: Request
    """Status request repeated until the report is ready."""
    until: str
    """Condition on the status response meaning 'ready' (status == 'DONE'); a missing field is undefined."""
    interval: Duration
    """Wait between polls."""
    timeout: Duration
    """Give up after this long."""
    fail_if: str | None
    """Condition that means the report failed."""
    extract: dict[str, str] | None = None
    """Values to pick from the final status response (e.g. the download URL)."""


class ReportSteps(Model):
    create: Step
    """Request that starts the report."""
    poll: PollStep | None = None
    """Status polling until the report is ready."""
    download: Step | None = None
    """Request that downloads the finished report."""

    @model_validator(mode="after")
    def _needs_poll_or_download(self) -> ReportSteps:
        if self.poll is None and self.download is None:
            raise ValueError("report steps need 'poll' and/or 'download' after 'create'")
        return self


PiiAction = Literal["hash", "mask", "drop", "allow"]
PiiDetector = Literal["email", "phone", "card", "token", "ip"]


class StreamPii(Model):
    fields: dict[str, PiiAction]
    """Explicit action per field path; wins over detection."""
    detect: Literal["inherit", "none"] | list[PiiDetector]
    """Detectors for this stream: inherit the project's, none, or an explicit list."""


class ReconcileTotal(Model):
    path: str | None
    """JMESPath to the API's total; null = the paginator's total path."""
    tolerance: int = Field(ge=0)
    """Allowed difference between fetched and reported totals."""
    action: Action
    """warn = commit and alert; fail = do not commit."""


class MinRecords(Model):
    value: int = Field(ge=0)
    """Minimum records expected per window (empty-result guard)."""
    action: Action
    """warn = commit and alert; fail = do not commit."""


class VolumeCollapse(Model):
    lookback_runs: int = Field(ge=1)
    """Recent committed runs used as the baseline."""
    min_ratio: float = Field(gt=0, le=1)
    """Alert when the count falls below this fraction of the baseline median."""
    action: Action
    """warn = commit and alert; fail = do not commit."""


class MaxRejectedRatio(Model):
    value: float = Field(ge=0, le=1)
    """Highest acceptable share of unparseable or keyless records."""
    action: Action
    """warn = commit and alert; fail = do not commit."""


class Integrity(Model):
    """Extraction-completeness checks only (SPEC §3.8). Null disables a check."""

    reconcile_total: ReconcileTotal | None = None
    """Compare the fetched count with the API's own total."""
    min_records: MinRecords | None = None
    """Fail or warn when fewer records than expected arrive."""
    volume_collapse: VolumeCollapse | None = None
    """Warn when the count collapses versus recent runs."""
    max_rejected_ratio: MaxRejectedRatio | None = None
    """Fail or warn when too many records are rejected."""


class Destination(Model):
    url: str
    """Lake root: file://, s3://, gs://, abfs:// or memory://."""
    format: Literal["ndjson", "csv", "parquet", "avro"]
    """Output file format."""
    compression: Literal["none", "gzip", "zstd", "snappy"]
    """File compression (snappy only for parquet/avro)."""
    part_max_records: int = Field(ge=1)
    """Roll over to a new part file after this many records."""
    part_max_bytes: ByteSize
    """Roll over to a new part file after this many bytes (before compression)."""
    supersede_order: Literal["gap_first", "dup_first"]
    """Rerun swap order for file-listing readers: brief gap (default) or brief duplicates."""
    metadata_prefix: str = Field(min_length=1)
    """Prefix of the metadata columns added to every record."""
    storage_options: dict[str, Any]
    """Options passed to the storage backend (e.g. AWS profile, endpoint)."""

    @field_validator("url")
    @classmethod
    def _known_scheme(cls, v: str) -> str:
        scheme = v.split("://", 1)[0] if "://" in v else ""
        if scheme not in {"file", "s3", "gs", "gcs", "abfs", "abfss", "az", "memory"}:
            raise ValueError("destination url must start with file://, s3://, gs://, abfs:// or memory://")
        return v

    @model_validator(mode="after")
    def _compression_fits_format(self) -> Destination:
        if self.compression == "snappy" and self.format not in {"parquet", "avro"}:
            raise ValueError("compression 'snappy' is only available for parquet and avro")
        return self


# ---------------------------------------------------------------- stream


class Stream(Model):
    type: Literal["rest", "graphql", "soap", "file", "report"]
    """Kind of API call."""
    description: str | None
    """Free text shown in docs, the UI and reports."""
    request: Request | None = None
    """The HTTP request (rest and file streams)."""
    graphql: GraphQL | None = None
    """GraphQL settings (graphql streams)."""
    soap: Soap | None = None
    """SOAP settings (soap streams)."""
    steps: ReportSteps | None = None
    """Create → poll → download steps (report streams)."""
    decode: Decode
    """How the response body is parsed."""
    records: str | None
    """Where the records are: JMESPath (JSON) or XPath (XML); null = auto-detect."""
    scalar_field: str
    """Field name used when records are plain values, e.g. a list of ids."""
    paginate: Paginator
    """Pagination strategy."""
    primary_key: list[str] | None
    """Field(s) identifying a record, used for deduplication and delete detection."""
    incremental: Incremental | None = None
    """Incremental loading (CDC); omit for full refresh."""
    full_refresh: FullRefresh | None = None
    """Snapshot settings for non-incremental streams."""
    deletes: Deletes | None = None
    """Delete detection by periodic snapshot comparison."""
    matrix: dict[str, list[Any]] | None
    """Run the stream once per value (each becomes a partition with its own state)."""
    matrix_from: MatrixFrom | None
    """Take partition values from another stream."""
    parent: Parent | None = None
    """Make this a child stream driven by a parent's records."""
    pii: StreamPii
    """PII protection for this stream."""
    integrity: Integrity
    """Extraction-completeness checks."""
    destination: Destination
    """Where and how this stream lands (inherits project → profile → source)."""
    limits: Limits
    """Safety limits (inherit from the source)."""

    @field_validator("primary_key", mode="before")
    @classmethod
    def _pk_as_list(cls, v: Any) -> Any:
        return [v] if isinstance(v, str) else v

    @model_validator(mode="after")
    def _consistency(self) -> Stream:
        needs = {"graphql": self.graphql, "soap": self.soap, "report": self.steps}
        if self.type in needs and needs[self.type] is None:
            block = "steps" if self.type == "report" else self.type
            raise ValueError(f"stream type '{self.type}' requires a '{block}' block")
        if self.type in {"rest", "file"} and self.request is None:
            raise ValueError(f"stream type '{self.type}' requires a 'request' block")
        if self.incremental and self.full_refresh:
            raise ValueError("choose either 'incremental' or 'full_refresh', not both")
        if self.deletes and not self.primary_key:
            raise ValueError("'deletes' needs 'primary_key' to compare snapshots")
        if self.matrix and self.matrix_from:
            raise ValueError("use either 'matrix' or 'matrix_from', not both")
        if self.matrix is not None and any(not values for values in self.matrix.values()):
            raise ValueError("every matrix key needs at least one value")
        return self


# ---------------------------------------------------------------- source file


class Source(Model):
    name: Name
    """Source name; becomes a lake folder (lowercase, digits, underscores)."""
    description: str | None
    """Free text shown in docs, the UI and reports."""
    base_url: str
    """API base URL (http:// or https://)."""
    headers: dict[str, str]
    """Headers sent with every request."""
    auth: Auth
    """Authentication."""
    rate_limit: RateLimit
    """Request rate and concurrency limits."""
    retry: Retry
    """Retries, timeouts and circuit breaker."""
    network: Network
    """Proxy, custom CA, mTLS and TLS settings (inherits from the project)."""
    limits: Limits
    """Safety limits for every stream of this source."""
    destination: dict[str, Any]
    """Destination overrides for every stream of this source."""

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http:// or https://")
        return v.rstrip("/")


def poison_skippable(spec: Paginator) -> bool:
    """Can a poisoned page be stepped over (`on_poison_page: skip`)? Only when the next request
    doesn't come from the page's own body: no paging, page numbers, offsets, or time windows of those."""
    if isinstance(spec, TimeWindowPaginator):
        return spec.inner is None or poison_skippable(spec.inner)
    return isinstance(spec, NonePaginator | PageNumberPaginator | OffsetLimitPaginator)


class SourceFile(Model):
    spec_version: Literal[1]
    """Spec format version."""
    source: Source
    """The API connection."""
    defaults: dict[str, Any] | None = None
    """Stream settings shared by every stream of this source."""
    streams: dict[Name, Stream] = Field(min_length=1)
    """Datasets extracted from this source."""


# ---------------------------------------------------------------- project


class Lock(Model):
    mode: Literal["wait", "skip"]
    """When a stream is already running: wait for it, or skip this run."""
    ttl: Duration
    """Lease length; renewed while running, taken over when expired."""
    wait_timeout: Duration
    """Maximum wait in wait mode."""


class RunLimits(Model):
    max_runtime: Duration | None
    """Stop the whole run cleanly after this long."""


class Run(Model):
    max_concurrency: int = Field(ge=1)
    """Most streams and partitions run in parallel; fewer when memory or CPU would not fit (ADR-012)."""
    lock: Lock
    """Overlap protection between runs."""
    limits: RunLimits
    """Run-wide safety limits."""


class Retention(Model):
    keep_days: int | None = Field(ge=1)
    """Delete superseded and expired runs older than this (due prune)."""
    keep_runs: int | None = Field(ge=1)
    """Keep at most this many runs per window."""


class ProjectPii(Model):
    detect: list[PiiDetector]
    """Detectors applied to every stream unless the stream overrides them."""
    default_action: PiiAction
    """Action for detected fields without an explicit rule."""
    salt: OptSecretStr
    """Salt for hashing, as a `${…}` reference (keeps hashes stable but unguessable)."""


class SlackChannel(Model):
    type: Literal["slack"]
    """Slack incoming webhook."""
    webhook: SecretStr
    """Webhook URL, as a `${…}` reference."""
    channel: str | None = None
    """Channel override, if the webhook allows it."""


class TeamsChannel(Model):
    type: Literal["teams"]
    """Microsoft Teams incoming webhook."""
    webhook: SecretStr
    """Webhook URL, as a `${…}` reference."""


class GChatChannel(Model):
    type: Literal["gchat"]
    """Google Chat webhook."""
    webhook: SecretStr
    """Webhook URL, as a `${…}` reference."""


class DiscordChannel(Model):
    type: Literal["discord"]
    """Discord webhook."""
    webhook: SecretStr
    """Webhook URL, as a `${…}` reference."""


class PagerDutyChannel(Model):
    type: Literal["pagerduty"]
    """PagerDuty Events API v2."""
    routing_key: SecretStr
    """Integration routing key, as a `${…}` reference."""


class WebhookChannel(Model):
    type: Literal["webhook"]
    """Generic JSON webhook."""
    url: SecretStr
    """Target URL, as a `${…}` reference (URLs often embed tokens)."""
    headers: dict[str, str] | None = None
    """Extra headers."""


class Smtp(Model):
    host: str
    """SMTP server host."""
    port: int = Field(ge=1)
    """SMTP server port."""
    user: str | None = None
    """SMTP user name."""
    password: OptSecretStr = None
    """SMTP password, as a `${…}` reference."""
    starttls: bool | None = None
    """Upgrade the connection with STARTTLS."""


class EmailChannel(Model):
    type: Literal["email"]
    """Email via SMTP."""
    smtp: Smtp
    """SMTP server settings."""
    to: list[str] = Field(min_length=1)
    """Recipients."""
    from_: str | None = Field(default=None, alias="from")
    """Sender address."""


Channel = Annotated[
    SlackChannel
    | TeamsChannel
    | GChatChannel
    | DiscordChannel
    | PagerDutyChannel
    | WebhookChannel
    | EmailChannel,
    Field(discriminator="type"),
]

# Event names are part of the product contract (LLD §5), not tunable behaviour.
EVENTS = frozenset(
    {
        "run.started", "run.succeeded", "run.failed", "stream.failed",
        "integrity.warned", "integrity.failed", "volume.collapsed", "records.rejected",
        "limit.exceeded", "page.poisoned", "circuit.opened",
        "lock.skipped", "lock.stale_taken", "commit.superseded", "pii.detected", "pii.unsalted",
    }
)  # fmt: skip


class AlertRule(Model):
    on: list[str] = Field(min_length=1)
    """Events that trigger this rule."""
    channels: list[str] = Field(min_length=1)
    """Channel names (from alerts.channels) to notify."""
    throttle: Duration | None = None
    """Send at most one identical alert per this period."""
    enabled: bool | None = None
    """Set false to keep the rule but switch it off."""

    @field_validator("on")
    @classmethod
    def _known_events(cls, v: list[str]) -> list[str]:
        unknown = sorted(set(v) - EVENTS)
        if unknown:
            raise ValueError(f"unknown event(s) {unknown}; known: {sorted(EVENTS)}")
        return v


class Alerts(Model):
    branding: bool
    """Show the small 'DUE · by Abhishek Manjunatha' footer in alerts."""
    channels: dict[Name, Channel]
    """Named notification channels."""
    rules: list[AlertRule]
    """Which events go to which channels."""

    @model_validator(mode="after")
    def _rules_reference_channels(self) -> Alerts:
        for i, rule in enumerate(self.rules):
            missing = [c for c in rule.channels if c not in self.channels]
            if missing:
                raise ValueError(f"rules[{i}] references undefined channel(s) {missing}")
        return self


class Otel(Model):
    enabled: bool
    """Export run metrics via OpenTelemetry (extra: otel)."""
    endpoint: str | None
    """OTLP endpoint."""


class OpenLineage(Model):
    enabled: bool
    """Emit OpenLineage run events."""
    url: str | None
    """OpenLineage endpoint."""


class Observe(Model):
    log_format: Literal["pretty", "json"]
    """Console logs for humans (pretty) or machines (json)."""
    report: bool
    """Write an HTML report for every run."""
    otel: Otel
    """OpenTelemetry metrics."""
    openlineage: OpenLineage
    """OpenLineage events."""


class Engine(Model):
    memory: str = "auto"
    """Process memory budget: `auto` (container limit, else 512MB) or a size like `1GB`."""
    dedup_memory_records: Annotated[int, Field(ge=1)] | Literal["auto"] = "auto"
    """Keys kept in memory for deduplication before spilling to disk (`auto`: from the budget)."""
    keyindex_memory_rows: Annotated[int, Field(ge=1)] | Literal["auto"] = "auto"
    """Lookback-index rows kept in memory before spilling to disk (`auto`: from the budget)."""
    keyindex_max_rows: int = Field(ge=1)
    """Warn above this lookback-index size (consider a smaller lookback)."""
    parquet_row_group_bytes: ByteSize | Literal["auto"] = "auto"
    """Parquet row group in uncompressed Arrow bytes (`auto`: from the budget; at least one batch)."""

    @field_validator("memory")
    @classmethod
    def _memory(cls, value: str) -> str:
        if str(value).lower() != "auto":
            parse_size(value)  # a size like 512MB or 2GB
        return str(value)


class Ui(Model):
    host: str
    """Address the local UI binds to (keep it on localhost)."""
    port: int = Field(ge=1, le=65535)  # due: allow-literal — TCP port range (protocol fact)
    """Port of the local UI."""


class Param(Model):
    """Declaration of one `${NAME}` placeholder (SPEC §4a, Change 7)."""

    type: Literal["string", "integer", "number", "boolean", "url", "email", "duration"]
    """Expected value type."""
    required: bool
    """The variable must be set (no default)."""
    default: str | int | float | bool | None
    """Value used when the variable is not set (only when required is false)."""
    secret: bool
    """The value is sensitive: never printed in messages, logs or reports."""
    pattern: str | None
    """Regex the raw value must match (Python syntax, searched from the start)."""
    allowed: list[str | int | float | bool] | None
    """The value must be one of these."""
    min: float | None
    """Minimum: the number for integer/number, the length for other types."""
    max: float | None
    """Maximum: the number for integer/number, the length for other types."""
    description: str | None
    """What the placeholder is for (shown in docs, the UI and error messages)."""

    @model_validator(mode="after")
    def _consistent(self) -> Param:
        if self.required and self.default is not None:
            raise ValueError("a required param cannot have a default; set 'required: false' to use one")
        if self.pattern is not None:
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(f"pattern is not a valid regex: {exc}") from exc
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min must not be greater than max")
        if self.default is not None:
            from due.spec.params import check_value  # local import: params depends on models

            problems = check_value("default", self, str(self.default), quote=True)
            if problems:
                raise ValueError(f"default does not satisfy its own rules: {problems[0]}")
        return self


class Project(Model):
    spec_version: Literal[1]
    """Spec format version."""
    name: ProjectName
    """Project name (lowercase, digits, underscores, hyphens)."""
    default_profile: Name
    """Profile used when none is given (--profile or DUE_PROFILE)."""
    vars: dict[str, Any]
    """Reusable values, available as `{{ var.<name> }}`."""
    params: dict[ParamName, Param]
    """Declarations of `${NAME}` placeholders: required/optional, type and validation."""
    sources: str | list[str]
    """Glob(s) of source files, relative to the project folder."""
    profiles: dict[Name, dict[str, Any]]
    """Named overlays of project settings (e.g. dev, prod)."""
    destination: Destination
    """Default lake destination for every stream."""
    run: Run
    """Run-wide concurrency, locking and limits."""
    retention: Retention
    """How long superseded and old runs are kept."""
    pii: ProjectPii
    """Project-wide PII detection and default action."""
    alerts: Alerts
    """Notification channels and rules."""
    observe: Observe
    """Logs, reports, metrics and lineage."""
    network: Network
    """Default network settings for every source."""
    engine: Engine
    """Engine memory and buffer tuning."""
    ui: Ui
    """Local web UI settings."""


TimeWindowPaginator.model_rebuild()
