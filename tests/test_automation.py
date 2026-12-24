# Copyright (c) 2026 Marc Allgeier (fidpa)
# SPDX-License-Identifier: MIT
# https://github.com/fidpa/thermal-receipt-webui
"""Tests for the contract automated senders rely on.

Every test here counts sheets at the fake printer, because that is the only
number that costs paper. The most important ones are the two about the key: a
retry must not print, and a deliberate reprint must.
"""

from __future__ import annotations

import json
import os
import threading
import time

import pytest
from conftest import HEALTHY, OUT_OF_PAPER, FakePrinter

import receipt.jobs as jobs_module
from receipt.audit import FILENAME as AUDIT_FILENAME
from receipt.jobs import CONFIRM_DELAY_SECONDS, FREE_HOUR_LIMIT_CM
from receipt.printer import open_roll
from receipt.web import create_app


def test_a_person_may_print_the_same_text_twice(printing_app):
    """Without a key there is no lock; two clicks are two copies."""
    client, printer, _ = printing_app
    for _ in range(2):
        assert client.post("/api/print", json={"text": "Coffee"}).get_json()["ok"] is True
    assert len(printer.jobs) == 2


def test_a_retry_with_the_same_key_costs_no_paper(printing_app):
    """The central promise for a sender that repeats on a timeout."""
    client, printer, _ = printing_app
    first = client.post("/api/print", json={"text": "Page 1", "key": "book-1"}).get_json()
    second = client.post("/api/print", json={"text": "Page 1", "key": "book-1"}).get_json()
    assert first["duplicate"] is False
    assert second["duplicate"] is True
    assert second["ok"] is True
    assert len(printer.jobs) == 1


def test_a_deliberate_reprint_is_possible(printing_app):
    """A second key means a second sheet, of the same text."""
    client, printer, _ = printing_app
    client.post("/api/print", json={"text": "Page 1", "key": "book-1"})
    body = client.post("/api/print", json={"text": "Page 1", "key": "book-1-again"}).get_json()
    assert body["duplicate"] is False
    assert len(printer.jobs) == 2


def test_a_key_reused_for_other_text_is_a_conflict(printing_app):
    """Silently printing the new text would hide a bug in the sender."""
    client, printer, _ = printing_app
    client.post("/api/print", json={"text": "Page 1", "key": "book-1"})
    response = client.post("/api/print", json={"text": "Page 2", "key": "book-1"})
    assert response.status_code == 409
    assert response.get_json()["error"] == "key_conflict"
    assert len(printer.jobs) == 1


def test_an_announced_job_reports_its_progress(printing_app):
    """Sheet count, paper used and what is left, on every answer."""
    client, _, _ = printing_app
    body = client.post(
        "/api/print",
        json={"text": "Pericope 1", "job": "eph", "seq": 1, "sheets": 38, "cm": 400, "key": "e1"},
    ).get_json()
    job = body["job"]
    assert job["id"] == "eph"
    assert job["sheets"] == 38
    assert job["declared_cm"] == 400.0
    assert job["printed_sheets"] == 1
    assert job["printed_cm"] > 0
    assert job["last_seq"] == 1


def test_a_job_does_not_flood_the_history(printing_app):
    """Twenty entries are for a person, not for a book."""
    client, _, _ = printing_app
    for number in range(1, 4):
        client.post("/api/print", json={"text": f"Pericope {number}", "job": "eph", "seq": number})
    client.post("/api/print", json={"text": "By hand"})
    labels = [entry["label"] for entry in client.get("/api/history").get_json()["entries"]]
    assert labels == ["By hand"]


def test_a_sender_can_opt_out_of_the_history(printing_app):
    """Not every automated sender announces a job."""
    client, _, _ = printing_app
    client.post("/api/print", json={"text": "Alert", "history": False})
    assert client.get("/api/history").get_json()["entries"] == []


def test_a_sender_finds_out_where_it_stopped(printing_app):
    """After an interruption: which sheet is provably on the paper."""
    client, _, _ = printing_app
    for number in (1, 2):
        client.post(
            "/api/print",
            json={"text": f"Page {number}", "job": "eph", "seq": number, "key": f"e{number}"},
        )
    time.sleep(CONFIRM_DELAY_SECONDS + 0.2)
    body = client.get("/api/job/eph").get_json()
    assert body["ok"] is True
    assert body["job"]["last_seq"] == 2
    # The printer reported healthy well after the last send, so everything up to
    # the last sheet counts as confirmed.
    assert body["job"]["confirmed_seq"] == 2
    assert [entry["key"] for entry in body["keys"]] == ["e1", "e2"]


def test_an_unknown_job_is_a_404(printing_app):
    """A sender that lost its state gets a clear answer, not an empty job."""
    client, _, _ = printing_app
    response = client.get("/api/job/never-started")
    assert response.status_code == 404
    assert response.get_json()["error"] == "job_unknown"


def test_a_job_can_be_closed(printing_app):
    """'final' ends it, and nothing more goes on that job."""
    client, printer, _ = printing_app
    client.post("/api/print", json={"text": "Last page", "job": "eph", "seq": 1, "final": True})
    response = client.post("/api/print", json={"text": "One more", "job": "eph", "seq": 2})
    assert response.status_code == 409
    assert response.get_json()["error"] == "job_done"
    assert len(printer.jobs) == 1


def test_an_unannounced_flood_is_braked(printing_app):
    """What an alert wave runs into."""
    client, printer, _ = printing_app
    long_text = "Lorem ipsum dolor sit amet. " * 400
    refusal = None
    for number in range(20):
        body = client.post("/api/print", json={"text": f"{long_text} {number}"}).get_json()
        if not body["ok"]:
            refusal = body
            break
    assert refusal is not None
    assert refusal["error"] == "budget_exceeded"
    assert refusal["budget"]["limit_cm"] == FREE_HOUR_LIMIT_CM
    assert len(printer.jobs) < 20


def test_a_budget_refusal_says_when_to_come_back(printing_app):
    """429 with a Retry-After a sender can sleep on."""
    client, _, _ = printing_app
    long_text = "Lorem ipsum dolor sit amet. " * 400
    for number in range(20):
        response = client.post("/api/print", json={"text": f"{long_text} {number}"})
        if response.status_code == 429:
            assert int(response.headers["Retry-After"]) > 0
            return
    raise AssertionError("the free contingent never ran out")


def test_an_announced_job_keeps_its_own_contingent(printing_app):
    """A book must not be braked by, or brake, the alerts."""
    client, _, _ = printing_app
    long_text = "Lorem ipsum dolor sit amet. " * 400
    for number in range(20):
        if not client.post("/api/print", json={"text": f"{long_text} {number}"}).get_json()["ok"]:
            break
    body = client.post(
        "/api/print", json={"text": long_text, "job": "book", "seq": 1, "cm": 1000}
    ).get_json()
    assert body["ok"] is True


def test_an_empty_roll_refuses_before_anything_is_sent(printing_app):
    """Bytes into a printer with no paper are bytes nobody can account for."""
    client, printer, _ = printing_app
    printer.status = list(OUT_OF_PAPER)
    response = client.post("/api/print", json={"text": "Goes nowhere"})
    assert response.status_code == 409
    body = response.get_json()
    assert body["error"] == "printer_not_ready"
    assert body["printer"]["paper_end"] is True
    assert printer.jobs == []

    printer.status = list(HEALTHY)
    assert client.post("/api/print", json={"text": "Goes now"}).get_json()["ok"] is True


def test_an_empty_roll_costs_no_budget(printing_app):
    """Nothing was printed, so nothing is charged."""
    client, printer, _ = printing_app
    printer.status = list(OUT_OF_PAPER)
    client.post("/api/print", json={"text": "x", "job": "book", "seq": 1, "cm": 100})
    printer.status = list(HEALTHY)
    body = client.post(
        "/api/print", json={"text": "x", "job": "book", "seq": 1, "cm": 100}
    ).get_json()
    assert body["job"]["printed_sheets"] == 1


def test_the_lamp_sees_the_paper(printing_app):
    """What the interface shows now comes from the device, not from a port."""
    client, printer, _ = printing_app
    body = client.get("/api/printer").get_json()
    assert body["printer"]["ready"] is True

    printer.status = list(OUT_OF_PAPER)
    body = client.get("/api/printer").get_json()
    assert body["reachable"] is True
    assert body["printer"]["ready"] is False
    assert body["printer"]["reason"]


def test_bad_fields_are_refused_before_any_paper(printing_app):
    """A sender with a bug should hear about it, not print."""
    client, printer, _ = printing_app
    for payload in (
        {"text": "x", "seq": -1},
        {"text": "x", "sheets": 0},
        {"text": "x", "cm": 0},
        {"text": "x", "key": "k" * 200},
    ):
        response = client.post("/api/print", json=payload)
        assert response.status_code == 400
        assert response.get_json()["error"] == "bad_request"
    assert printer.jobs == []


def test_every_attempt_lands_in_the_audit_record(printing_app):
    """The history forgets; this does not."""
    client, printer, state_dir = printing_app
    client.post("/api/print", json={"text": "Page 1", "job": "eph", "seq": 1, "key": "e1"})
    client.post("/api/print", json={"text": "Page 1", "job": "eph", "seq": 1, "key": "e1"})
    printer.status = list(OUT_OF_PAPER)
    client.post("/api/print", json={"text": "Page 2", "job": "eph", "seq": 2})

    records = [
        json.loads(line)
        for line in (state_dir / AUDIT_FILENAME).read_text(encoding="utf-8").splitlines()
    ]
    assert [record["result"] for record in records] == ["ok", "duplicate", "printer_not_ready"]
    assert records[0]["payload"]["job"] == "eph"
    assert records[0]["payload"]["sha"]
    assert all(record["src_ip"] for record in records)


def test_the_resume_after_an_empty_roll_leaves_no_gap(printing_app):
    """The scenario confirmed_seq was built for, end to end.

    Sheet 2 goes out, the roll ends, somebody reloads. The old key for sheet 2
    is spent - answering `duplicate` there would leave a hole in the book, so
    the service refuses it and names the way out.
    """
    client, printer, _ = printing_app
    client.post("/api/print", json={"text": "Sheet 1", "job": "b", "seq": 1, "key": "b-1"})
    time.sleep(CONFIRM_DELAY_SECONDS + 0.2)
    client.post("/api/print", json={"text": "Sheet 2", "job": "b", "seq": 2, "key": "b-2"})

    printer.status = list(OUT_OF_PAPER)
    assert (
        client.post(
            "/api/print", json={"text": "Sheet 3", "job": "b", "seq": 3, "key": "b-3"}
        ).status_code
        == 409
    )
    printer.status = list(HEALTHY)

    job = client.get("/api/job/b").get_json()["job"]
    assert job["interrupted"] is True
    assert job["confirmed_seq"] == 1
    assert job["last_seq"] == 2

    spent = client.post("/api/print", json={"text": "Sheet 2", "job": "b", "seq": 2, "key": "b-2"})
    assert spent.status_code == 409
    assert spent.get_json()["error"] == "key_spent"

    again = client.post(
        "/api/print", json={"text": "Sheet 2", "job": "b", "seq": 2, "key": "b-2-r2"}
    ).get_json()
    assert again["ok"] is True
    assert again["duplicate"] is False
    assert again["job"]["interrupted"] is False
    assert len(printer.jobs) == 3


def test_a_plain_timeout_retry_is_still_a_duplicate(printing_app):
    """Without a fault in between, the key keeps doing its job.

    The distinction matters: a retry after a lost answer must not print, a
    retry after a fault must.
    """
    client, printer, _ = printing_app
    client.post("/api/print", json={"text": "Sheet 1", "job": "b", "seq": 1, "key": "b-1"})
    body = client.post(
        "/api/print", json={"text": "Sheet 1", "job": "b", "seq": 1, "key": "b-1"}
    ).get_json()
    assert body["duplicate"] is True
    assert len(printer.jobs) == 1


def test_a_field_of_the_wrong_type_is_refused_not_ignored(printing_app):
    """Each of these used to answer 200 and quietly do something else."""
    client, printer, _ = printing_app
    for payload in (
        {"text": "x", "seq": "1"},
        {"text": "x", "final": "true"},
        {"text": "x", "cm": "800"},
        {"text": "x", "key": 12345},
        {"text": "x", "sheets": 3.5},
        {"text": "x", "history": "no"},
    ):
        response = client.post("/api/print", json=payload)
        assert response.status_code == 400, payload
        assert response.get_json()["error"] == "bad_request", payload
    assert printer.jobs == []


def test_a_non_finite_length_is_refused(printing_app):
    """NaN compares False against every limit, which switched the budget off."""
    client, printer, _ = printing_app
    for body in ('{"text":"x","cm":NaN}', '{"text":"x","cm":Infinity}'):
        response = client.post("/api/print", data=body, content_type="application/json")
        assert response.status_code == 400
        assert response.get_json()["error"] == "bad_request"
    assert printer.jobs == []


def test_a_job_may_exceed_what_it_declared(printing_app):
    """`cm` is information, not a bound; only the daily cap stops a job."""
    client, _, _ = printing_app
    long_text = "Lorem ipsum dolor sit amet. " * 400
    client.post("/api/print", json={"text": long_text, "job": "small", "seq": 1, "cm": 10})
    body = client.post(
        "/api/print", json={"text": long_text + " 2", "job": "small", "seq": 2}
    ).get_json()
    assert body["ok"] is True


def test_a_job_identifier_stays_reachable_in_a_url(printing_app):
    """A slash in the identifier could never be read back from /api/job/<id>."""
    client, printer, _ = printing_app
    response = client.post("/api/print", json={"text": "x", "job": "book/1", "seq": 1})
    assert response.status_code == 400
    assert response.get_json()["error"] == "bad_request"
    assert printer.jobs == []


def test_even_flasks_own_refusals_are_json(printing_app):
    """A sender that reads ok and error must not meet an HTML page."""
    client, _, _ = printing_app
    for response in (
        client.get("/api/job/"),
        client.post("/api/job/x"),
        client.get("/api/print"),
        client.get("/api/nothing-here"),
    ):
        assert response.content_type.startswith("application/json")
        body = response.get_json()
        assert body["ok"] is False
        assert body["error"] in ("not_found", "method_not_allowed")


def test_an_unexpected_fault_is_json_too(tmp_path, fake_printer):
    """A 500 with a traceback page would break every sender at once."""
    app = create_app(printer=f"127.0.0.1:{fake_printer.port}", state_dir=tmp_path)
    app.config["PROPAGATE_EXCEPTIONS"] = False

    @app.get("/api/boom")
    def boom():
        raise RuntimeError("something went wrong")

    response = app.test_client().get("/api/boom")
    assert response.status_code == 500
    assert response.content_type.startswith("application/json")
    assert response.get_json()["error"] == "internal"


def test_a_print_that_was_not_charged_says_so(printing_app):
    """Paper out, charge not written: the key no longer protects anything."""
    client, printer, state_dir = printing_app
    assert client.post("/api/print", json={"text": "x", "key": "k1"}).get_json()["recorded"] is True

    state_dir.chmod(0o500)
    try:
        body = client.post("/api/print", json={"text": "y", "key": "k2"}).get_json()
    finally:
        state_dir.chmod(0o700)
    assert body["ok"] is True
    assert body["recorded"] is False
    assert len(printer.jobs) == 2


def test_two_senders_at_once_cannot_share_one_gap(printing_app, monkeypatch):
    """One worker, four threads: check, send and charge happen under one lock.

    The free allowance is set so that exactly one of four equal receipts fits.
    Without the lock all four would pass the check before the first one is
    charged, and four sheets would come out of a gap meant for one.
    """
    client, printer, _ = printing_app
    one = client.post("/api/preview", json={"text": "Sheet 0"}).get_json()["length_cm"]
    monkeypatch.setattr(jobs_module, "FREE_HOUR_LIMIT_CM", one * 1.5)
    answers: list[dict] = []
    barrier = threading.Barrier(4)

    def send(number: int) -> None:
        barrier.wait()
        answers.append(client.post("/api/print", json={"text": f"Sheet {number}"}).get_json())

    threads = [threading.Thread(target=send, args=(number,)) for number in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(body["ok"] for body in answers) == [False, False, False, True]
    assert [body["error"] for body in answers if not body["ok"]] == ["budget_exceeded"] * 3
    assert len(printer.jobs) == 1


def test_a_502_leaves_the_key_free_but_marks_the_job(printing_app, tmp_path):
    """Nothing was charged, so the same key prints - but the job is doubtful.

    The sheet *before* the failed one was in the printer when the connection
    broke. Whether it came out whole is exactly what nobody knows.
    """
    client, printer, _ = printing_app
    client.post("/api/print", json={"text": "Sheet 1", "job": "b", "seq": 1, "key": "b-1"})
    printer.close()

    response = client.post(
        "/api/print", json={"text": "Sheet 2", "job": "b", "seq": 2, "key": "b-2"}
    )
    assert response.status_code == 502
    assert response.get_json()["error"] == "printer_unreachable"

    job = client.get("/api/job/b").get_json()
    assert job["job"]["interrupted"] is True
    assert job["job"]["last_seq"] == 1
    # The failed sheet was never charged, so its key is still free.
    assert [entry["key"] for entry in job["keys"]] == ["b-1"]


def test_the_printer_endpoint_reports_the_budget(printing_app):
    """A sender asks once before it starts, not after thirty sheets."""
    client, _, _ = printing_app
    client.post("/api/print", json={"text": "x" * 500})
    budget = client.get("/api/printer").get_json()["budget"]
    assert budget["free"]["hour"]["used_cm"] > 0
    assert budget["free"]["hour"]["limit_cm"] == FREE_HOUR_LIMIT_CM
    assert budget["jobs"]["day"]["limit_cm"] > 0
    assert budget["day_resets_in_seconds"] > 0


def test_a_502_after_a_confirmed_sheet_does_not_freeze_the_job(printing_app):
    """A fault that caught nothing must not cost the rest of the job.

    The sender polls the job (its own step 4), which confirms the last sheet.
    The next receipt then fails with a 502 - but everything sent so far is
    accounted for and the failed receipt was never charged, so nothing is in
    doubt and the job has to carry on confirming.
    """
    client, printer, _ = printing_app
    client.post("/api/print", json={"text": "Sheet 1", "job": "b", "seq": 1, "key": "b-1"})
    time.sleep(CONFIRM_DELAY_SECONDS + 0.2)
    client.post("/api/print", json={"text": "Sheet 2", "job": "b", "seq": 2, "key": "b-2"})
    time.sleep(CONFIRM_DELAY_SECONDS + 0.2)
    assert client.get("/api/job/b").get_json()["job"]["confirmed_seq"] == 2

    printer.close()
    assert (
        client.post(
            "/api/print", json={"text": "Sheet 3", "job": "b", "seq": 3, "key": "b-3"}
        ).status_code
        == 502
    )

    job = client.get("/api/job/b").get_json()["job"]
    assert job["interrupted"] is False
    assert job["confirmed_seq"] == 2

    # The sender carries on at 3, exactly as the flow says, and the mark climbs.
    revived = FakePrinter()
    try:
        client.application.config["PRINTER_PORT"] = revived.port
        for number in (3, 4):
            client.post(
                "/api/print",
                json={"text": f"Sheet {number}", "job": "b", "seq": number, "key": f"b-{number}"},
            )
            time.sleep(CONFIRM_DELAY_SECONDS + 0.2)
        job = client.get("/api/job/b").get_json()["job"]
        assert job["interrupted"] is False
        assert job["confirmed_seq"] == 4
    finally:
        revived.close()
    # Every sheet exactly once: the 502 cost no paper and no reprint.
    assert len(printer.jobs) + len(revived.jobs) == 4


def test_a_roll_job_leaves_no_gap_between_receipts(printing_app):
    """A book should come out as one roll, not as a stack of 40 receipts.

    A full cut feeds nine lines before cutting - 3.3 cm of blank paper each
    time, over a metre across a book.
    """
    client, printer, state_dir = printing_app
    text = "# Pericope 4\n\nA paragraph long enough to have a length."
    full = client.post("/api/preview", json={"text": text}).get_json()
    plain = client.post("/api/preview", json={"text": text, "cut": False}).get_json()
    assert full["cut"] == "full"
    assert plain["cut"] == "none"
    assert full["length_cm"] - plain["length_cm"] == pytest.approx(3.3, abs=0.2)

    for number in (1, 2, 3):
        body = client.post(
            "/api/print",
            json={"text": f"Pericope {number}", "job": "book", "seq": number, "cut": False},
        ).get_json()
        assert body["ok"] is True
        assert body["cut"] == "none"
    # Nothing in the stream cuts, and the service knows the roll is standing.
    assert not any(b"\x1dV" in job for job in printer.jobs)
    assert open_roll(state_dir) == "book"


def test_a_foreign_receipt_is_severed_from_a_standing_roll(printing_app):
    """Otherwise the weather receipt hangs off last night's aborted book."""
    client, printer, state_dir = printing_app
    client.post("/api/print", json={"text": "Pericope 1", "job": "book", "cut": False})
    assert open_roll(state_dir) == "book"

    client.post("/api/print", json={"text": "Weather"})
    # Two cuts in that stream: the separator in front and the receipt's own.
    assert printer.jobs[-1].count(b"\x1dV\x00") == 2
    assert open_roll(state_dir) is None


def test_the_same_job_is_not_severed_from_its_own_roll(printing_app):
    """The separator must not fire between two receipts of one book."""
    client, printer, _ = printing_app
    for number in (1, 2):
        client.post(
            "/api/print",
            json={"text": f"Pericope {number}", "job": "book", "seq": number, "cut": False},
        )
    assert not any(b"\x1dV" in job for job in printer.jobs)


def test_an_invalid_cut_value_is_refused(printing_app):
    """Two documented values, nothing else.

    'partial' is in the list on purpose: it was a third mode until 2026-09-20,
    and a sender still using it must hear about it rather than print a full cut.
    """
    client, printer, _ = printing_app
    for bad in ("full", "partial", "voll", 1, None, 0):
        response = client.post("/api/print", json={"text": "x", "cut": bad})
        assert response.status_code == 400, bad
        assert response.get_json()["error"] == "bad_request"
    assert printer.jobs == []
    assert client.post("/api/preview", json={"text": "x", "cut": "nope"}).status_code == 400


def test_an_unreadable_ledger_stops_printing(printing_app):
    """Treated as empty, it would forget every key and be overwritten.

    A retry under a key that was already printed would then print again.
    """
    client, printer, state_dir = printing_app
    assert client.post("/api/print", json={"text": "x", "key": "k1"}).get_json()["ok"] is True
    ledger = state_dir / "jobs.json"
    if os.geteuid() == 0:
        pytest.skip("root reads the file regardless of its mode")
    ledger.chmod(0)
    try:
        response = client.post("/api/print", json={"text": "x", "key": "k1"})
    finally:
        ledger.chmod(0o600)
    assert response.status_code == 503
    assert response.get_json()["error"] == "ledger_unavailable"
    assert len(printer.jobs) == 1
    assert json.loads(ledger.read_text())["keys"]["k1"]["sha"]


@pytest.mark.parametrize(
    "content",
    [
        '{"version": 1, "jobs": {"a": 5}}',
        '{"version": 1, "free": {"198.51.100.9": [5]}}',
        '{"version": 1, "keys": {"k": {"at_ts": 9e12}}}',
    ],
)
def test_a_single_bad_entry_does_not_stop_the_service(printing_app, content):
    """One entry spoiled by a hand edit is dropped; the rest is still good."""
    client, printer, state_dir = printing_app
    (state_dir / "jobs.json").write_text(content)
    assert client.get("/api/printer").status_code == 200
    body = client.post("/api/print", json={"text": "x", "key": "k"}).get_json()
    assert body["ok"] is True
    assert len(printer.jobs) == 1


def test_a_damaged_ledger_prints_nothing_a_second_time(printing_app):
    """Repaired, it still knows the key; started over, it printed again."""
    client, printer, state_dir = printing_app
    body = {"text": "Invoice", "key": "k1"}
    client.post("/api/print", json=body)
    ledger = state_dir / "jobs.json"
    good = ledger.read_text(encoding="utf-8")
    ledger.write_text(good[:-3], encoding="utf-8")

    response = client.post("/api/print", json=body)
    assert response.status_code == 503
    assert response.get_json()["error"] == "ledger_unavailable"
    assert client.get("/api/printer").status_code == 503
    assert ledger.read_text(encoding="utf-8") == good[:-3]

    ledger.write_text(good, encoding="utf-8")
    assert client.post("/api/print", json=body).get_json()["duplicate"] is True
    assert len(printer.jobs) == 1


# What a sender produces when it truncates in the middle of an emoji: valid JSON,
# but half a surrogate pair, which UTF-8 cannot represent.
HALF_EMOJI = "\ud83d"


def test_half_an_emoji_in_the_text_prints_once(printing_app):
    """The paper was out and the answer a 500, so every retry printed again."""
    client, printer, _ = printing_app
    text = f"Hallo {HALF_EMOJI}"
    first = client.post("/api/print", json={"text": text, "key": "k", "history": True})
    second = client.post("/api/print", json={"text": text, "key": "k", "history": True})
    assert first.status_code == 200
    assert first.get_json()["recorded"] is True
    assert second.get_json()["duplicate"] is True
    assert len(printer.jobs) == 1
    assert client.get("/api/history").get_json()["entries"][0]["text"] == text


def test_half_an_emoji_in_the_key_still_locks(printing_app):
    """A key may hold any characters, and two different ones stay different."""
    client, printer, state_dir = printing_app
    key = f"kü-{HALF_EMOJI}"
    first = client.post("/api/print", json={"text": "x", "key": key, "job": "b"})
    second = client.post("/api/print", json={"text": "x", "key": key, "job": "b"})
    assert first.status_code == 200
    assert first.get_json()["recorded"] is True
    assert second.get_json()["duplicate"] is True
    assert len(printer.jobs) == 1

    other = client.post("/api/print", json={"text": "y", "key": "kü-\ud83e", "job": "b"})
    assert other.status_code == 200
    assert other.get_json()["duplicate"] is False
    assert len(printer.jobs) == 2

    assert [entry["key"] for entry in client.get("/api/job/b").get_json()["keys"]] == [
        key,
        "kü-\ud83e",
    ]
    records = (state_dir / AUDIT_FILENAME).read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["payload"]["key"] for line in records] == [key, key, "kü-\ud83e"]


def test_half_an_emoji_in_a_refused_key_is_a_refusal(printing_app):
    """The refusal is written to the audit record as well."""
    client, printer, _ = printing_app
    response = client.post("/api/print", json={"text": "", "key": HALF_EMOJI})
    assert response.status_code == 400
    assert response.get_json()["error"] == "empty_text"
    assert printer.jobs == []


@pytest.fixture
def quick_confirmation(monkeypatch):
    """A printer so fast that a tenth of a second confirms a sheet."""
    monkeypatch.setattr(jobs_module, "CONFIRM_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(jobs_module, "CONFIRM_SPEED_CM_PER_SECOND", 10_000.0)
    monkeypatch.setattr(jobs_module, "CONFIRM_SHEET_SECONDS", 0.0)
    return lambda: time.sleep(0.1)


def send(client, number, key, **more):
    """Print one numbered sheet of the job 'b' and return the answer."""
    body = {"text": f"Sheet {number}", "job": "b", "seq": number, "key": key, **more}
    return client.post("/api/print", json=body).get_json()


@pytest.mark.parametrize(
    "look",
    [
        lambda client: client.get("/api/job/b"),
        lambda client: client.get("/api/job/unknown"),
        lambda client: client.get("/api/printer"),
        lambda client: client.post("/api/print", json={"text": "someone else"}),
        lambda client: client.post("/api/print", json={"text": "x", "job": "other", "seq": 1}),
    ],
    ids=["own-job", "unknown-job", "printer", "free-print", "other-job"],
)
def test_an_empty_roll_counts_whoever_sees_it(printing_app, quick_confirmation, look):
    """After the last sheet of a job nobody prints for it any more.

    Only a status query or another sender can then notice the empty roll. The
    note used to be taken by a print of the same job alone, and once the paper
    was replaced the torn sheet counted as confirmed.
    """
    client, printer, _ = printing_app
    send(client, 1, "b-1", final=True)
    printer.status = list(OUT_OF_PAPER)
    look(client)
    printer.status = list(HEALTHY)
    quick_confirmation()

    job = client.get("/api/job/b").get_json()["job"]
    assert job["interrupted"] is True
    assert job["confirmed_seq"] is None
    assert send(client, 1, "b-1")["error"] == "key_spent"


def test_a_healthy_look_at_the_printer_settles_a_sheet(printing_app, quick_confirmation):
    """What the interface saw coming out is not in doubt when the roll ends later."""
    client, printer, _ = printing_app
    send(client, 1, "b-1")
    quick_confirmation()
    client.get("/api/printer")
    printer.status = list(OUT_OF_PAPER)
    job = client.get("/api/job/b").get_json()["job"]
    assert job["interrupted"] is False
    assert job["confirmed_seq"] == 1


def test_a_sender_interrupted_twice_leaves_no_gap(printing_app, quick_confirmation, monkeypatch):
    """Follow the README to the letter, crash after the first reprint, start over.

    The reprint of sheet 1 used to clear the note for all of them. The second
    run then heard `duplicate` for 2 to 4, which had never come out.
    """
    client, printer, _ = printing_app
    # All four have to be open when the roll ends, however slow this machine is.
    with monkeypatch.context() as slow:
        slow.setattr(jobs_module, "CONFIRM_DELAY_SECONDS", 3600.0)
        for number in (1, 2, 3, 4):
            send(client, number, f"b-{number}")
        printer.status = list(OUT_OF_PAPER)
        assert send(client, 5, "b-5")["error"] == "printer_not_ready"
    printer.status = list(HEALTHY)
    assert send(client, 1, "b-1-r2")["ok"] is True
    quick_confirmation()

    job = client.get("/api/job/b").get_json()["job"]
    first = (job["confirmed_seq"] or 0) + 1
    for number in range(first, 6):
        fresh = number <= job["last_seq"]
        answer = send(client, number, f"b-{number}-r3" if fresh else f"b-{number}")
        if answer["error"] == "key_spent":
            answer = send(client, number, f"b-{number}-r3")
        assert answer["ok"] is True
        assert answer["duplicate"] is False
    # Sheet 1 went out before the fault and once per run, 2 to 4 before the fault
    # and in the second run, 5 only then.
    paper = b"".join(printer.jobs)
    assert [paper.count(f"Sheet {number}".encode()) for number in range(1, 6)] == [3, 2, 2, 2, 1]

    quick_confirmation()
    job = client.get("/api/job/b").get_json()["job"]
    assert job["interrupted"] is False
    assert job["confirmed_seq"] == 5


def test_a_retry_of_the_reprint_is_a_duplicate(printing_app):
    """While sheet 2 is still in doubt, the fresh key of sheet 1 has to lock."""
    client, printer, _ = printing_app
    send(client, 1, "b-1")
    send(client, 2, "b-2")
    printer.status = list(OUT_OF_PAPER)
    client.get("/api/printer")
    printer.status = list(HEALTHY)
    send(client, 1, "b-1-r2")
    assert send(client, 1, "b-1-r2")["duplicate"] is True
    assert send(client, 2, "b-2")["error"] == "key_spent"
    assert len(printer.jobs) == 3


def test_the_last_sheet_can_be_reprinted_after_final(printing_app, quick_confirmation):
    """The README says so; the service answered 409 job_done."""
    client, printer, _ = printing_app
    send(client, 1, "b-1")
    quick_confirmation()
    send(client, 2, "b-2", final=True)
    printer.status = list(OUT_OF_PAPER)
    client.get("/api/job/b")
    printer.status = list(HEALTHY)

    assert send(client, 3, "b-3")["error"] == "job_done"
    again = send(client, 2, "b-2-r2", final=True)
    assert again["ok"] is True
    assert again["job"]["done"] is True
    quick_confirmation()
    assert client.get("/api/job/b").get_json()["job"]["confirmed_seq"] == 2
    assert send(client, 2, "b-2-r3")["error"] == "job_done"


def test_a_receipt_that_never_fits_gets_no_retry_after(printing_app):
    """Longer than a whole hour allows: a sender would come back forever."""
    client, printer, _ = printing_app
    text = "word " * 4000
    response = client.post("/api/print", json={"text": text, "size": "large"})
    body = response.get_json()
    assert response.status_code == 429
    assert body["error"] == "budget_exceeded"
    assert body["length_cm"] > FREE_HOUR_LIMIT_CM
    assert body["budget"]["retry_after_seconds"] is None
    assert "Retry-After" not in response.headers
    assert printer.jobs == []
    # The way out the message names.
    announced = {"text": text, "size": "large", "job": "long", "seq": 1}
    assert client.post("/api/print", json=announced).get_json()["ok"] is True


@pytest.mark.parametrize("job", ["book\n", ".", ".."])
def test_a_job_that_cannot_be_asked_for_is_refused(printing_app, job):
    """A line feed read along from a file used to open a second job."""
    client, printer, _ = printing_app
    response = client.post("/api/print", json={"text": "x", "job": job})
    assert response.status_code == 400
    assert response.get_json()["error"] == "bad_request"
    assert printer.jobs == []


@pytest.mark.parametrize("size", ["Large", "", "huge"])
def test_an_unknown_size_is_refused(printing_app, size):
    """It used to print at the normal size and report success."""
    client, printer, _ = printing_app
    for path in ("/api/print", "/api/preview"):
        response = client.post(path, json={"text": "x", "size": size})
        assert response.status_code == 400
        assert response.get_json()["error"] == "bad_request"
    assert printer.jobs == []


def test_a_program_hears_about_a_heading_that_is_cut_off(printing_app):
    """It never sees the preview, where the missing words would show."""
    client, _, _ = printing_app
    long = {"text": "# " + "x " * 30, "key": "k"}
    first = client.post("/api/print", json=long).get_json()
    again = client.post("/api/print", json=long).get_json()
    assert "59 characters" in first["warning"]
    assert again["duplicate"] is True
    assert again["warning"] == first["warning"]
    assert client.post("/api/print", json={"text": "# short"}).get_json()["warning"] is None


def test_a_roll_without_a_job_belongs_to_its_sender(printing_app):
    """All receipts without a job used to count as one, whoever sent them."""
    client, printer, state_dir = printing_app

    def post(ip, **body):
        client.post("/api/print", json=body, headers={"X-Forwarded-For": ip})
        return printer.jobs[-1].count(b"\x1dV")

    assert post("198.51.100.1", text="one", cut=False) == 0
    assert post("198.51.100.1", text="two", cut=False) == 0
    # The separator in front and the receipt's own cut.
    assert post("198.51.100.2", text="someone else") == 2
    assert open_roll(state_dir) is None


@pytest.mark.parametrize("field", ["key", "job"])
def test_an_overlong_identifier_does_not_fill_the_record(printing_app, field):
    """Two dozen of them used to push every earlier record out."""
    client, _, state_dir = printing_app
    response = client.post("/api/print", json={"text": "x", field: "k" * 400_000})
    assert response.status_code == 400
    lines = (state_dir / AUDIT_FILENAME).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert len(lines[0]) < 1000
    assert "400000 characters" in json.loads(lines[0])["payload"][field]
