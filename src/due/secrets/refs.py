"""Parse `${…}` references.

Forms:
  ${NAME}                     environment variable (or .env)
  ${NAME:-default}            environment variable with a default
  ${keyring:service/user}     OS keyring              (extra: keyring)
  ${aws-sm:secret-id#key}     AWS Secrets Manager     (extra: secrets-aws); `#key` picks a JSON field
  ${gcp-sm:projects/p/secrets/s[/versions/v]}  GCP Secret Manager (extra: secrets-gcp)
  ${azure-kv:vault/name}      Azure Key Vault         (extra: secrets-azure)
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from due.errors import SecretError

REF_RE = re.compile(r"\$\{([^{}]*)\}")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
PROVIDERS = frozenset({"env", "keyring", "aws-sm", "gcp-sm", "azure-kv"})


@dataclass(frozen=True)
class SecretRef:
    raw: str  # the full `${…}` text
    provider: str
    name: str
    default: str | None = None
    key: str | None = None  # JSON field (aws-sm)


def parse_ref(body: str) -> SecretRef:
    """Parse the inside of `${…}`."""
    raw = "${" + body + "}"
    scheme, sep, rest = body.partition(":")
    if sep and scheme in PROVIDERS - {"env"}:
        if not rest:
            raise SecretError(f"{raw}: missing secret name after '{scheme}:'")
        if scheme == "keyring" and "/" not in rest:
            raise SecretError(f"{raw}: keyring references look like ${{keyring:service/user}}")
        if scheme == "azure-kv" and rest.count("/") != 1:
            raise SecretError(f"{raw}: azure-kv references look like ${{azure-kv:vault/name}}")
        if scheme == "gcp-sm" and not rest.startswith("projects/"):
            raise SecretError(f"{raw}: gcp-sm references look like ${{gcp-sm:projects/<p>/secrets/<s>}}")
        name, _, key = rest.partition("#") if scheme == "aws-sm" else (rest, "", "")
        return SecretRef(raw=raw, provider=scheme, name=name, key=key or None)
    name, has_default, default = body.partition(":-")
    if not _ENV_NAME.match(name):
        if sep and scheme not in PROVIDERS:
            raise SecretError(f"{raw}: unknown secret provider '{scheme}'; use one of {sorted(PROVIDERS)}")
        raise SecretError(f"{raw}: invalid environment variable name '{name}'")
    return SecretRef(raw=raw, provider="env", name=name, default=default if has_default else None)


def find_refs(text: str) -> list[SecretRef]:
    """All references in `text`; raises SecretError on a malformed one."""
    return [parse_ref(m.group(1)) for m in REF_RE.finditer(text)]
