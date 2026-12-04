from dataclasses import replace
from datetime import date
from decimal import Decimal

import httpx
import pytest
from conftest import FakeSure, conn
from sqlalchemy import select

from spe import vouchers, writer
from spe.db import Evidence
from spe.providers import NeedsAuth
from spe.providers.edenred_it import (
    WALLET,
    EdenredClient,
    keep_first_ids,
    normalize,
    session_from_browser,
)
from spe.vouchers import Kind


def row(when, code, value="8", n=1, shop="100001", term="000000001", desc="Utilizzo BUONI/VOUCHER presso ESSELUNGA - MILANO - CENTRO"):
    return {"dataOperazione": when, "codOperazione": code, "valBuono": value, "numBuoni": str(n), "descOperazione": desc,
            "elencoDettagli": [{"eserCd": shop, "termCd": term}]}


def test_portal_session_opens_through_the_json_handoff():
    def portal(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/nup/sso":  # answers where to go instead of redirecting (since 2026-12)
            return httpx.Response(200, json={"redirectPage": "/group/portale-beneficiari?language=it-IT"}, headers={"set-cookie": "JSESSIONID=s; Path=/"})
        assert req.url.path == "/group/portale-beneficiari" and req.headers["cookie"] == "JSESSIONID=s"
        return httpx.Response(200, text="<script>Liferay.authToken = 'pa';</script>")

    client = EdenredClient("rt", transport=httpx.MockTransport(portal))
    client.access_token = "at"
    client.open_portal()
    assert client.p_auth == "pa"


def test_the_session_is_imported_only_after_the_sms_code():
    class Tab:
        def __init__(self, uuid):
            self.storage = ['{"data": "rt"}', uuid]

        def evaluate(self, expression):
            return self.storage

    with pytest.raises(NeedsAuth):  # signed in, code page still open: its session would be refused later
        session_from_browser(Tab(None))
    assert session_from_browser(Tab('{"data": "mfa"}'))["refresh_token"] == "rt"


def test_one_checkout_paid_with_three_vouchers_is_one_movement():
    rows = [row("10/11/2026 13:52:04", "04") for _ in range(3)] + [
        row("10/11/2026 13:52:04", "04", shop="100002"),  # another shop, same second: another checkout
        row("02/11/2026 00:17:15", "03", n=20, shop=None, term=None, desc="Ordine di BUONI/VOUCHER su CLOUD"),
        row("11/11/2026 12:22:00", "02", n=2, shop=None, term=None, desc="Ricarica BUONI/VOUCHER sulla TESSERA"),
        row("11/11/2026 12:30:00", "99", desc="something new"),
    ]
    got = sorted(((m.kind, m.amount, m.booked_on) for m in normalize(rows)), key=str)
    assert got == sorted([
        (Kind.REDEMPTION, Decimal(24), date(2026, 11, 10)),
        (Kind.REDEMPTION, Decimal(8), date(2026, 11, 10)),
        (Kind.ISSUANCE, Decimal(160), date(2026, 11, 2)),
        (Kind.TRANSFER, Decimal(16), date(2026, 11, 11)),
        (Kind.OTHER, Decimal(8), date(2026, 11, 11)),  # unknown codes are held, never guessed
    ], key=str)
    assert len({m.source_id for m in normalize(rows)}) == 5
    assert normalize(rows)[0].description == "ESSELUNGA - MILANO - CENTRO" and normalize(rows)[0].merchant == "Esselunga"


def test_a_checkout_whose_till_changes_when_it_settles_is_written_once(db):
    """Seen live: the same €64 read with till 000014242 at night and 000290153 in the morning."""
    night = normalize([row("14/11/2026 19:48:32", "04", term="000014242") for _ in range(8)])
    morning = normalize([row("14/11/2026 19:48:32", "04", term="000290153") for _ in range(8)])
    assert [m.source_id for m in night] == [m.source_id for m in morning]

    sure, c, accounts = FakeSure(), conn(db, "edenred_it"), {WALLET: "11111111-1111-1111-1111-111111111111"}
    older = replace(night[0], source_id=night[0].source_id + ":000014242")  # as the previous release wrote it
    vouchers.stage(db, c, [older], accounts)
    assert writer.apply(db, sure.client(), 1)["created"] == 1
    known = list(db.scalars(select(Evidence.key)))
    vouchers.stage(db, c, keep_first_ids(morning, known), accounts)
    assert writer.apply(db, sure.client(), 1) == {} and len(sure.rows) == 1

    # already written twice by the previous release: not a third time
    known.append(known[0].removesuffix("000014242") + "000290153")
    assert keep_first_ids(morning, known) == []
