from fastapi.testclient import TestClient

BODY = {"model": "mock", "messages": [{"role": "user", "content": "hi"}]}


def test_missing_key_401_openai_shape(client: TestClient) -> None:
    response = client.post("/v1/chat/completions", json=BODY)
    assert response.status_code == 401
    error = response.json()["error"]
    assert error["message"] == "Invalid API key."
    assert error["type"] == "authentication_error"


def test_auth_checked_before_body(client: TestClient) -> None:
    # Unauthenticated callers learn nothing about the request schema.
    response = client.post("/v1/chat/completions", json={"nonsense": True})
    assert response.status_code == 401


def test_bearer_and_x_api_key_both_accepted(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    key = auth_headers["Authorization"].removeprefix("Bearer ")
    assert client.post("/v1/chat/completions", json=BODY, headers=auth_headers).status_code == 200
    assert (
        client.post("/v1/chat/completions", json=BODY, headers={"x-api-key": key}).status_code
        == 200
    )


def test_invalid_key_error_does_not_echo_key(client: TestClient) -> None:
    bad = "dw_deadbeef_" + "s" * 43
    response = client.post("/v1/chat/completions", json=BODY, headers={"x-api-key": bad})
    assert response.status_code == 401
    assert bad not in response.text
    assert "deadbeef" not in response.text


def test_health_needs_no_key(client: TestClient) -> None:
    assert client.get("/healthz").status_code == 200
