"""A config version's model catalog — a read, never a decision: the
lifecycle resolves the version a session runs, this module only reads what
it is handed. A missing or unparseable file is a CatalogError, not an empty
catalog: an empty picker reads "no models configured" when the fault is a
broken sync."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: The two files a catalog is read from, inside a config version dir.
MODELS_FILE = "models.json"
SETTINGS_FILE = "settings.json"


#: The default the config must pin (settings.json defaultProvider +
#: defaultModel): unpinned, pi starts first-available and the default moves
#: with the file's order.
PINNED_DEFAULT = ("omnissiah", "default")


class CatalogError(RuntimeError):
    """The version carries no usable catalog (missing file, bad JSON, a
    default pin that names no declared model). The API maps it to 503."""


@dataclass(frozen=True)
class ModelRef:
    """Named by the provider+id pair — the same ``id`` can be served by
    several providers."""

    provider: str
    id: str
    name: str
    input: tuple[str, ...]
    context_window: int | None = None
    max_tokens: int | None = None

    @property
    def key(self) -> str:
        """The picker/cache key."""
        return f"{self.provider}/{self.id}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "id": self.id,
            "name": self.name,
            "input": list(self.input),
            "contextWindow": self.context_window,
            "maxTokens": self.max_tokens,
        }


@dataclass(frozen=True)
class Catalog:
    """A version's models plus the default a new session boots."""

    version: str
    default: ModelRef | None
    models: tuple[ModelRef, ...]

    def find(self, provider: str, model_id: str) -> ModelRef | None:
        for m in self.models:
            if m.provider == provider and m.id == model_id:
                return m
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "default": self.default.as_dict() if self.default else None,
            "models": [m.as_dict() for m in self.models],
        }


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _models_of(pid: str, provider: dict[str, Any]) -> list[ModelRef]:
    out: list[ModelRef] = []
    for entry in provider.get("models") or []:
        if not isinstance(entry, dict) or not entry.get("id"):
            raise CatalogError(f"{pid}: a models[] entry has no id")
        mid = str(entry["id"])
        raw_input = entry.get("input") or ["text"]
        out.append(
            ModelRef(
                provider=pid,
                id=mid,
                name=str(entry.get("name") or mid),
                input=tuple(str(i) for i in raw_input),
                context_window=_int_or_none(entry.get("contextWindow")),
                max_tokens=_int_or_none(entry.get("maxTokens")),
            )
        )
    return out


def read_catalog(config_lower: str, version: str) -> Catalog:
    """Read the catalog of the config version at ``config_lower``. The
    default pin must name a declared model: pi resolves it itself and falls
    back silently, so a bad pin is only caught here."""
    lower = Path(config_lower)
    try:
        models_doc = json.loads((lower / MODELS_FILE).read_text())
    except OSError as e:
        raise CatalogError(f"{version}/{MODELS_FILE}: {e}") from e
    except (ValueError, UnicodeDecodeError) as e:
        raise CatalogError(f"{version}/{MODELS_FILE}: not valid JSON ({e})") from e
    try:
        settings_doc = json.loads((lower / SETTINGS_FILE).read_text())
    except FileNotFoundError:
        settings_doc = {}  # no settings.json: no default pin
    except (OSError, ValueError, UnicodeDecodeError) as e:
        raise CatalogError(f"{version}/{SETTINGS_FILE}: {e}") from e

    providers = models_doc.get("providers")
    if not isinstance(providers, dict):
        raise CatalogError(f"{version}/{MODELS_FILE}: no providers object")
    models: list[ModelRef] = []
    for pid, provider in providers.items():
        if not isinstance(provider, dict):
            raise CatalogError(f"{version}/{MODELS_FILE}: provider {pid} is not an object")
        models.extend(_models_of(str(pid), provider))
    if not models:
        raise CatalogError(f"{version}/{MODELS_FILE}: declares no models")

    dprov = settings_doc.get("defaultProvider") if isinstance(settings_doc, dict) else None
    did = settings_doc.get("defaultModel") if isinstance(settings_doc, dict) else None
    if bool(dprov) != bool(did):
        raise CatalogError(
            f"{version}/{SETTINGS_FILE} pins defaultProvider={dprov!r} "
            f"defaultModel={did!r}: pi needs both or neither"
        )
    default = None
    if dprov:
        default = find_or_raise(models, str(dprov), str(did), version)
    return Catalog(version=version, default=default, models=tuple(models))


def find_or_raise(
    models: list[ModelRef] | tuple[ModelRef, ...],
    provider: str,
    model_id: str,
    version: str,
) -> ModelRef:
    """Resolve a (provider, id) pair against a version's catalog, loudly."""
    ref = next(
        (m for m in models if m.provider == provider and m.id == model_id), None
    )
    if ref is None:
        raise CatalogError(
            f"{version} pins {provider}/{model_id} as the default, but its "
            f"{MODELS_FILE} does not declare it"
        )
    return ref
