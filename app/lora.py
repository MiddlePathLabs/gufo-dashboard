"""Gufo's text adapters: LoRA files and steering vectors, chosen per request.

Gufo registers adapters at start-up and numbers them. A request picks some with
``"lora": [{"id": 0, "scale": 1}]``; one that names none inherits the server's
defaults (``GET /lora-adapters``). A selection is kept here as a list of
``{"id", "scale"}`` without the zero-scale entries, so an empty list is stock.

This is separate from the ``projection`` field (see extract.py): the two are
recorded side by side and a client may use either.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .extract import MAX_ADAPTERS, as_str
from .extract import parse_lora as parse_entries

Selection = list[dict[str, Any]]


@dataclass(frozen=True)
class LoraAlias:
    """A model id of the dashboard's own: a served model plus a selection."""

    id: str
    model: str
    lora: tuple[tuple[int, float], ...]

    def entries(self) -> Selection:
        return [{"id": i, "scale": s} for i, s in self.lora]


def parse_adapters(payload: Any) -> list[dict[str, Any]] | None:
    """Gufo's /lora-adapters listing reduced to what the dashboard shows.

    Only the file name is kept, never its directory.
    """
    if not isinstance(payload, list):
        return None
    out: list[dict[str, Any]] = []
    for item in payload[:MAX_ADAPTERS]:
        if not isinstance(item, dict):
            return None
        entry = parse_entries([item])
        if entry is None:
            return None
        path = item.get("path")
        name = as_str(path.rsplit("/", 1)[-1], 128) if isinstance(path, str) else None
        steering = item.get("steering")
        out.append(
            {
                **entry[0],
                "name": name,
                "kind": steering if steering in ("ablation", "addition") else "lora",
            }
        )
    return out


def describe(selection: Selection, adapters: list[dict[str, Any]] | None) -> Selection:
    """A selection's non-zero entries by id, with the registered name and kind."""
    known = {a["id"]: a for a in adapters or ()}
    return [
        {
            "id": e["id"],
            "scale": e["scale"],
            "name": known.get(e["id"], {}).get("name"),
            "kind": known.get(e["id"], {}).get("kind"),
        }
        for e in sorted(selection, key=lambda e: e["id"])
        if e["scale"] != 0
    ]


def effective(
    selection: Selection | None,
    source: str | None,
    adapters: list[dict[str, Any]] | None,
) -> tuple[str | None, str | None]:
    """The (lora, lora_source) columns of a request.

    Without a selection of its own the request ran with the defaults last
    polled. Servers with no adapter registered record nothing.
    """
    if selection is not None:
        chosen = describe(selection, adapters)
    elif source is None and adapters:
        chosen, source = describe(adapters, adapters), "default"
    else:
        return None, None
    return json.dumps(chosen, separators=(",", ":")), source


def decode(value: Any) -> Selection | None:
    """The stored `lora` column as a list; None when nothing was recorded."""
    if not isinstance(value, str):
        return None
    try:
        out = json.loads(value)
    except ValueError:
        return None
    return out if isinstance(out, list) else None


def parse_aliases(text: str) -> tuple[LoraAlias, ...]:
    """LORA_MODEL_ALIASES: {"alias": {"model": "served-id", "lora": [...]}}."""
    if not text.strip():
        return ()
    error = ValueError(
        "LORA_MODEL_ALIASES must be a JSON object like "
        '{"my-alias": {"model": "served-id", "lora": [{"id": 0, "scale": 1}]}}'
    )
    try:
        raw = json.loads(text)
    except ValueError:
        raise error from None
    if not isinstance(raw, dict):
        raise error
    out = []
    for ident, spec in raw.items():
        model = as_str(spec.get("model"), 128) if isinstance(spec, dict) else None
        entries = parse_entries(spec.get("lora")) if isinstance(spec, dict) else None
        if as_str(ident, 128) is None or model is None or entries is None:
            raise error
        if model in raw:
            raise ValueError("LORA_MODEL_ALIASES: an alias must name a served model, not an alias")
        out.append(LoraAlias(ident, model, tuple((e["id"], e["scale"]) for e in entries)))
    return tuple(out)
