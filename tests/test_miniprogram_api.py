"""Native client routes must work with the public page gateway enabled."""
import secrets

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import auth, closet, selfit_inspiration, storage
from app.main import app


@pytest.mark.parametrize("path", [
    "/api/v1/selfit/sessions/{session_id}/gender",
    "/api/v1/selfit/sessions/{session_id}/profile",
    "/api/v1/selfit/sessions/{session_id}/preferences",
    "/api/v1/selfit/sessions/{session_id}/vibe",
    "/api/v1/selfit/me/gender",
    "/api/v1/selfit/me/profile",
    "/selfit/try-on/inspiration-notes/{note_id}/favorite",
    "/closet/outfits/{outfit_id}",
])
def test_native_updates_use_the_website_handler(path):
    routes = {(route.path, method): route.endpoint for route in app.routes
              if isinstance(route, APIRoute) for method in route.methods}
    assert routes[(path + "/update", "POST")] is routes[(path, "PATCH")]


def test_native_studio_reads_use_the_signed_in_account(monkeypatch, tmp_path):
    monkeypatch.setenv("SELFIT_ENV", "production")
    monkeypatch.setenv("SELFIT_AUTH_SECRET", secrets.token_urlsafe(32))
    monkeypatch.setattr(storage, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(auth, "AUTH_STORE_PATH", tmp_path / "auth" / "accounts.json")
    with TestClient(app, follow_redirects=False) as client:
        preferences = "/selfit/try-on/preferences"
        history = "/selfit/try-on/records"
        assert client.get(preferences).status_code == 401
        assert client.get(history).status_code == 401
        first, second = [client.post("/auth/guest").raise_for_status().json() for _ in range(2)]
        assert first["user"]["user_id"] != second["user"]["user_id"]
        first_headers = {"Authorization": "Bearer " + first["access_token"]}
        second_headers = {"Authorization": "Bearer " + second["access_token"]}
        with storage.user_storage(first["user"]["user_id"]):
            closet.update_user_preferences({"current_model_id": "self"})
            closet._write_tryon_records_manifest({"records": [{"record_id": "first-outfit"}]})
        assert client.get(preferences, headers=first_headers).json()["current_model_id"] == "self"
        assert client.get(preferences, headers=second_headers).json()["current_model_id"] != "self"
        assert [record["record_id"] for record in client.get(history, headers=first_headers).json()["records"]] == ["first-outfit"]
        assert client.get(history, headers=second_headers).json()["records"] == []
        wardrobe = client.get("/selfit/try-on/wardrobe", headers=first_headers).raise_for_status().json()
        item_id = wardrobe["items"][0]["item_id"]
        outfit = client.post("/selfit/try-on/outfits", headers=first_headers,
                             json={"item_ids": [item_id], "title": "Only mine"}).raise_for_status().json()
        path = "/selfit/try-on/outfits/" + outfit["outfit_id"]
        assert client.get(path).status_code == 401
        assert client.get(path, headers=second_headers).status_code == 404
        assert client.get(path, headers=first_headers).raise_for_status().json()["item_ids"] == [item_id]
        update = "/closet/outfits/" + outfit["outfit_id"] + "/update"
        assert client.post(update, json={"favorite": True}).status_code == 401
        assert client.post(update, json={"favorite": True}, headers=second_headers).status_code == 404
        assert client.post(update, json={"favorite": "false"}, headers=first_headers).status_code == 422
        for value in (True, True, False):
            response = client.post(update, json={"favorite": value}, headers=first_headers)
            assert response.raise_for_status().json()["favorite"] is value
            assert client.get(path, headers=first_headers).json()["favorite"] is value


def test_native_favorite_shares_web_state_and_checks_owner(monkeypatch, tmp_path):
    monkeypatch.setenv("SELFIT_ENV", "production")
    monkeypatch.setenv("SELFIT_AUTH_SECRET", secrets.token_urlsafe(32))
    monkeypatch.setattr(storage, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(auth, "AUTH_STORE_PATH", tmp_path / "accounts.json")
    monkeypatch.setattr(selfit_inspiration, "resolve_profile", lambda uid: {"persona_id": "mute"})
    notes = "/selfit/try-on/inspiration-notes"
    with TestClient(app, follow_redirects=False) as client:
        owner, other = [
            {"Authorization": "Bearer " + client.post("/auth/guest").raise_for_status().json()["access_token"]}
            for _ in range(2)
        ]
        note = client.get(notes, headers=owner).raise_for_status().json()["notes"][0]
        favorite = f"{notes}/{note['id']}/favorite"
        update = favorite + "/update"
        assert client.post(update, json={"favorite": True}).status_code == 401
        assert client.post(update, headers=owner, json={"favorite": "no"}).status_code == 422
        assert client.post(update, headers=owner, json={"favorite": True}).json()["favorite"] is True
        assert client.get(notes, headers=other).json()["saved_notes"] == []
        assert client.get(notes, headers=owner).json()["saved_notes"][0]["id"] == note["id"]
        assert client.patch(favorite, headers=owner, json={"favorite": False}).json()["favorite"] is False
        assert client.get(notes, headers=owner).json()["saved_notes"] == []
