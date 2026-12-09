"""Integration coverage for lighting point pole numbers."""

from uuid import uuid4

import pytest
from httpx import AsyncClient

from integration.conftest import auth_headers_for


async def _region(api_client: AsyncClient, headers: dict[str, str]) -> int:
    response = await api_client.post(
        "/api/v1/regions",
        json={
            "region_code": f"POLE-{uuid4().hex[:27]}",
            "name": "Pole test",
            "level": 3,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    region_id = int(response.json()["id"])
    me = await api_client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    grant = await api_client.post(
        "/api/v1/scope-authorizations",
        json={
            "account_id": me.json()["account"]["id"],
            "region_id": region_id,
            "scope_type": "MANAGE",
        },
        headers=headers,
    )
    assert grant.status_code == 201, grant.text
    return region_id


def _point(region_id: int) -> dict[str, object]:
    return {
        "point_code": f"P-{uuid4().hex}",
        "region_id": region_id,
        "name": "Pole test point",
        "road_name": "Pole test road",
        "road_level": "MAIN",
        "longitude": 113,
        "latitude": 34,
    }


async def test_pole_number_create_update_and_query(api_client: AsyncClient) -> None:
    headers = await auth_headers_for(api_client, "admin")
    region_id = await _region(api_client, headers)
    payload = _point(region_id)
    created = await api_client.post(
        "/api/v1/lighting-points",
        json={**payload, "pole_number": "  杆号-ABC  "},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    assert created.json()["pole_number"] == "杆号-ABC"
    point_id = created.json()["id"]
    url = f"/api/v1/lighting-points/{point_id}"

    unchanged = await api_client.patch(url, json={"name": "Renamed"}, headers=headers)
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["pole_number"] == "杆号-ABC"

    updated = await api_client.patch(
        url, json={"pole_number": "  新杆号  "}, headers=headers
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["pole_number"] == "新杆号"

    listed = await api_client.get(
        "/api/v1/lighting-points",
        params={"region_id": region_id, "keyword": "新杆号", "road_name": "Pole test"},
        headers=headers,
    )
    assert listed.status_code == 200, listed.text
    assert [(item["id"], item["pole_number"]) for item in listed.json()["items"]] == [
        (point_id, "新杆号")
    ]
    by_code = await api_client.get(
        "/api/v1/lighting-points",
        params={"region_id": region_id, "keyword": str(payload["point_code"])},
        headers=headers,
    )
    assert by_code.status_code == 200, by_code.text
    assert [item["id"] for item in by_code.json()["items"]] == [point_id]
    excluded = await api_client.get(
        "/api/v1/lighting-points",
        params={
            "region_id": region_id,
            "keyword": "新杆号",
            "road_name": "unmatched road",
        },
        headers=headers,
    )
    assert excluded.status_code == 200, excluded.text
    assert excluded.json()["items"] == []

    cleared = await api_client.patch(url, json={"pole_number": None}, headers=headers)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["pole_number"] is None
    after_clear = await api_client.get(
        "/api/v1/lighting-points", params={"region_id": region_id}, headers=headers
    )
    assert after_clear.status_code == 200, after_clear.text
    assert (
        next(item for item in after_clear.json()["items"] if item["id"] == point_id)[
            "pole_number"
        ]
        is None
    )


async def test_pole_number_nullable_create_and_length_boundary(
    api_client: AsyncClient,
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    region_id = await _region(api_client, headers)
    for extra in ({}, {"pole_number": None}):
        response = await api_client.post(
            "/api/v1/lighting-points",
            json={**_point(region_id), **extra},
            headers=headers,
        )
        assert response.status_code == 201, response.text
        assert response.json()["pole_number"] is None

    accepted = await api_client.post(
        "/api/v1/lighting-points",
        json={**_point(region_id), "pole_number": f"  {'杆' * 64}  "},
        headers=headers,
    )
    assert accepted.status_code == 201, accepted.text
    assert accepted.json()["pole_number"] == "杆" * 64


@pytest.mark.parametrize("value", ["", "   ", "杆" * 65])
async def test_pole_number_invalid_create_and_update(
    api_client: AsyncClient, value: str
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    region_id = await _region(api_client, headers)
    rejected = await api_client.post(
        "/api/v1/lighting-points",
        json={**_point(region_id), "pole_number": value},
        headers=headers,
    )
    assert rejected.status_code == 422, rejected.text

    created = await api_client.post(
        "/api/v1/lighting-points",
        json={**_point(region_id), "pole_number": "retained"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    point_id = created.json()["id"]
    rejected_update = await api_client.patch(
        f"/api/v1/lighting-points/{point_id}",
        json={"pole_number": value},
        headers=headers,
    )
    assert rejected_update.status_code == 422, rejected_update.text
    listed = await api_client.get(
        "/api/v1/lighting-points", params={"region_id": region_id}, headers=headers
    )
    assert listed.status_code == 200, listed.text
    assert [item["pole_number"] for item in listed.json()["items"]] == ["retained"]
