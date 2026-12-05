"""/predictGrid rejects bad input with a 400 instead of a 500."""
import pytest

from app import _parse_predict_request


@pytest.mark.parametrize("body,error", [
    (None, "JSON object"),
    ([], "JSON object"),
    ({"round": "Monaco Grand Prix", "qualifying_pos": 3}, "name"),
    ({"name": "Max Verstappen", "qualifying_pos": 3}, "round"),
    ({"name": "Max Verstappen", "round": "Monaco Grand Prix"}, "qualifying_pos"),
    ({"name": "Max Verstappen", "round": "Monaco Grand Prix", "qualifying_pos": "P3"}, "qualifying_pos"),
    ({"name": "Max Verstappen", "round": "Monaco Grand Prix", "qualifying_pos": 0}, "qualifying_pos"),
    ({"name": "Max Verstappen", "round": "Monaco Grand Prix", "qualifying_pos": 99}, "qualifying_pos"),
    ({"name": "Max Verstappen", "round": "Monaco Grand Prix", "qualifying_pos": True}, "qualifying_pos"),
])
def test_invalid_bodies_are_rejected(body, error):
    parsed, message = _parse_predict_request(body)
    assert parsed is None and error in message


def test_numeric_string_position_is_accepted():
    # The Next.js predictor sends String(quali).
    parsed, message = _parse_predict_request(
        {"name": " Max Verstappen ", "round": "Monaco Grand Prix", "qualifying_pos": "7"})
    assert message is None
    assert parsed == ("Max Verstappen", "Monaco Grand Prix", 7)


@pytest.mark.parametrize("payload", ["not json", "{}", '{"name": "x"}'])
def test_endpoint_returns_400_for_bad_payloads(client, payload):
    resp = client.post("/predictGrid", data=payload, content_type="application/json")
    assert resp.status_code == 400
    assert "error" in resp.get_json()
