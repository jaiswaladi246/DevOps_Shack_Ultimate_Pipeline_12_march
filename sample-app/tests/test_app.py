import runpy
from unittest.mock import patch

import pytest
from flask import Flask

from app import app


@pytest.fixture
def client():
    with app.test_client() as client:
        yield client


def test_application_initializes():
    assert isinstance(app, Flask)
    assert app.name == "app"


def test_home_returns_json(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.mimetype == "application/json"


def test_home_schema(client):
    data = client.get("/").get_json()
    assert isinstance(data, dict)
    for key in ("app", "status", "message"):
        assert isinstance(data[key], str)


def test_identity(client):
    assert client.get("/").get_json()["app"] == "devops-demo"


def test_health(client):
    assert client.get("/").get_json()["status"] == "ok"


def test_greeting(client):
    assert client.get("/").get_json()["message"] == "Hello from the DevOps pipeline!"


def test_missing_route(client):
    assert client.get("/missing").status_code == 404


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_unsupported_method(client, method):
    response = client.open("/", method=method)
    assert response.status_code == 405
    assert "GET" in response.allow


def test_repeat_requests(client):
    first = client.get("/")
    for _ in range(3):
        response = client.get("/")
        assert response.status_code == first.status_code == 200
        assert response.get_json() == first.get_json()


def test_script_starts_server_on_configured_port():
    with patch.object(Flask, "run", autospec=True) as run:
        namespace = runpy.run_module("app", run_name="__main__")
    run.assert_called_once_with(namespace["app"], host="0.0.0.0", port=8080)
