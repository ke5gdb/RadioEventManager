"""Schemas for the portal's own public API (SAG request form and status page).

The shapes are shared with the Pi's own portal and live in ``rem_shared/portal.py``; they are
re-exported here. The Pi <-> VPS protocol lives in ``rem_shared/sync.py``; the shared public
map/driver shapes in ``rem_shared/public.py``.
"""

from __future__ import annotations

from rem_shared.portal import (
    REQUEST_CHOICES,
    ChoiceGroup,
    ChoiceOption,
    PortalInfo,
    PortalRequestIn,
    PortalRouteOut,
    PortalStatusOut,
    SagPosition,
    Stage,
    StatusStep,
    SubmitOut,
    normalize_bib,
    request_label,
)

__all__ = [
    "REQUEST_CHOICES",
    "ChoiceGroup",
    "ChoiceOption",
    "PortalInfo",
    "PortalRequestIn",
    "PortalRouteOut",
    "PortalStatusOut",
    "SagPosition",
    "Stage",
    "StatusStep",
    "SubmitOut",
    "normalize_bib",
    "request_label",
]
