"""ORM implementations of the attempt and job stores, claiming included. The edge where rows
become core models: each row's `body` is the model's JSON; secrets are encrypted columns."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Generic, cast

from django.db import transaction
from django.db.models import DateTimeField, DurationField, ExpressionWrapper, F, Q, Value
from django.db.models.functions import Now
from django.utils import timezone
from pydantic import SecretStr, ValidationError

from patient_access.core.lease import Lease, LeaseLost
from patient_access.core.models import (
    TERMINAL_STATUSES,
    A,
    AuthAttempt,
    Connection,
    ConnectionStatus,
    Credentials,
    Job,
    JobId,
    JobStatus,
)
from patient_access.core.vocab import FailureKind

from .crypto import Crypto
from .models import AuthAttemptRecord, ConnectionRecord, JobRecord

log = logging.getLogger("patient_access.stores")

_TERMINAL = [s.value for s in TERMINAL_STATUSES]
_RUNNING = [s.value for s in (JobStatus.QUEUED, JobStatus.FETCHING, JobStatus.FETCHED, JobStatus.DELIVERING)]


def _db_now_plus(delta: timedelta) -> ExpressionWrapper:
    """The database's clock plus `delta`. Lease times use one clock, the database's, so web and
    cron on different machines agree on when a lease has lapsed."""
    return ExpressionWrapper(Now() + Value(delta, output_field=DurationField()), output_field=DateTimeField())


class OrmAuthAttemptStore(Generic[A]):
    def __init__(self, attrs_type: type[A], crypto: Crypto) -> None:
        self.model = cast("type[AuthAttempt[A]]", AuthAttempt[attrs_type])  # type: ignore[valid-type]
        self.crypto = crypto

    def create(self, attempt: AuthAttempt[A]) -> None:
        AuthAttemptRecord.objects.create(
            state=attempt.state,
            code_verifier_enc=self.crypto.encrypt(attempt.code_verifier.get_secret_value()),
            body=attempt.model_dump(mode="json", exclude={"code_verifier"}),
            participant_ref=attempt.participant.ref,
            expires_at=attempt.expires_at,
        )

    def consume(self, state: str) -> AuthAttempt[A]:
        now = timezone.now()
        with transaction.atomic():
            spent = AuthAttemptRecord.objects.filter(state=state, used_at__isnull=True, expires_at__gt=now).update(
                used_at=now
            )
            if not spent:
                raise KeyError(state)
            row = AuthAttemptRecord.objects.get(state=state)
        return self.model.model_validate({**row.body, "code_verifier": self.crypto.decrypt(row.code_verifier_enc)})

    def sweep(self, older_than: timedelta) -> int:
        deleted, _ = AuthAttemptRecord.objects.filter(expires_at__lt=timezone.now() - older_than).delete()
        return int(deleted)


class OrmJobStore(Generic[A]):
    def __init__(self, attrs_type: type[A], crypto: Crypto) -> None:
        self.model = cast("type[Job[A]]", Job[attrs_type])  # type: ignore[valid-type]
        self.crypto = crypto

    # --- serde

    def _credentials_enc(self, c: Credentials) -> str:
        values = {
            "ehr_access_token": c.ehr_access_token.get_secret_value() if c.ehr_access_token else None,
            "spool_key": c.spool_key.get_secret_value() if c.spool_key else None,
        }
        return self.crypto.encrypt(json.dumps(values)) if any(values.values()) else ""

    def _credentials(self, token: str) -> Credentials:
        if not token:
            return Credentials()
        values = json.loads(self.crypto.decrypt(token))
        return Credentials(
            ehr_access_token=SecretStr(values["ehr_access_token"]) if values.get("ehr_access_token") else None,
            spool_key=SecretStr(values["spool_key"]) if values.get("spool_key") else None,
        )

    def view(self, row: JobRecord) -> Job[A]:
        """The row's job without its credentials: for read-only screens (the admin)."""
        return self.model.model_validate(row.body)

    def _job(self, row: JobRecord) -> Job[A]:
        job = self.model.model_validate(row.body)
        job.credentials = self._credentials(row.credentials_enc)
        job.updated_at = row.updated_at
        return job

    def _write(self, job: Job[A], row: JobRecord) -> JobRecord:
        row.status = job.status.value
        row.participant_ref = job.participant.ref
        row.body = job.model_dump(mode="json")
        row.credentials_enc = self._credentials_enc(job.credentials)
        row.spool_ref = job.spool_ref
        row.created_at = job.created_at
        row.finished_at = job.finished_at
        return row

    # --- JobStore

    def create(self, job: Job[A]) -> Job[A]:
        row = JobRecord()
        job = job.model_copy(update={"id": row.id})
        job.credentials = job.credentials.model_copy()
        self._write(job, row).save(force_insert=True)
        job.updated_at = row.updated_at
        return job

    def get(self, job_id: JobId) -> Job[A]:
        try:
            return self._job(JobRecord.objects.get(id=job_id))
        except JobRecord.DoesNotExist:
            raise KeyError(job_id) from None

    def save(self, job: Job[A], lease: Lease) -> None:
        """An UPDATE of the job's columns only, fenced by the lease: the lease columns belong to
        claim / renew / release, and a worker that lost the row writes nothing."""
        now = timezone.now()
        row = self._write(job, JobRecord(id=job.id))
        updated = JobRecord.objects.filter(id=job.id, lease_owner=lease.worker).update(
            status=row.status,
            participant_ref=row.participant_ref,
            body=row.body,
            credentials_enc=row.credentials_enc,
            spool_ref=row.spool_ref,
            finished_at=row.finished_at,
            updated_at=now,
        )
        if not updated:
            if JobRecord.objects.filter(id=job.id).exists():
                raise LeaseLost(job.id)
            raise KeyError(job.id)
        job.updated_at = now

    def claim(self, job_id: JobId, worker: str, lease: timedelta) -> bool:
        return bool(
            JobRecord.objects.filter(id=job_id)
            .exclude(status__in=_TERMINAL)
            .filter(Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lt=Now()) | Q(lease_owner=worker))
            .update(lease_owner=worker, lease_expires_at=_db_now_plus(lease))
        )

    def claim_next(
        self, worker: str, lease: timedelta, retry_after: timedelta, exclude: frozenset[JobId] = frozenset()
    ) -> JobId | None:
        retry_due = ExpressionWrapper(
            Now() - Value(retry_after, output_field=DurationField()), output_field=DateTimeField()
        )
        runnable = Q(status__in=_RUNNING) | Q(status=JobStatus.FAILED.value, updated_at__lt=retry_due)
        free = Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lt=Now())
        with transaction.atomic():
            row = (
                JobRecord.objects.select_for_update(skip_locked=True)
                .filter(runnable & free)
                .exclude(id__in=exclude)
                .order_by("created_at")
                .only("id")
                .first()
            )
            if row is None:
                return None
            JobRecord.objects.filter(id=row.id).update(lease_owner=worker, lease_expires_at=_db_now_plus(lease))
            return str(row.id)

    def renew(self, job_id: JobId, worker: str, lease: timedelta) -> bool:
        return bool(
            JobRecord.objects.filter(id=job_id, lease_owner=worker).update(lease_expires_at=_db_now_plus(lease))
        )

    def release(self, job_id: JobId, worker: str) -> None:
        JobRecord.objects.filter(id=job_id, lease_owner=worker).update(lease_owner=None, lease_expires_at=None)

    def record_crash(self, lease: Lease) -> int:
        mine = JobRecord.objects.filter(id=lease.job_id, lease_owner=lease.worker)
        if not mine.update(crashes=F("crashes") + 1):
            raise LeaseLost(lease.job_id)
        return int(mine.values_list("crashes", flat=True).get())

    def fail_crashed(self, lease: Lease, failure: str) -> None:
        """Ends the job without loading it as a Job: the body may be exactly what fails to
        validate. The body written back is the most that still reads as a failed job (`_ended`),
        so the patient's list shows the failure rather than breaking on the row."""
        with transaction.atomic():
            row = JobRecord.objects.select_for_update().filter(id=lease.job_id, lease_owner=lease.worker).first()
            if row is None:
                raise LeaseLost(lease.job_id)
            now = timezone.now()
            JobRecord.objects.filter(id=row.id).update(
                status=JobStatus.FAILED_TERMINAL.value,
                body=self._ended(row, failure, now),
                credentials_enc="",
                finished_at=now,
                updated_at=now,
            )

    def _ended(self, row: JobRecord, failure: str, now: datetime) -> Mapping[str, object]:
        """The row's body as a terminal failure. First the body as it is with the ending fields
        patched in; if that no longer validates, the same ending over only the parts that still
        do (participant, source, the row's own columns), progress dropped; if even those are
        gone, the patched body as it is, which the list then leaves out (`for_participant`)."""
        body = dict(row.body) if isinstance(row.body, dict) else {}
        ending = {
            "status": JobStatus.FAILED_TERMINAL.value,
            "failure": failure,
            "failure_kind": FailureKind.CONTACT_STUDY.value,
            "finished_at": now.isoformat(),
        }
        patched = {**body, **ending}
        skeleton = {
            "id": row.id,
            "participant": body.get("participant"),
            "source": body.get("source"),
            "spool_ref": row.spool_ref,
            "runs": body.get("runs", 0),
            "created_at": row.created_at.isoformat(),
            **ending,
        }
        for candidate in (patched, skeleton):
            try:
                return self.model.model_validate(candidate).model_dump(mode="json")
            except ValidationError:
                continue
        log.warning("job %s ended by the crash cap, but its row no longer reads as a job", row.id)
        return patched

    def for_participant(self, ref: str, attrs: Mapping[str, str | int] | None = None, limit: int = 20) -> list[Job[A]]:
        """A participant's jobs, newest first (for the host's "your pulls" screens). `attrs`
        narrows to jobs whose participant attributes have these values; the limit applies after."""
        rows = JobRecord.objects.filter(participant_ref=ref)
        for name, value in (attrs or {}).items():
            rows = rows.filter(**{f"body__participant__attrs__{name}": value})
        out: list[Job[A]] = []
        for row in rows.order_by("-created_at")[:limit]:
            try:
                out.append(self._job(row))
            except ValidationError:  # a row the crash cap ended with nothing left to read
                log.warning("job %s left out of the participant's list: its row no longer reads as a job", row.id)
        return out

    def live_spool_refs(self) -> frozenset[str]:
        refs = (
            JobRecord.objects.exclude(status__in=_TERMINAL)
            .exclude(spool_ref__isnull=True)
            .values_list("spool_ref", flat=True)
        )
        return frozenset(str(r) for r in refs if r)


_ACTIVE = ConnectionStatus.ACTIVE.value


class OrmConnectionStore(Generic[A]):
    """Connections as rows; the refresh token encrypted. Every change is one conditional UPDATE
    (`ConnectionStore`), so concurrent writers cannot undo each other."""

    def __init__(self, attrs_type: type[A], crypto: Crypto) -> None:
        self.model = cast("type[Connection[A]]", Connection[attrs_type])  # type: ignore[valid-type]
        self.crypto = crypto

    def _connection(self, row: ConnectionRecord) -> Connection[A]:
        body = row.body if isinstance(row.body, dict) else {}
        return self.model.model_validate(
            {
                "id": row.id,
                "participant": body.get("participant"),
                "source": body.get("source"),
                "status": row.status,
                "refresh_token": self.crypto.decrypt(row.refresh_token_enc) if row.refresh_token_enc else None,
                "revoke": row.revoke,
                "ended_reason": row.ended_reason or None,
                "retries": row.retries,
                "next_retry_at": row.next_retry_at,
                "last_job_id": row.last_job_id,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
                "ended_at": row.ended_at,
            }
        )

    def _ended(self, reason: str, now: datetime) -> dict[str, object]:
        return {
            "status": ConnectionStatus.ENDED.value,
            "refresh_token_enc": "",
            "revoke": False,
            "ended_reason": reason[:200],
            "ended_at": now,
            "next_retry_at": None,
        }

    def create(self, connection: Connection[A]) -> Connection[A]:
        token = connection.refresh_token
        with transaction.atomic():
            ConnectionRecord.objects.filter(
                status=_ACTIVE,
                participant_ref=connection.participant.ref,
                endpoint_id=connection.source.endpoint_id,
            ).update(**self._ended("replaced by a newer connection", timezone.now()))
            row = ConnectionRecord(
                status=connection.status.value,
                participant_ref=connection.participant.ref,
                endpoint_id=connection.source.endpoint_id,
                body={
                    "participant": connection.participant.model_dump(mode="json"),
                    "source": connection.source.model_dump(mode="json"),
                },
                refresh_token_enc=self.crypto.encrypt(token.get_secret_value()) if token else "",
                created_at=connection.created_at,
            )
            row.save(force_insert=True)
        return self._connection(row)

    def get(self, connection_id: str) -> Connection[A]:
        try:
            return self._connection(ConnectionRecord.objects.get(id=connection_id))
        except ConnectionRecord.DoesNotExist:
            raise KeyError(connection_id) from None

    def renewed(self, connection_id: str, refresh_token: SecretStr | None, now: datetime) -> None:
        if refresh_token is None:
            return
        ConnectionRecord.objects.filter(id=connection_id, status=_ACTIVE).update(
            refresh_token_enc=self.crypto.encrypt(refresh_token.get_secret_value()), updated_at=now
        )

    def end(self, connection_id: str, reason: str, revoke: bool, now: datetime) -> None:
        active = ConnectionRecord.objects.filter(id=connection_id, status=_ACTIVE)
        if revoke:
            active.exclude(refresh_token_enc="").update(
                status=ConnectionStatus.ENDING.value,
                revoke=True,
                ended_reason=reason[:200],
                ended_at=now,
                next_retry_at=None,
                updated_at=now,
            )
        active.update(**self._ended(reason, now), updated_at=now)

    def active_for(self, ref: str) -> list[Connection[A]]:
        rows = ConnectionRecord.objects.filter(participant_ref=ref, status=_ACTIVE).exclude(refresh_token_enc="")
        return [self._connection(r) for r in rows]

    def end_for_participant(self, ref: str, reason: str, now: datetime) -> int:
        ids = list(ConnectionRecord.objects.filter(participant_ref=ref, status=_ACTIVE).values_list("id", flat=True))
        for connection_id in ids:
            self.end(connection_id, reason, True, now)
        return len(ids)

    def schedule_retry(self, connection_id: str, job_id: JobId, at: datetime, max_retries: int) -> int | None:
        with transaction.atomic():
            row = (
                ConnectionRecord.objects.select_for_update()
                .filter(id=connection_id, status=_ACTIVE, retries__lt=max_retries)
                .exclude(refresh_token_enc="")
                .first()
            )
            if row is None:
                return None
            retries = row.retries + 1
            ConnectionRecord.objects.filter(id=row.id).update(
                retries=retries, next_retry_at=at, last_job_id=job_id, updated_at=timezone.now()
            )
            return retries

    def succeeded(self, connection_id: str, job_id: JobId) -> None:
        ConnectionRecord.objects.filter(id=connection_id).update(
            retries=0, next_retry_at=None, last_job_id=job_id, updated_at=timezone.now()
        )

    def claim_due(self, now: datetime) -> Connection[A] | None:
        with transaction.atomic():
            row = (
                ConnectionRecord.objects.select_for_update(skip_locked=True)
                .filter(status=_ACTIVE, next_retry_at__lte=now)
                .exclude(refresh_token_enc="")
                .order_by("next_retry_at")
                .first()
            )
            if row is None:
                return None
            ConnectionRecord.objects.filter(id=row.id).update(next_retry_at=None)
            row.next_retry_at = None
        return self._connection(row)

    def ending(self) -> list[Connection[A]]:
        return [self._connection(r) for r in ConnectionRecord.objects.filter(status=ConnectionStatus.ENDING.value)]

    def revoked(self, connection_id: str, now: datetime) -> None:
        ConnectionRecord.objects.filter(id=connection_id, status=ConnectionStatus.ENDING.value).update(
            status=ConnectionStatus.ENDED.value, refresh_token_enc="", updated_at=now
        )
