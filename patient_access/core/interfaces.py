"""The plugs. Core depends on these Protocols; implementations live one layer out.

A pull runs in five phases:

    1. open      the host authenticates the patient and builds a Participant   (host code)
    2. pick      the patient chooses where to connect                          Directory
    3. authorize SMART launch, callback, token exchange, job created           Directory, AuthAttemptStore,
                                                                              JobStore, JobDispatcher
    4. fetch     every granted type and its documents into the spool          Spool, SpoolHandle, BlobWriter
    5. deliver   the spool rendered as one document Bundle and stored         ObjectSink, DeliveryProgress

Phases 1-3 run in the web process (`flow.py`); 4-5 run in a worker (`pipeline.run_job`). The
in-memory implementations in `patient_access.testing.memory` are the reference behaviour.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta
from typing import Protocol

from pydantic import SecretStr

from .lease import Lease
from .models import (
    A,
    AuthAttempt,
    BlobMeta,
    Connection,
    Endpoint,
    Job,
    JobId,
    JsonObject,
    PendingUpload,
    S3Receipt,
    Selection,
    SpoolIndex,
)
from .settings import S3Settings
from .source_settings import SourceSettings


class Directory(Protocol):
    """Who the patient can connect to, and how. JHE maps it over its EhrVendor, EhrBrand and
    EhrBrandLocation rows; it is the only code that reads those tables."""

    def selection(self, selection_id: str) -> Selection:
        """The selection a picker id refers to. Raises KeyError when unknown."""
        ...

    def settings_for(self, endpoint: Endpoint) -> SourceSettings:
        """Registration and fetch profile for an endpoint. Called at launch, at the callback and
        once per worker run, never stored, so a changed client id takes effect on the next call.
        Raises KeyError when the endpoint's vendor is not set up for connection."""
        ...


class AuthAttemptStore(Protocol[A]):
    """Phase 3's pending authorizations, keyed by the OAuth `state`. Implementations encrypt the
    PKCE verifier at rest."""

    def create(self, attempt: AuthAttempt[A]) -> None: ...

    def consume(self, state: str) -> AuthAttempt[A]:
        """The callback's single read. Marks the attempt used, so a replayed callback finds
        nothing. Raises KeyError when the state is unknown, expired or already used."""
        ...

    def sweep(self, older_than: timedelta) -> int:
        """Delete attempts that expired longer ago than `older_than`. Returns how many."""
        ...


class JobStore(Protocol[A]):
    """Where jobs live from the callback to the end of delivery. The pipeline saves after every
    step, so a worker that dies leaves an honest row to resume from. Claiming is here too: a
    lease on the row is what stops the thread and the cron sweep running the same job, and every
    write by a worker is fenced by its lease (see `lease.py`)."""

    def create(self, job: Job[A]) -> Job[A]:
        """Persist a new job and return it with its id assigned."""
        ...

    def get(self, job_id: JobId) -> Job[A]:
        """Raises KeyError."""
        ...

    def save(self, job: Job[A], lease: Lease) -> None:
        """Write the whole record back, credentials included (encrypted), only while `lease`'s
        worker still owns the row. Raises LeaseLost otherwise."""
        ...

    def claim(self, job_id: JobId, worker: str, lease: timedelta) -> bool:
        """Lease one named job, only if it is not terminal and not leased by someone else."""
        ...

    def claim_next(
        self, worker: str, lease: timedelta, retry_after: timedelta, exclude: frozenset[JobId] = frozenset()
    ) -> JobId | None:
        """Lease the oldest runnable job not in `exclude`: queued, abandoned mid-run (no lease, or
        an expired one), or failed and last touched longer than `retry_after` ago."""
        ...

    def renew(self, job_id: JobId, worker: str, lease: timedelta) -> bool:
        """Extend a lease this worker holds. False when it no longer holds it."""
        ...

    def release(self, job_id: JobId, worker: str) -> None: ...

    def record_crash(self, lease: Lease) -> int:
        """Count a run that raised out of the pipeline; returns the count. Works on the row's own
        columns, so it holds even when the job body cannot be loaded."""
        ...

    def fail_crashed(self, lease: Lease, failure: str) -> None:
        """End a job that keeps crashing: terminal, credentials cleared, without loading the body
        (which may be what is broken). The sweep deletes its spool."""
        ...

    def live_spool_refs(self) -> frozenset[str]:
        """Spool refs of jobs that are not terminal: the spools the sweep must keep."""
        ...


class ConnectionStore(Protocol[A]):
    """Refresh tokens and what they are for, from the callback until the EHR refuses the token,
    the participant withdraws, or a newer connection replaces it. Implementations encrypt the
    token at rest. Every write is a targeted, conditional update rather than a whole-record save,
    so a worker renewing a token can never undo a withdrawal written at the same moment."""

    def create(self, connection: Connection[A]) -> Connection[A]:
        """Persist a new connection and return it with its id assigned. Any other usable
        connection of the same participant to the same endpoint is ended (replaced: its token is
        dropped, not revoked, since the EHR may tie it to the same grant)."""
        ...

    def get(self, connection_id: str) -> Connection[A]:
        """Raises KeyError."""
        ...

    def renewed(self, connection_id: str, refresh_token: SecretStr | None, now: datetime) -> None:
        """Record a refresh: a rotated token replaces the old one; None keeps the old one. Only
        while the connection is active."""
        ...

    def end(self, connection_id: str, reason: str, revoke: bool, now: datetime) -> None:
        """Stop using the connection. With `revoke` and a token held, it waits as ENDING for the
        sweep to revoke the token at the EHR; otherwise the token is dropped at once (ENDED)."""
        ...

    def active_for(self, ref: str) -> list[Connection[A]]:
        """A participant's usable connections: for the host to check each against its consent."""
        ...

    def end_for_participant(self, ref: str, reason: str, now: datetime) -> int:
        """`end(..., revoke=True)` for every usable connection of a participant. Returns how many."""
        ...

    def schedule_retry(self, connection_id: str, job_id: JobId, at: datetime, max_retries: int) -> int | None:
        """Ask for a repeat pull at `at` after `job_id` failed, if the connection is usable and
        fewer than `max_retries` have been started since the last success. Returns the retry's
        number (1-based), or None when none was scheduled."""
        ...

    def succeeded(self, connection_id: str, job_id: JobId) -> None:
        """A pull on the connection delivered: the retry count starts again."""
        ...

    def claim_due(self, now: datetime) -> Connection[A] | None:
        """Take one usable connection whose repeat pull is due, clearing the due time in the same
        step so no other sweep takes it. None when there is none."""
        ...

    def ending(self) -> list[Connection[A]]:
        """Connections waiting for their token to be revoked."""
        ...

    def revoked(self, connection_id: str, now: datetime) -> None:
        """The token was revoked (or cannot be): drop it, ENDED."""
        ...


class BlobWriter(Protocol):
    """One attachment being written into the spool, streamed. Nothing is visible until
    `commit`; `abort` (or never committing) leaves nothing behind."""

    def write(self, chunk: bytes) -> None: ...

    @property
    def size(self) -> int:
        """Plaintext bytes written so far."""
        ...

    def commit(self, *, content_type: str, referenced_by: str, source_url: str | None) -> BlobMeta:
        """Make the blob durable and visible; the spool computed size and SHA-256 as it went."""
        ...

    def abort(self) -> None: ...


class SpoolHandle(Protocol):
    """One job's spool, open. Resources are appended per type and read back in order; blobs are
    the documents the fetch downloaded. Everything is encrypted with the job's spool key."""

    ref: str

    def append(self, resource_type: str, resource: JsonObject) -> int:
        """Add one resource under its type. Returns the bytes written. Durable after `flush`."""
        ...

    def flush(self, resource_type: str) -> None:
        """Make the type durable: called before an outcome saying "ok" is saved."""
        ...

    def reset_type(self, resource_type: str) -> None:
        """Drop what an unfinished attempt wrote for this type, so it can be refetched."""
        ...

    def open_blob(self, blob_id: str) -> BlobWriter: ...

    def has_blob(self, blob_id: str) -> bool: ...

    def blob_meta(self, blob_id: str) -> BlobMeta | None:
        """A committed blob's metadata as of now (not a snapshot), or None."""
        ...

    def iter_type(self, resource_type: str) -> Iterator[JsonObject]: ...

    def iter_blob(self, blob_id: str) -> Iterator[bytes]:
        """A committed blob's plaintext, in chunks. Raises KeyError for an unknown id."""
        ...

    def index(self) -> SpoolIndex: ...

    def close(self) -> None: ...


class Spool(Protocol):
    def open(self, ref: str, key: bytes) -> SpoolHandle:
        """Create the spool `ref`, or reopen it. `key` is the job's 32-byte spool key."""
        ...

    def delete(self, ref: str) -> None:
        """Remove a spool. Tolerates one that is already gone."""
        ...

    def sweep(self, keep: frozenset[str], older_than: timedelta) -> list[str]:
        """Delete spools not in `keep` and older than `older_than`. Returns what was deleted."""
        ...


class DeliveryProgress(Protocol):
    """How a sink tells the pipeline about an upload in flight, so it is recorded on the job and
    aborted if the process dies before completing it. The sink never touches the job store."""

    def started(self, upload: PendingUpload) -> None: ...

    def ended(self, upload: PendingUpload) -> None:
        """The upload completed or was aborted: nothing is left to clean up."""
        ...


class ObjectSink(Protocol[A]):
    """Stores the rendered bundle as one object."""

    def put(
        self, job: Job[A], chunks: Iterable[bytes], settings: S3Settings, progress: DeliveryProgress
    ) -> S3Receipt: ...

    def abort(self, upload: PendingUpload, settings: S3Settings) -> None:
        """Abort an upload a previous attempt left open. Tolerates one that is already gone."""
        ...


class JobDispatcher(Protocol):
    """Hands a new job to whatever runs the worker side. Must return quickly. A lost dispatch is
    recoverable: the row is the real queue and the cron sweep claims it."""

    def dispatch(self, job_id: JobId) -> None: ...
