import re

import pytest
import wn_helpers as h
from fastapi.testclient import TestClient


@pytest.fixture
def client(make_settings):
    from wndemo.api import create_app

    return TestClient(create_app(make_settings(WN_BACKENDS="fake"),
                                 sources={"fake": h.FakeSource("fake")}))


def test_index_is_html_with_banner_and_attribution(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    html = r.text
    assert "Not an official forecast" in html
    assert "NCHMF" in html and "nchmf.gov.vn" in html
    assert "Không phải dự báo chính thức" in html
    assert "CC BY 4.0" in html
    assert ("Forecast data: Google DeepMind WeatherNext (CC BY 4.0) via Open-Meteo "
            "(CC BY 4.0); ECMWF IFS ensemble via Open-Meteo") in html
    assert "Compare ECMWF ensemble" in html


def test_index_references_vendored_leaflet_and_it_is_served(client):
    html = client.get("/").text
    m = re.search(r"""["']([^"']*static/vendor/leaflet\.js[^"']*)["']""", html)
    assert m, "page must reference static/vendor/leaflet.js"
    url = m.group(1)
    if not url.startswith(("/", "http")):
        url = "/" + url
    r = client.get(url)
    assert r.status_code == 200
    assert len(r.content) > 20_000
    assert b"Leaflet" in r.content[:2000] or b"leaflet" in r.content[:2000]
