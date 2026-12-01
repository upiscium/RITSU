"""Discovery adapter: registration candidates from compose labels (#24, from #21).

Read-only. It never interpolates, so ``.env`` values are never read; a label that
still contains an unresolved ``$`` variable is reported as invalid. Nothing is
registered automatically: ``register`` is an explicit administrator action that
only accepts a currently valid candidate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol

from src.mcp_catalog.labels import PREFIX, Candidate, LabelError, parse_candidate
from src.mcp_catalog.registry import RegistrationError, Registry
from src.mcp_catalog.snapshot import CatalogSnapshot

from .editor import ComposeError
from .external import EXTERNAL_STACK, ExternalError, ExternalServers
from .stacks import ManagedStacks, NotManaged

_UNRESOLVED = re.compile(r"\$")


class ConfigReader(Protocol):
    def config_active(self, stack: str, *, interpolate: bool) -> dict[str, Any]: ...


@dataclass(frozen=True)
class CandidateStatus:
    stack: str
    service: str
    state: str  # unregistered | registered | name_conflict | invalid
    candidate: Candidate | None = None
    reason: str = ""


@dataclass(frozen=True)
class StackError:
    stack: str
    reason: str


def _labels(service: dict[str, Any]) -> dict[str, str]:
    raw = service.get("labels") or {}
    if isinstance(raw, list):  # list form: "key=value"
        raw = dict(item.split("=", 1) for item in raw if "=" in item)
    return {str(k): "" if v is None else str(v) for k, v in raw.items()}


class Discovery:
    def __init__(
        self,
        stacks: ManagedStacks,
        reader: ConfigReader,
        registry: Registry,
        external: ExternalServers | None = None,
    ) -> None:
        self._stacks = stacks
        self._external = external
        self._reader = reader
        self._registry = registry

    def _services(self, stack: str) -> dict[str, Any]:
        if stack == EXTERNAL_STACK:
            if self._external is None:
                raise ComposeError("external servers are not configured")
            try:
                return self._external.services()
            except ExternalError as exc:
                raise ComposeError(str(exc)) from exc
        try:
            self._stacks.path(stack)  # managed stacks only
        except NotManaged:
            raise ComposeError("stack is not managed") from None
        # interpolate=False on purpose: .env values must never be read here.
        return dict(
            self._reader.config_active(stack, interpolate=False).get("services") or {}
        )

    @staticmethod
    def _parse(stack: str, service: str, labels: dict[str, str]) -> Candidate | None:
        for key, value in labels.items():
            if key.startswith(PREFIX) and _UNRESOLVED.search(value):
                raise LabelError(
                    f"unresolved variable in {key} (variables are not expanded)"
                )
        return parse_candidate(stack, service, labels)

    # -- listing --------------------------------------------------------
    def candidates(self, stack: str) -> list[CandidateStatus]:
        registrations = self._registry.registrations()
        out: list[CandidateStatus] = []
        for service, body in sorted(self._services(stack).items()):
            try:
                cand = self._parse(stack, service, _labels(body or {}))
            except LabelError as exc:
                out.append(CandidateStatus(stack, service, "invalid", None, str(exc)))
                continue
            if cand is None:
                continue  # not a candidate (enable label absent/false)
            reg = registrations.get(cand.name)
            if reg is None:
                state = "unregistered"
            elif reg == {"stack": stack, "service": service}:
                state = "registered"
            else:
                state = "name_conflict"
            out.append(CandidateStatus(stack, service, state, cand))
        return out

    def list_all(self) -> tuple[list[CandidateStatus], list[StackError]]:
        """One broken stack never hides the others."""
        found: list[CandidateStatus] = []
        errors: list[StackError] = []
        names = self._stacks.list()
        if self._external is not None and self._external.configured:
            names.append(EXTERNAL_STACK)
        for stack in names:
            try:
                found += self.candidates(stack)
            except ComposeError as exc:
                errors.append(StackError(stack, str(exc)[:200]))
        return found, errors

    # -- explicit registration -----------------------------------------
    def register(self, stack: str, service: str) -> CatalogSnapshot:
        try:
            current = self.candidates(stack)
        except ComposeError as exc:
            raise RegistrationError("definition_unavailable", str(exc)[:200]) from exc
        match = next((c for c in current if c.service == service), None)
        if match is None or match.candidate is None:
            raise RegistrationError("not_a_candidate", f"{stack}/{service}")
        if match.state == "name_conflict":
            raise RegistrationError("name_conflict", match.candidate.name)
        return self._registry.register(match.candidate)

    # -- re-resolution used by Registry.refresh / preview ---------------
    def resolver(self, stack: str, service: str) -> Candidate:
        """The definition is always re-read from the files (never cached)."""
        try:
            body = self._services(stack).get(service)
        except ComposeError as exc:
            raise RegistrationError("definition_unavailable", str(exc)[:200]) from exc
        if body is None:
            raise RegistrationError(
                "definition_unavailable", f"{stack}/{service} not found"
            )
        try:
            cand = self._parse(stack, service, _labels(body))
        except LabelError as exc:
            raise RegistrationError("definition_invalid", str(exc)) from exc
        if cand is None:
            raise RegistrationError(
                "definition_unavailable", "service is no longer a candidate"
            )
        return cand
