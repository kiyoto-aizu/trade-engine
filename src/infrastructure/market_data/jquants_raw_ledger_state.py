"""Read-only adapter exposing the raw-store ledger state per dataset and date."""

from __future__ import annotations

from datetime import date

from src.domain.jquants_datasets import ENDPOINTS
from src.infrastructure.market_data.jquants_canonical_store import (
    JQuantsCanonicalError, JQuantsCanonicalStore,
)
from src.infrastructure.market_data.jquants_raw_store import JQuantsRawStore


class RawStoreLedgerState:
    def __init__(self, raw_store: JQuantsRawStore, canonical_store: JQuantsCanonicalStore) -> None:
        self._raw_store = raw_store
        self._canonical_store = canonical_store

    def state(self, dataset: str, target_date: date) -> str | None:
        if dataset == "master":
            with self._raw_store.publication_read_lock(
                kind=dataset, endpoint=ENDPOINTS[dataset],
                conditions={"date": target_date.isoformat()},
            ):
                return self._state(dataset, target_date)
        return self._state(dataset, target_date)

    def _state(self, dataset: str, target_date: date) -> str | None:
        state = self._raw_store.get_state_for(
            kind=dataset, endpoint=ENDPOINTS[dataset],
            conditions={"date": target_date.isoformat()},
        )
        if dataset == "master" and state is not None and state.value == "COMPLETE":
            raw = self._raw_store.resolve_published(
                kind=dataset, endpoint=ENDPOINTS[dataset],
                conditions={"date": target_date.isoformat()},
            )
            canonical = self._canonical_store.current_manifest(dataset, target_date.isoformat())
            try:
                attempt = self._canonical_store.read_attempt(dataset, target_date.isoformat())
            except (OSError, ValueError):
                raise JQuantsCanonicalError("Master attempt could not be verified") from None
            if (
                raw is None or canonical is None
                or canonical["raw_generation_id"] != raw.manifest["generation_id"]
                or not isinstance(attempt, dict)
                or attempt.get("state") != "VALIDATED"
                or attempt.get("generation_id") != canonical["generation_id"]
            ):
                return "FAILED"
        return None if state is None else state.value
