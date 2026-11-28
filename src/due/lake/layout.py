"""Lake paths (HLD §8, ADR-007), all relative to the lake root.

<source>/<stream>/
  data/dt=<YYYY-MM-DD>/[p=<partition>/]win=<window_id>/att=<attempt_id>/part-00000.ndjson.gz
  _rejected/dt=<YYYY-MM-DD>/[p=<partition>/]att=<attempt_id>/part-00000.ndjson.gz
  _due/state/<partition>.json · current/<partition>/<window_id>.json · manifests/<attempt>.json
  _due/staging/<attempt>/ · trash/<attempt>/ · keys/<partition>/recent.ndjson.gz · lock.json
<root>/_due/runs/<run_id>.json
"""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_PARTITION = "_default"


@dataclass(frozen=True)
class StreamLayout:
    source: str
    stream: str

    @property
    def base(self) -> str:
        return f"{self.source}/{self.stream}"

    @property
    def meta(self) -> str:
        return f"{self.base}/_due"

    @staticmethod
    def part_key(partition: str | None) -> str:
        return partition or DEFAULT_PARTITION

    def state(self, partition: str | None) -> str:
        return f"{self.meta}/state/{self.part_key(partition)}.json"

    def pointer(self, partition: str | None, window_id: str) -> str:
        return f"{self.meta}/current/{self.part_key(partition)}/{_safe(window_id)}.json"

    def pointers_dir(self, partition: str | None) -> str:
        return f"{self.meta}/current/{self.part_key(partition)}"

    def manifest(self, attempt: str) -> str:
        return f"{self.meta}/manifests/{attempt}.json"

    def staging(self, attempt: str) -> str:
        return f"{self.meta}/staging/{attempt}"

    def trash(self, attempt: str) -> str:
        return f"{self.meta}/trash/{attempt}"

    def keys(self, partition: str | None) -> str:
        return f"{self.meta}/keys/{self.part_key(partition)}/recent.ndjson.gz"

    @property
    def lock(self) -> str:
        return f"{self.meta}/lock.json"

    def data_dir(self, dt: str, partition: str | None, window_id: str, attempt: str) -> str:
        p = f"p={partition}/" if partition else ""
        return f"{self.base}/data/dt={dt}/{p}win={_safe(window_id)}/att={attempt}"

    def rejected_dir(self, dt: str, partition: str | None, attempt: str) -> str:
        p = f"p={partition}/" if partition else ""
        return f"{self.base}/_rejected/dt={dt}/{p}att={attempt}"


def run_summary(run_id: str) -> str:
    return f"_due/runs/{run_id}.json"


def _safe(window_id: str) -> str:
    """Window ids are path segments: keep them filesystem-safe on every OS."""
    return window_id.replace(":", "-").replace("@", "_at_").replace("/", "_")
