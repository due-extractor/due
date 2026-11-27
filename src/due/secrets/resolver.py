"""Resolve `${…}` references at runtime. Values are cached per resolver and redacted in output."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from due.errors import MissingExtra, SecretError
from due.secrets.dotenv import read_dotenv
from due.secrets.refs import REF_RE, SecretRef, parse_ref

Provider = Callable[[SecretRef], str]
_REDACTED = "***"


def _keyring(ref: SecretRef) -> str:
    try:
        import keyring
    except ImportError as exc:
        raise MissingExtra("keyring", "OS keyring secrets") from exc
    service, _, user = ref.name.partition("/")
    value = keyring.get_password(service, user)
    if value is None:
        raise SecretError(f"{ref.raw}: no keyring entry for service '{service}', user '{user}'")
    return str(value)


def _aws_sm(ref: SecretRef) -> str:
    try:
        import boto3
    except ImportError as exc:
        raise MissingExtra("secrets-aws", "AWS Secrets Manager secrets") from exc
    value = boto3.client("secretsmanager").get_secret_value(SecretId=ref.name)["SecretString"]
    if ref.key is None:
        return str(value)
    try:
        return str(json.loads(value)[ref.key])
    except (ValueError, KeyError) as exc:
        raise SecretError(f"{ref.raw}: secret is not JSON or has no field '{ref.key}'") from exc


def _gcp_sm(ref: SecretRef) -> str:
    try:
        from google.cloud import secretmanager
    except ImportError as exc:
        raise MissingExtra("secrets-gcp", "GCP Secret Manager secrets") from exc
    name = ref.name if "/versions/" in ref.name else f"{ref.name}/versions/latest"
    response = secretmanager.SecretManagerServiceClient().access_secret_version(name=name)
    return str(response.payload.data.decode("utf-8"))


def _azure_kv(ref: SecretRef) -> str:
    try:
        from azure.identity import DefaultAzureCredential
        from azure.keyvault.secrets import SecretClient
    except ImportError as exc:
        raise MissingExtra("secrets-azure", "Azure Key Vault secrets") from exc
    vault, _, name = ref.name.partition("/")
    url = (
        f"https://{vault}.vault.azure.net"  # due: allow-literal — Azure Key Vault DNS naming (protocol fact)
    )
    return str(SecretClient(vault_url=url, credential=DefaultAzureCredential()).get_secret(name).value)


DEFAULT_PROVIDERS: dict[str, Provider] = {
    "keyring": _keyring,
    "aws-sm": _aws_sm,
    "gcp-sm": _gcp_sm,
    "azure-kv": _azure_kv,
}


class SecretResolver:
    """Resolves references against the process environment, an optional `.env`, and providers.

    Real environment variables win over `.env` values. `defaults` (from declared `params`) apply
    only when a variable is unset and the reference has no inline `${NAME:-x}` default.
    """

    def __init__(
        self,
        env: Mapping[str, str] | None = None,
        dotenv: Path | None = None,
        providers: Mapping[str, Provider] | None = None,
        defaults: Mapping[str, str] | None = None,
    ) -> None:
        base = dict(read_dotenv(dotenv)) if dotenv else {}
        base.update(os.environ if env is None else env)
        self._env = base
        self._defaults = dict(defaults or {})
        self._providers = {**DEFAULT_PROVIDERS, **(providers or {})}
        self._cache: dict[str, str] = {}
        self._runtime: set[str] = set()

    def resolve_ref(self, ref: SecretRef) -> str:
        if ref.raw in self._cache:
            return self._cache[ref.raw]
        if ref.provider == "env":
            if ref.name in self._env:
                value = self._env[ref.name]
            elif ref.default is not None:
                value = ref.default
            elif ref.name in self._defaults:
                value = self._defaults[ref.name]
            else:
                raise SecretError(f"{ref.raw}: environment variable '{ref.name}' is not set")
        else:
            value = self._providers[ref.provider](ref)
        self._cache[ref.raw] = value
        return value

    def resolve(self, text: str) -> str:
        """Substitute every `${…}` in `text`."""
        return REF_RE.sub(lambda m: self.resolve_ref(parse_ref(m.group(1))), text)

    def is_available(self, ref: SecretRef) -> bool:
        """Cheap presence check for env references (other providers need network: assume yes)."""
        return (
            ref.provider != "env"
            or ref.name in self._env
            or ref.default is not None
            or ref.name in self._defaults
        )

    @property
    def environment(self) -> Mapping[str, str]:
        """Process environment merged over `.env` (what `${NAME}` resolves against)."""
        return self._env

    def remember(self, value: str) -> None:
        """Register a runtime secret (e.g. an OAuth2 token) so output is redacted for it too."""
        if value:
            self._runtime.add(value)

    @property
    def resolved_values(self) -> list[str]:
        return [v for v in self._cache.values() if v] + sorted(self._runtime)

    def redact(self, text: str) -> str:
        return redact(text, self.resolved_values)


def redact(text: str, secrets: Iterable[str]) -> str:
    """Replace every known secret value in `text` (longest first, so overlaps redact fully)."""
    for value in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(value, _REDACTED)
    return text
