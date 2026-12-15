"""Phase 4: walk the vendor's query table, page every search, append to the spool.

Per-type isolation: one row's failure is recorded on its outcome and the walk continues. A 401
means the token is gone, so the walk stops. Resume is per resource type: the spool is per type,
so a type is refetched from its first page unless every row for it settled.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl

import requests
from pydantic import BaseModel, ConfigDict, Field, SkipValidation, ValidationError, field_validator

from .client import FhirClient, RefusedUrl, TokenExpired, Unauthorized
from .interfaces import SpoolHandle
from .log import JobLog, sanitised
from .models import A, Job, JsonObject, OutcomeStatus, TypeOutcome
from .source_settings import QuerySpec, SourceSettings
from .vocab import Keep

SAVE_EVERY_PAGES = 5


class FetchAborted(Exception):
    """Phase 4 cannot continue (the token is gone). The message is safe to show the patient."""


def plan_outcomes(settings: SourceSettings, requested: tuple[str, ...], granted: tuple[str, ...]) -> list[TypeOutcome]:
    """One outcome per row of the query table, decided at the callback: `not_requested` when the
    patient left the type unchecked, `not_granted` when the EHR withheld a requested scope,
    `pending` for what the puller will fetch: requested *and* granted.

    The patient's choice wins over the EHR's grant. Epic grants every type in the app
    registration whatever was asked for, so a granted scope alone never means the patient chose
    to share that type."""
    asked = {q.label for q in settings.queries_for(requested)}
    fetchable = {q.label for q in settings.queries_for(granted)}

    def outcome(q: QuerySpec) -> TypeOutcome:
        status, error = (
            (OutcomeStatus.NOT_REQUESTED, "not selected by the patient")
            if q.label not in asked
            else (OutcomeStatus.NOT_GRANTED, "the organization did not grant access to this type")
            if q.label not in fetchable
            else (OutcomeStatus.PENDING, None)
        )
        return TypeOutcome(label=q.label, resource_type=q.resource_type, query=q.query, status=status, error=error)

    return [outcome(q) for q in settings.fetch.queries]


def _resource(value: Any) -> JsonObject:
    """The resource itself, uncopied, once it is known to be an object naming its type. Only the
    shape is checked: resources pass through as the EHR sent them, and copying each one here
    would double the work of the fetch's hottest loop."""
    if not (isinstance(value, dict) and isinstance(value.get("resourceType"), str)):
        raise ValueError("not a FHIR resource")
    return value


class _Link(BaseModel):
    model_config = ConfigDict(extra="ignore")

    relation: str
    url: str


class _Entry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    resource: Annotated[JsonObject, SkipValidation] | None = None

    @field_validator("resource", mode="before")
    @classmethod
    def _object(cls, value: Any) -> JsonObject | None:
        return None if value is None else _resource(value)


class SearchPage(BaseModel):
    """The envelope of one search page: a Bundle whose entries are objects. The resources are
    passed through as parsed; only their shape is checked, never their content."""

    model_config = ConfigDict(extra="ignore")

    resource_type: Literal["Bundle"] = Field(alias="resourceType")
    entry: list[_Entry] = Field(default_factory=list)
    link: list[_Link] = Field(default_factory=list)

    @property
    def resources(self) -> list[JsonObject]:
        return [e.resource for e in self.entry if e.resource is not None]

    @property
    def next_url(self) -> str | None:
        return next((link.url for link in self.link if link.relation == "next"), None)


class UnreadablePage(Exception):
    """A 200 whose body is not the shape a FHIR search or read returns."""


def search_url(
    base: str, spec: QuerySpec, patient: str, page_size: int | None, route: str | None = None
) -> tuple[str, dict[str, str]]:
    path, _, query = (route or spec.query).partition("?")
    if spec.single:
        return f"{base}/{path}/{patient}", {}
    params = dict(parse_qsl(query, keep_blank_values=True))
    params["patient"] = patient
    if page_size and "_count" not in params and not path.rpartition("/")[2].startswith("$"):
        params["_count"] = str(page_size)  # _count is a search parameter; a row's own wins
    return f"{base}/{path}", params


def error_text(r: requests.Response) -> str:
    """The status and the server's own explanation. Kept on the outcome (it may name the patient's
    records); only `sanitised` reaches the log."""
    try:
        body = r.json()
    except ValueError:
        return f"{r.status_code} {r.reason}"
    if isinstance(body, dict) and body.get("resourceType") == "OperationOutcome":
        issue = (body.get("issue") or [{}])[0]
        text = issue.get("diagnostics") or (issue.get("details") or {}).get("text") or issue.get("code")
        return f"{r.status_code} {text}"
    return f"{r.status_code} {r.reason}"


def _json(r: requests.Response) -> tuple[Any, int]:
    """The body, with every NaN, Infinity and -Infinity (not JSON, but lenient servers send them
    and Python's parser accepts them) replaced by null; and how many there were. FHIR allows none
    of them; null keeps the hole visible rather than dropping the element."""
    replaced = 0

    def constant(name: str) -> None:
        nonlocal replaced
        replaced += 1

    return json.loads(r.content, parse_constant=constant), replaced


def _page(body: Any, single: bool) -> tuple[list[JsonObject], str | None]:
    """The resources a response holds and the next page's URL. Raises UnreadablePage."""
    try:
        if single:
            return [_resource(body)], None
        page = SearchPage.model_validate(body)
    except ValidationError:
        raise UnreadablePage() from None
    return page.resources, page.next_url


CCDA_SUMMARY_TYPE = "34133-9"  # LOINC: summary of episode note (the patient summary)


def is_ccda(resource: JsonObject) -> bool:
    """A DocumentReference for a C-CDA, by what it says of itself, not by who sent it: the
    C-CDA format code or the patient-summary type. A server that ignores a filter it does not
    know answers with every document; this is what tells those apart. An XML attachment alone
    is not enough: any CDA-wrapped note is XML."""
    doc_type = resource.get("type")
    codings = doc_type.get("coding") if isinstance(doc_type, dict) else None
    if any(isinstance(c, dict) and c.get("code") == CCDA_SUMMARY_TYPE for c in codings or []):
        return True
    for content in resource.get("content") or []:
        if not isinstance(content, dict):
            continue
        fmt = content.get("format")
        if isinstance(fmt, dict) and "ccda" in str(fmt.get("code") or "").lower():
            return True
    return False


KEEPERS: dict[Keep, Callable[[JsonObject], bool]] = {Keep.CCDA: is_ccda}


def _failure_text(e: Exception) -> str:
    """What a row's outcome says for a request that raised. Fixed text: no patient in it."""
    if isinstance(e, Unauthorized):
        return "unauthorized: the server refused this request"
    if isinstance(e, RefusedUrl):
        return f"the server's next page was refused: {e.reason.value}"
    if isinstance(e, requests.RequestException):
        return f"network: {type(e).__name__}"
    return "unreadable response"


ROUTE_FAILURES = (Unauthorized, RefusedUrl, requests.RequestException, UnreadablePage, ValueError)
ALREADY_DELIVERED = "already delivered under another query of this type"


@dataclass
class _Route:
    """What one route of a row has done so far, kept even when it raises part-way. A mutable
    dataclass, not a pydantic model: counters and notes added to one page at a time, with nothing
    to validate or serialise."""

    replaced: int = 0  # non-finite numbers replaced with null
    kept: int = 0  # resources the row keeps, stored now or already in the spool
    notes: list[str] = field(default_factory=list)  # what the server's OperationOutcomes said


def _server_notes(resource: JsonObject) -> list[str]:
    """What an OperationOutcome among a page's entries says (why a result is empty or partial)."""
    out = []
    for issue in resource.get("issue") or []:
        if isinstance(issue, dict):
            details = issue.get("details")
            text = (details.get("text") if isinstance(details, dict) else None) or issue.get("diagnostics")
            out.append(str(text or issue.get("code") or "unspecified"))
    return out


def _pull(
    client: FhirClient,
    spec: QuerySpec,
    patient: str,
    spool: SpoolHandle,
    outcome: TypeOutcome,
    seen: set[str],
    save: Callable[[], None],
    passed_over: list[tuple[str, str]],
) -> int:
    """Pages one row into the spool. Returns how many non-finite numbers were replaced.

    A row with alternatives is asked for one route at a time, in order, until a route answers
    with something the row keeps. A route that fails, or answers with nothing kept, is passed
    over: these are other spellings of one request, and a server not knowing one of them is not
    a failure of the pull. A 401 is passed over too: if the token really is dead, the next row
    aborts the pull. A route that kept something and then failed is settled on as `error`, so
    nothing it stored is asked for again. When none answers the row is `ok` with nothing in it.
    Each route passed over is added to `passed_over` with what it said, for the job's log.

    `pages` and `seconds` cover every route tried; `count` and `bytes` are the answering
    route's, since a route passed over stored nothing."""
    if not spec.alternatives:
        state = _Route()
        _pull_route(client, spec, spec.query, patient, spool, outcome, seen, save, state)
        return state.replaced
    started = time.monotonic()
    replaced = 0
    for route in spec.routes:
        outcome.query, outcome.status, outcome.error, outcome.capped = route, OutcomeStatus.PENDING, None, False
        state = _Route()
        try:
            _pull_route(client, spec, route, patient, spool, outcome, seen, save, state)
            failure = outcome.error if outcome.status is OutcomeStatus.ERROR else None
        except ROUTE_FAILURES as e:  # TokenExpired is not one: it ends the walk
            failure = _failure_text(e)
        replaced += state.replaced
        if state.kept:
            if failure:
                outcome.status, outcome.error = OutcomeStatus.ERROR, failure
            elif outcome.count == 0:
                outcome.note = ALREADY_DELIVERED
            break
        server = f" (server: {'; '.join(state.notes)})" if state.notes else ""
        passed_over.append((route, (failure or "nothing kept") + server))
    else:
        outcome.query, outcome.status, outcome.error = spec.query, OutcomeStatus.OK, None
    outcome.seconds = round(time.monotonic() - started, 2)
    return replaced


def _pull_route(
    client: FhirClient,
    spec: QuerySpec,
    route: str,
    patient: str,
    spool: SpoolHandle,
    outcome: TypeOutcome,
    seen: set[str],
    save: Callable[[], None],
    state: _Route,
) -> None:
    """Pages one route of a row into the spool, onto `outcome`. `state` says what it did, also
    when it raises part-way."""
    keep = KEEPERS[spec.keep] if spec.keep else None
    url: str | None
    params: dict[str, str] | None
    url, params = search_url(client.base, spec, patient, client.profile.page_size, route)
    _, own = search_url(client.base, spec, patient, None, route)
    unpaged = params if params != own else None  # the same search without the _count we added
    started = time.monotonic()
    while url:
        if outcome.pages >= client.profile.page_cap:
            outcome.capped = True
            break
        r = client.get(url, params)
        if r.status_code == 400 and unpaged is not None:
            # A server that does not take _count on this search: ask again as the row wrote it.
            r.close()
            state.notes.append("the server refused a page size; asked without one")
            r = client.get(url, own)
        unpaged = None
        params = None  # `next` links carry their own query
        if r.status_code != 200:
            outcome.status, outcome.error = OutcomeStatus.ERROR, error_text(r)
            return
        body, nonfinite = _json(r)
        state.replaced += nonfinite
        resources, url = _page(body, spec.single)
        outcome.pages += 1
        for resource in resources:
            if resource.get("resourceType") != spec.resource_type:
                if resource.get("resourceType") == "OperationOutcome":
                    state.notes += _server_notes(resource)
                continue  # OperationOutcome warnings, _include'd resources
            if keep is not None and not keep(resource):
                continue  # the server answered with more than the row asks for
            state.kept += 1
            rid = resource.get("id")
            if isinstance(rid, str):
                if rid in seen:
                    continue  # an Observation in both Labs and Vital Signs
                seen.add(rid)
            outcome.bytes += spool.append(spec.resource_type, resource)
            outcome.count += 1
        if keep is not None and not state.kept:
            # A first page with nothing the row keeps: the server did not understand the route
            # (it ignored the filter and is sending every document). Its later pages are the
            # same answer, and a large record has hundreds of them.
            break
        if outcome.pages % SAVE_EVERY_PAGES == 0:
            save()
    outcome.status = OutcomeStatus.OK
    outcome.seconds = round(time.monotonic() - started, 2)


def fetch_resources(
    job: Job[A],
    spool: SpoolHandle,
    settings: SourceSettings,
    client: FhirClient,
    save: Callable[[], None],
    log: JobLog,
) -> bool:
    """Fill the spool type by type. Returns False when the token expired part-way: the pipeline
    then fails the job rather than deliver part of the record. Raises FetchAborted on a 401."""
    patient = job.source.ehr_patient_id
    specs = {q.label: q for q in settings.queries_for(job.source.scopes_granted)}
    by_type: dict[str, list[TypeOutcome]] = {}
    for o in job.outcomes:
        by_type.setdefault(o.resource_type, []).append(o)

    expired = False
    for resource_type, outcomes in by_type.items():
        if all(o.status.settled for o in outcomes):
            continue
        if expired:
            for o in outcomes:
                if not o.status.withheld:
                    o.status, o.error = OutcomeStatus.ERROR, "authorization expired before this was downloaded"
            continue
        # The type's spool is refetched from its first page, so every row of the type starts
        # again: an interrupted type can only read as an error, never as an earlier run's "ok".
        spool.reset_type(resource_type)
        for o in outcomes:
            if not o.status.withheld:
                o.reset()
        seen: set[str] = set()
        for o in outcomes:
            if o.status.withheld:
                continue
            spec = specs.get(o.label)
            if spec is None:
                o.status, o.error = OutcomeStatus.SKIPPED, "scope not granted"
                continue
            passed_over: list[tuple[str, str]] = []
            try:
                if replaced := _pull(client, spec, patient, spool, o, seen, save, passed_over):
                    log.warning(
                        "%s: %d non-finite numbers replaced with null",
                        o.label,
                        replaced,
                        extra={"resource_type": resource_type},
                    )
            except TokenExpired:
                o.status, o.error = OutcomeStatus.ERROR, "authorization expired during download"
                expired = True
                break
            except Unauthorized:
                raise FetchAborted("The health system stopped accepting our access. Please connect again.") from None
            except (RefusedUrl, requests.RequestException, UnreadablePage, ValueError) as e:
                o.status, o.error = OutcomeStatus.ERROR, _failure_text(e)
            for route, said in passed_over:  # a row's own routes: fixed text, no patient in them
                log.info(
                    "%s: %s passed over (%s)", o.label, route, sanitised(said), extra={"resource_type": resource_type}
                )
            if o.status is OutcomeStatus.ERROR:
                log.warning("%s: %s", o.label, sanitised(o.error), extra={"resource_type": resource_type})
            else:
                log.info(
                    "%s: %d resources in %d pages", o.label, o.count, o.pages, extra={"resource_type": resource_type}
                )
        spool.flush(resource_type)  # durable before the outcome that says so is saved
        save()
    return not expired
