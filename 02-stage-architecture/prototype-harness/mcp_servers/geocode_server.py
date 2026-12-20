"""Offline demo geocoding: never contact an external service or read arbitrary files."""
from __future__ import annotations

import unicodedata

from .schemas import GeocodeEntry, GeocodeInput, GeocodeResult, canonical_json
from .security import Session


def normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


class GeocodeCatalog:
    def __init__(self, entries: list[GeocodeEntry]):
        self._entries = {}
        for entry in entries:
            checked = GeocodeEntry.model_validate_json(canonical_json(entry))
            key = (normalize(checked.address), normalize(checked.locality))
            if key in self._entries:
                raise ValueError("duplicate address key")
            self._entries[key] = canonical_json(checked)

    def lookup(self, args: GeocodeInput) -> GeocodeResult:
        key = (normalize(args.address), normalize(args.locality))
        data = self._entries.get(key)
        if data is None:
            return GeocodeResult(status="unknown", candidates=[])
        candidates = GeocodeEntry.model_validate_json(data).candidates
        return GeocodeResult(status="unique" if len(candidates) == 1 else "ambiguous",
                             candidates=candidates)


def geocode_address(args: GeocodeInput, catalog: GeocodeCatalog, session: Session) -> GeocodeResult:
    session.authorize("geocode_address")
    return catalog.lookup(args)
