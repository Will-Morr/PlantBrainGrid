from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from threading import Thread

from tools.serve_species_execution import ReportHandler


@contextmanager
def report_server(reports):
    with ThreadingHTTPServer(("127.0.0.1", 0), ReportHandler) as server:
        server.reports = reports
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            worker.join()


def request(address, method, path):
    connection = HTTPConnection(*address, timeout=2)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def test_only_configured_html_routes_are_served(tmp_path):
    residents = tmp_path / "residents.html"
    newborns = tmp_path / "newborns.html"
    unlisted = tmp_path / "execution.json"
    residents.write_bytes(b"<h1>Residents</h1>")
    newborns.write_bytes(b"<h1>Newborns</h1>")
    unlisted.write_bytes(b'{"raw_trace": "private-input"}')
    with report_server({"/": residents, "/newborn/": newborns}) as address:
        status, headers, body = request(address, "GET", "/?selected=S12")
        assert (status, body) == (200, residents.read_bytes())
        assert headers["Content-Type"] == "text/html; charset=utf-8"
        assert headers["Cache-Control"] == "no-cache, private"
        assert headers["X-Content-Type-Options"] == "nosniff"
        status, headers, body = request(address, "HEAD", "/newborn/")
        assert (status, body) == (200, b"")
        assert int(headers["Content-Length"]) == newborns.stat().st_size
        assert request(address, "GET", "/newborn/")[2] == newborns.read_bytes()
        for path in ("/newborn", "/execution.json", "/residents.html", "/runs/", "/favicon.ico"):
            status, _, body = request(address, "GET", path)
            assert status == 404
            assert b"private-input" not in body


def test_missing_report_returns_generic_unavailable_response(tmp_path):
    missing = tmp_path / "unpublished-report.html"
    with report_server({"/": missing}) as address:
        status, _, body = request(address, "GET", "/")
        assert status == 503
        assert str(missing).encode() not in body
        assert request(address, "GET", "/newborn/")[0] == 404
