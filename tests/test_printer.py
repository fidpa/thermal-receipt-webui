# Copyright (c) 2026 Marc Allgeier (fidpa)
# SPDX-License-Identifier: MIT
# https://github.com/fidpa/thermal-receipt-webui
"""Tests for the status query.

The bit decoding is a pure function, so it is tested without a socket. The
round trip over the wire gets one test against the loopback printer, because a
query that never leaves the process proves nothing about the protocol.
"""

from __future__ import annotations

import socketserver
import sys
import threading
from http.server import BaseHTTPRequestHandler

import pytest
from conftest import COVER_OPEN, HEALTHY, OUT_OF_PAPER

from receipt import printer as printer_module
from receipt.cli import main
from receipt.printer import decode_status, is_reachable, read_status
from receipt.web import create_app

# Read off a TM-T20IV on 19.09.2026: the device answers all four levels.
MEASURED = [0x16, 0x12, 0x12, 0x12]


def test_a_healthy_printer_is_ready():
    """The bytes of the real device decode to 'nothing in the way'."""
    status = decode_status(MEASURED)
    assert status is not None
    assert status.ready is True
    assert status.reason == ""
    assert not status.paper_end and not status.cover_open and not status.error


def test_an_empty_roll_is_not_ready():
    """Paper end shows up in the offline status and the paper sensor."""
    status = decode_status(list(OUT_OF_PAPER))
    assert status is not None
    assert status.paper_end is True
    assert status.ready is False
    assert "paper" in status.reason.lower()


def test_an_open_cover_is_not_ready():
    """Bit 2 of the offline status."""
    status = decode_status([0x16, 0x16, 0x12, 0x12])
    assert status is not None
    assert status.cover_open is True
    assert status.ready is False


def test_a_paper_near_end_still_prints():
    """The roll running out is a hint, not a refusal."""
    status = decode_status([0x16, 0x12, 0x12, 0x1E])
    assert status is not None
    assert status.paper_low is True
    assert status.ready is True


def test_an_offline_device_is_not_ready():
    """Bit 3 of the printer status."""
    status = decode_status([0x1E, 0x12, 0x12, 0x12])
    assert status is not None
    assert status.online is False
    assert status.ready is False


def test_an_error_is_collected_from_both_levels():
    """The offline status flags that there is one, the error status which."""
    assert decode_status([0x16, 0x52, 0x12, 0x12]).error is True
    assert decode_status([0x16, 0x12, 0x1A, 0x12]).error is True
    assert decode_status([0x16, 0x12, 0x32, 0x12]).error is True


def test_anything_but_a_status_byte_is_rejected():
    """Port 9100 is a popular port; a node exporter is not a printer.

    Bit 1 and bit 4 are set in every status byte and bit 0 and bit 7 are clear.
    Without that check an arbitrary answer would decode into a plausible-looking
    state.
    """
    assert decode_status([0x00, 0x00, 0x00, 0x00]) is None
    assert decode_status([0x16, 0x12, 0x12, 0xFF]) is None
    assert decode_status([0x16, 0x12, 0x12]) is None
    assert decode_status([]) is None


def test_the_status_survives_the_wire(fake_printer):
    """Four queries over one connection, in order, decoded at the end."""
    status = read_status("127.0.0.1", fake_printer.port)
    assert status is not None
    assert status.ready is True

    fake_printer.status = list(OUT_OF_PAPER)
    assert read_status("127.0.0.1", fake_printer.port).paper_end is True

    fake_printer.status = list(HEALTHY)
    assert is_reachable("127.0.0.1", fake_printer.port) is True


class Banner(socketserver.BaseRequestHandler):
    """A service that speaks first, as SSH and mail servers do."""

    def handle(self):
        self.request.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")
        while self.request.recv(4096):
            pass


class Dialect(socketserver.BaseRequestHandler):
    """A printer that reports its state in bytes this project does not know."""

    def handle(self):
        self.request.sendall(b"\x10\x00\x00\x0f")
        while self.request.recv(4096):
            pass


class QuietHTTP(BaseHTTPRequestHandler):
    """A web server: silent until it has a whole line, then an error page."""

    def log_message(self, *args):
        pass


@pytest.fixture
def service(monkeypatch):
    """Start one of the services above on the loopback interface."""
    monkeypatch.setattr(printer_module, "STATUS_TIMEOUT_SECONDS", 0.2)
    servers = []

    def start(handler):
        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        # The code under test hangs up on these services; that is no error here.
        server.handle_error = lambda *_: None
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        servers.append(server)
        return f"127.0.0.1:{server.server_address[1]}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("handler", "error"), [(Banner, "printer_not_ready"), (QuietHTTP, "printer_unreachable")]
)
def test_another_service_on_the_port_prints_nothing(service, tmp_path, monkeypatch, handler, error):
    """'Printed' for a receipt a web server swallowed is the worst answer."""
    address = service(handler)
    client = create_app(printer=address, state_dir=tmp_path).test_client()
    body = client.post("/api/print", json={"text": "x", "key": "k"}).get_json()
    assert body["ok"] is False
    assert body["error"] == error
    budget = client.get("/api/printer").get_json()["budget"]
    assert budget["free"]["hour"]["used_cm"] == 0
    assert client.get("/api/history").get_json()["entries"] == []

    monkeypatch.setenv("RECEIPT_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["receipt.cli", "-", "--text", "x", "--host", address])
    assert main() == 1


def test_a_printer_with_another_dialect_still_prints(service, tmp_path):
    """No status is no proof against the device; only plain text is."""
    client = create_app(printer=service(Dialect), state_dir=tmp_path).test_client()
    body = client.post("/api/print", json={"text": "x"}).get_json()
    assert body["ok"] is True
    assert body["printer"] is None


def test_an_unreachable_printer_has_no_status():
    """Port 1 has nothing listening, so the query fails fast."""
    assert read_status("127.0.0.1", 1) is None
    assert is_reachable("127.0.0.1", 1) is False


def test_the_reason_names_the_cause_not_the_consequence():
    """A real device also goes offline when the roll is empty.

    'Printer is offline' is formally right and useless to whoever has to
    reload the paper.
    """
    assert decode_status(list(OUT_OF_PAPER)).reason == "Out of paper."
    assert decode_status(list(COVER_OPEN)).reason == "Cover is open."
    # Offline with no further cause named stays 'offline'.
    assert decode_status([0x1E, 0x12, 0x12, 0x12]).reason == "Printer is offline."
