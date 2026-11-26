"""Minimize authorized Geo API data without contacting Geo from FieldGuide."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from .packs import REGION_RE


_GEO_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_MAX_TRACK_POINTS = 250_000


@dataclass(frozen=True)
class GeoRegion:
    geo_id: str
    fieldguide_code: str | None


@dataclass(frozen=True)
class GeoPoint:
    sequence: int
    latitude: float
    longitude: float


@dataclass(frozen=True)
class GeoTrack:
    track_id: str
    point: GeoPoint | None = None


def _authorized(subject: str, geo_subject: str, consent: bool) -> bool:
    return (
        consent is True and type(subject) is str and 1 <= len(subject) <= 255
        and all(character.isprintable() and not character.isspace() for character in subject)
        and type(geo_subject) is str and subject == geo_subject
    )


def _id(value: object) -> bool:
    return type(value) is str and _GEO_ID.fullmatch(value) is not None


def project_region(
    envelope: Mapping[str, object] | None, *, picked_id: str, subject: str, geo_subject: str,
    consent: bool = False, region_codes: Mapping[str, str] | None = None,
) -> GeoRegion | None:
    """Project one region from the authenticated Geo list_regions tool response."""
    if not _authorized(subject, geo_subject, consent) or not _id(picked_id):
        return None
    if not isinstance(envelope, Mapping) or envelope.get("ok") is not True:
        return None
    result = envelope.get("result")
    if not isinstance(result, Mapping):
        return None
    regions = result.get("regions")
    count = result.get("count")
    if not isinstance(regions, list) or type(count) is not int or count != len(regions):
        return None
    if sum(isinstance(region, Mapping) and region.get("id") == picked_id for region in regions) != 1:
        return None
    code = region_codes.get(picked_id) if isinstance(region_codes, Mapping) else None
    return GeoRegion(picked_id, code if type(code) is str and REGION_RE.fullmatch(code) else None)


def project_track(
    *, requested_id: str, returned_id: str | None, subject: str, geo_subject: str,
    consent: bool = False, selected_sequence: int | None = None,
    selected_point: Mapping[str, object] | None = None,
) -> GeoTrack | None:
    """Project the track header and optional chosen point from the same Geo response.

    The trusted caller supplies authenticated subjects and selects the point
    from the authorized track response. FieldGuide accepts no track arrays.
    """
    if not _authorized(subject, geo_subject, consent):
        return None
    if not _id(requested_id) or not _id(returned_id) or requested_id != returned_id:
        return None
    if selected_sequence is None and selected_point is None:
        return GeoTrack(requested_id)
    if type(selected_sequence) is not int or not 0 <= selected_sequence < _MAX_TRACK_POINTS:
        return None
    if not isinstance(selected_point, Mapping) or type(selected_point.get("sequence")) is not int:
        return None
    if selected_point["sequence"] != selected_sequence:
        return None
    latitude = selected_point.get("latitude")
    longitude = selected_point.get("longitude")
    if type(latitude) not in (int, float) or not -90 <= latitude <= 90:
        return None
    if type(longitude) not in (int, float) or not -180 <= longitude <= 180:
        return None
    return GeoTrack(requested_id, GeoPoint(selected_sequence, float(latitude), float(longitude)))
