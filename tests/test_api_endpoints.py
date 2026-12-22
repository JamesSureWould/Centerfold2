"""End-to-end FastAPI endpoint and web UI route tests using offline mock adapter."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings


def test_ui_pages_and_health(client: TestClient) -> None:
    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert "mock" in body["adapters"]

    for route in ("/", "/discover", "/subscriptions"):
        resp = client.get(route)
        assert resp.status_code == 200
        assert "ArchiveVault" in resp.text


def test_discover_download_gallery_tags_and_delete_flow(
    client: TestClient,
    test_settings: Settings,
) -> None:
    # 1. Discover search via mock adapter
    search_resp = client.post(
        "/api/discover/search",
        json={"query": "neon_architecture", "adapters": ["mock"], "limit": 3},
    )
    assert search_resp.status_code == 200
    search_data = search_resp.json()
    assert len(search_data["results"]) == 3
    assert all(r["already_cataloged"] is False for r in search_data["results"])

    # 2. Queue synchronous download via mock adapter with subject and extra tags
    dl_resp = client.post(
        "/api/discover/download",
        json={
            "adapter_name": "mock",
            "target_url_or_query": "neon_architecture",
            "subject_name": "Studio K",
            "tags": ["fav", "reference"],
            "limit": 3,
            "sync": True,
        },
    )
    assert dl_resp.status_code == 202
    job = dl_resp.json()
    assert job["status"] == "success"
    assert job["items_downloaded"] == 3
    assert job["items_skipped"] == 0

    # 3. Re-running discover search now flags items as already_cataloged
    search_again = client.post(
        "/api/discover/search",
        json={"query": "neon_architecture", "adapters": ["mock"], "limit": 3},
    )
    assert search_again.status_code == 200
    assert all(r["already_cataloged"] is True for r in search_again.json()["results"])

    # 4. Query gallery with booru syntax
    gallery = client.get("/api/media", params={"q": 'subject:"Studio K" +fav source:mock'})
    assert gallery.status_code == 200
    page = gallery.json()
    assert page["total"] == 3
    items = page["items"]

    # Verify thumbnails & originals are served via /media mount
    first_item = items[0]
    assert client.get(first_item["media_url"]).status_code == 200
    assert client.get(first_item["thumb_url"]).status_code == 200

    # 5. Single item tag editing
    patch_resp = client.patch(
        f"/api/media/{first_item['id']}",
        json={"add_tags": ["hero_shot"], "remove_tags": ["reference"]},
    )
    assert patch_resp.status_code == 200
    patched = patch_resp.json()
    assert "hero_shot" in patched["tags"]
    assert "reference" not in patched["tags"]

    # 6. Bulk tag editing across all 3 items
    all_ids = [i["id"] for i in items]
    bulk_resp = client.post(
        "/api/media/bulk-tags",
        json={"media_ids": all_ids, "add_tags": ["curated"], "remove_tags": ["fav"]},
    )
    assert bulk_resp.status_code == 200
    assert bulk_resp.json()["updated"] == 3

    curated_check = client.get("/api/media", params={"q": "+curated -fav"})
    assert curated_check.json()["total"] == 3

    # 7. Delete single item (DB + disk)
    orig_path = test_settings.media_dir / first_item["file_path"]
    thumb_path = test_settings.media_dir / first_item["thumb_path"]
    assert orig_path.exists()
    assert thumb_path.exists()

    del_resp = client.delete(f"/api/media/{first_item['id']}")
    assert del_resp.status_code == 200
    assert not orig_path.exists()
    assert not thumb_path.exists()
    assert client.get(f"/api/media/{first_item['id']}").status_code == 404

    # 8. Stats reflect updated counts
    stats = client.get("/api/stats").json()
    assert stats["total_media"] == 2
    assert stats["total_subjects"] == 1


def test_subscriptions_crud_run_now_and_logs(client: TestClient) -> None:
    create_resp = client.post(
        "/api/subscriptions",
        json={
            "subject_name": "Auto Artist",
            "adapter_name": "mock",
            "target_url_or_query": "space_station_image",
            "interval_minutes": 15,
            "active": True,
        },
    )
    assert create_resp.status_code == 201
    sub = create_resp.json()
    sub_id = sub["id"]
    assert sub["subject"]["name"] == "Auto Artist"
    assert sub["active"] is True

    # Pause subscription
    pause_resp = client.patch(f"/api/subscriptions/{sub_id}", json={"active": False, "interval_minutes": 45})
    assert pause_resp.status_code == 200
    assert pause_resp.json()["active"] is False
    assert pause_resp.json()["interval_minutes"] == 45

    # Manual "Run Now" sync (synchronous mode)
    run_resp = client.post(f"/api/subscriptions/{sub_id}/run", params={"sync": "true"})
    assert run_resp.status_code == 202
    job = run_resp.json()
    assert job["status"] == "success"
    assert job["items_downloaded"] >= 1
    assert job["subscription_id"] == sub_id

    # Logs endpoint lists the completed job
    logs_resp = client.get("/api/logs", params={"subscription_id": sub_id})
    assert logs_resp.status_code == 200
    logs = logs_resp.json()
    assert len(logs) == 1
    assert logs[0]["status"] == "success"

    # Delete subscription (logs preserved with subscription_id = null)
    del_resp = client.delete(f"/api/subscriptions/{sub_id}")
    assert del_resp.status_code == 200
    assert client.get("/api/subscriptions").json() == []
