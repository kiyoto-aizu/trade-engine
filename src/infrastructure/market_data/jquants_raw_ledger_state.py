"""Read-only adapter exposing the raw-store ledger state per dataset and date."""

from __future__ import annotations

from datetime import date
import sqlite3

import pyarrow as pa

from src.domain.jquants_backfill_plan import BackfillDatasetBusyError, BackfillInputVerificationError
from src.domain.jquants_datasets import ENDPOINTS
from src.infrastructure.market_data.jquants_canonical_store import (
    JQuantsCanonicalError, JQuantsCanonicalStore, JQuantsStaleSchemaError,
)
from src.infrastructure.market_data.jquants_raw_store import (
    JQuantsDatasetAlreadyRunningError, JQuantsRawStore, JQuantsRawStoreError,
)


class RawStoreLedgerState:
    def __init__(self, raw_store: JQuantsRawStore, canonical_store: JQuantsCanonicalStore) -> None:
        self._raw_store = raw_store
        self._canonical_store = canonical_store

    def state(self, dataset: str, target_date: date) -> str | None:
        if dataset == "minute":
            state = self._raw_store.get_state_for(
                kind=dataset, endpoint=ENDPOINTS[dataset],
                conditions={"date": target_date.isoformat()},
            )
            return None if state is None else state.value
        try:
            state = self._raw_store.get_state_for(
                kind=dataset, endpoint=ENDPOINTS[dataset],
                conditions={"date": target_date.isoformat()},
            )
            if dataset == "master" or (state is not None and state.value == "COMPLETE"):
                with self._raw_store.publication_read_lock(
                    kind=dataset, endpoint=ENDPOINTS[dataset],
                    conditions={"date": target_date.isoformat()},
                ):
                    return self._state(dataset, target_date)
            return None if state is None else state.value
        except JQuantsDatasetAlreadyRunningError:
            raise BackfillDatasetBusyError(target_date) from None
        except (JQuantsCanonicalError, JQuantsRawStoreError, OSError, sqlite3.Error,
                ValueError, KeyError, TypeError, pa.ArrowException) as exc:
            raise BackfillInputVerificationError(target_date) from exc

    def _state(self, dataset: str, target_date: date) -> str | None:
        state = self._raw_store.get_state_for(
            kind=dataset, endpoint=ENDPOINTS[dataset],
            conditions={"date": target_date.isoformat()},
        )
        if dataset in ("daily", "master") and state is not None and state.value == "COMPLETE":
            raw = self._raw_store.resolve_published(
                kind=dataset, endpoint=ENDPOINTS[dataset],
                conditions={"date": target_date.isoformat()},
            )
            try:
                canonical = self._canonical_store.current_manifest(dataset, target_date.isoformat())
            except JQuantsStaleSchemaError:
                return "CANONICAL_INCOMPLETE"
            try:
                attempt = self._canonical_store.read_attempt(dataset, target_date.isoformat())
            except (OSError, ValueError):
                raise JQuantsCanonicalError("Canonical attempt could not be verified") from None
            if raw is None:
                return "FAILED"
            if (
                canonical is None
                or canonical["raw_generation_id"] != raw.manifest["generation_id"]
                or canonical["transformer_version"] != self._canonical_store.transformer_version
                or not isinstance(attempt, dict)
                or attempt.get("state") != "VALIDATED"
                or attempt.get("generation_id") != canonical["generation_id"]
            ):
                return "CANONICAL_INCOMPLETE"
        return None if state is None else state.value
