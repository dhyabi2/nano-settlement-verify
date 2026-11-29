"""Laws for nano_quorum: what several nodes have to say before a payment is believed.

No test touches the network: every endpoint is a dict of stubbed replies, and
the no_sockets fixture fails any test that tries to open one.

The shape under test is deliberately paranoid, so these laws are mostly about
what is REFUSED - a duplicate endpoint, a contradiction, a silence mistaken for
a "no" - rather than about the happy path.
"""

import http.client
import json
import pathlib
from collections.abc import Mapping

import pytest

from nano_settlement_verify import quorum as nano_quorum
import nano_settlement_verify
from nano_settlement_verify.quorum import (
    AGREE_DEFAULT,
    Corroboration,
    Disagreement,
    NotCorroborated,
    balance_corroborated,
    distinct_endpoints,
    post_json_failover,
    verify_corroborated,
)
from nano_settlement_verify import Mismatch

A = "http://127.0.0.1:7071"
B = "http://127.0.0.1:7072"
C = "http://127.0.0.1:7073"

HASH = "B2EC1E2A1F2C3D4E5F60718293A4B5C6D7E8F9012345678901234567890ABCDE"
from nano_settlement_verify.five_fields import _address_of_key as _key_address  # noqa: E402

# A real address: the account whose public key is send_block()'s `link`, so the
# payee a reply names is the payee its hashed contents pay.
_PAYEE_KEY = bytes.fromhex("AB" * 32)
PAYEE = _key_address(_PAYEE_KEY)
# balance_corroborated checks the address before any call, so it needs a real one.
HOLDER = "nano_3pmhddz8g4gxhcqwxw68paibs89wb1o7bqgc6twyfkz1a37puf88pa9stsp8"
ONE_XNO = 10**30


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to open a socket")

    monkeypatch.setattr(nano_settlement_verify.urllib.request, "urlopen", refuse)


# The block before each send a fixture builds, by hash, as every endpoint serves
# it when asked: `verify_corroborated` derives a send's amount from the hashed
# balance of the block before it less the send's own, so each send's `previous`
# must be a block whose complete contents hash to it.
PREVIOUS = {}


def _previous_of(account, balance_raw, seed="11" * 32):
    """Register the state block before a send, leaving `account` with `balance_raw`; its hash.

    `seed` is that block's own `previous`, so two seeds give two different
    blocks (and so two different sends after them).
    """
    from nano_settlement_verify.five_fields import block_hash_of

    contents = {
        "type": "state",
        "account": account,
        "previous": seed,
        "representative": account,
        "balance": str(balance_raw),
        "link": "00" * 32,
    }
    hashed = block_hash_of(contents)
    PREVIOUS[hashed] = {"confirmed": "true", "subtype": "change", "contents": contents}
    return hashed


def _legacy_previous_of(balance_raw, seed="11" * 32):
    """Register the legacy send before a legacy send, leaving `balance_raw`; its hash."""
    from nano_settlement_verify.five_fields import _address_of_key, block_hash_of

    contents = {
        "type": "send",
        "previous": seed,
        "destination": _address_of_key(bytes.fromhex("EE" * 32)),
        "balance": format(balance_raw, "032X"),
    }
    hashed = block_hash_of(contents)
    PREVIOUS[hashed] = {"confirmed": "true", "contents": contents}
    return hashed


def _send_contents(payee=PAYEE):
    """Complete state-block contents, so the block hash can be recomputed from them.

    The hash covers `link` (PAYEE's key), not `link_as_account`, so `payee`
    changes what the node says the block pays without changing which block it
    is. Any `payee` but PAYEE is a reply contradicting its own hashed contents:
    it is refused as a `Mismatch` (it names another payee) before the hash is
    read.
    """
    from nano_settlement_verify.five_fields import _address_of_key

    sender = _address_of_key(bytes(range(1, 33)))
    return {
        "type": "state",
        "account": sender,
        "previous": _previous_of(sender, 6 * ONE_XNO),
        "representative": sender,
        "balance": str(5 * ONE_XNO),
        "link": _PAYEE_KEY.hex().upper(),
        "link_as_account": payee,
    }


def send_block(amount=ONE_XNO, payee=PAYEE, height=7, confirmed="true"):
    """A node's block_info reply for a confirmed send of `amount` to `payee`.

    Its contents are complete and hash to HASH, as a real node's json_block does.
    """
    return {
        "amount": str(amount),
        "height": str(height),
        "confirmed": confirmed,
        "subtype": "send",
        "contents": _send_contents(payee),
    }


from nano_settlement_verify.five_fields import block_hash_of as _block_hash_of  # noqa: E402

# The block every send_block() reply describes.
HASH = _block_hash_of(_send_contents())


def nodes(monkeypatch, replies):
    """Wire each endpoint to a reply, a callable, or an exception to raise.

    `replies` maps an endpoint URL to what it does when asked. Anything not in
    the map is an endpoint the test did not expect to be called at all, and
    calling it fails the test - which is how "stops asking once it has agreement"
    is proved rather than asserted.

    `called` lists the requests for the block asked about. The request an
    answer leads to for the block before it (a hash in PREVIOUS, the amount's
    binding) is answered from PREVIOUS, by an endpoint already wired, and is
    not listed.
    """
    called = []

    def post_json(rpc_url, payload):
        if rpc_url in replies and payload.get("hash") in PREVIOUS:
            return PREVIOUS[payload["hash"]]
        called.append(rpc_url)
        if rpc_url not in replies:
            raise AssertionError(f"unexpected call to {rpc_url}")
        reply = replies[rpc_url]
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            return reply(payload)
        return reply

    monkeypatch.setattr(nano_settlement_verify, "post_json", post_json)
    return called


# --- the endpoint list itself -------------------------------------------------


def test_one_endpoint_written_twice_is_one_witness_and_is_refused():
    """The whole point is a second opinion; a repeated URL is the same opinion."""
    with pytest.raises(ValueError, match="1 distinct endpoint"):
        distinct_endpoints([A, A], agree=2)


def test_a_trailing_slash_and_a_capital_do_not_make_a_second_witness():
    with pytest.raises(ValueError, match="1 distinct endpoint"):
        distinct_endpoints([A + "/", A.upper()], agree=2)


def test_distinct_endpoints_keeps_the_order_it_was_given():
    assert distinct_endpoints([B, A, C], agree=2) == (B, A, C)


def test_agree_of_one_is_refused_because_that_is_just_verify():
    with pytest.raises(ValueError, match="at least 2"):
        distinct_endpoints([A, B], agree=1)


def test_a_bare_url_string_is_not_a_list_of_endpoints():
    """"http://a" iterated character by character would be eleven "endpoints"."""
    with pytest.raises(TypeError, match="not one URL string"):
        distinct_endpoints(A, agree=2)


def test_fewer_endpoints_than_the_agreement_asks_for_is_refused_before_any_call():
    with pytest.raises(ValueError, match="2 distinct endpoint"):
        distinct_endpoints([A, B], agree=3)


# --- agreement ----------------------------------------------------------------


def test_two_nodes_reporting_the_same_send_settle_it(monkeypatch):
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert isinstance(out, Corroboration)
    assert out.receipt.settled is True
    assert out.receipt.amount_raw == ONE_XNO
    assert out.agreed == (A, B)
    assert out.failed == ()


def test_it_stops_asking_once_it_has_agreement(monkeypatch):
    """C is not in the map, so calling it fails the test."""
    called = nodes(monkeypatch, {A: send_block(), B: send_block()})
    verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C])
    assert called == [A, B]


def test_one_node_alone_does_not_settle_it(monkeypatch):
    """A says confirmed, B has not seen the block. That is not agreement."""
    nodes(monkeypatch, {A: send_block(), B: {"error": "Block not found"}})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert out.receipt.settled is False
    assert out.agreed == ()
    assert out.answered == (A, B)


def test_two_nodes_that_both_say_not_yet_confirmed_are_an_honest_not_yet(monkeypatch):
    nodes(monkeypatch, {A: send_block(confirmed="false"), B: send_block(confirmed="false")})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert out.receipt.settled is False
    assert out.answered == (A, B)
    assert out.failed == ()


def test_three_endpoints_can_be_asked_to_agree(monkeypatch):
    nodes(monkeypatch, {A: send_block(), B: send_block(), C: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], agree=3)
    assert out.receipt.settled is True
    assert out.agreed == (A, B, C)


# --- refusing ------------------------------------------------------------------


def test_two_nodes_that_confirm_different_heights_for_one_hash_disagree(monkeypatch):
    """A block's contents are fixed by its hash. One of these endpoints is lying."""
    nodes(monkeypatch, {A: send_block(height=7), B: send_block(height=9)})
    with pytest.raises(Disagreement) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert set(caught.value.answers) == {A, B}


def test_a_disagreement_keeps_both_nodes_observations_not_just_the_refusal(monkeypatch):
    """A dispute record needs what each node said, in full, and nothing served."""
    nodes(monkeypatch, {A: send_block(height=7), B: send_block(height=9)})
    with pytest.raises(Disagreement) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    error = caught.value
    assert error.observations[A].height == 7 and error.observations[B].height == 9
    assert error.observations[A].settled and error.observations[B].settled
    assert error.observations[A].amount_raw == ONE_XNO
    assert error.observations[A].account == PAYEE
    record = json.loads(json.dumps(error.record()))
    assert record["verdict"] == "disagreement"
    assert record["served"] is None
    assert [o["rpc_url"] for o in record["observations"]] == [A, B]
    assert [o["payload"]["height"] for o in record["observations"]] == [7, 9]
    assert record["observations"][0]["payload"]["amount_raw"] == ONE_XNO
    assert record["observations"][0]["answer"] == error.answers[A]


def test_a_disagreement_message_and_answers_are_unchanged(monkeypatch):
    nodes(monkeypatch, {A: send_block(height=7), B: send_block(height=9)})
    with pytest.raises(Disagreement) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    a7 = str(("settled", ONE_XNO, 7, PAYEE))
    b9 = str(("settled", ONE_XNO, 9, PAYEE))
    assert caught.value.answers == {A: a7, B: b9}
    assert str(caught.value) == f"endpoints disagree: {A}: {a7}; {B}: {b9}"
    assert Disagreement({A: "x"}).observations == {}


def test_a_disagreement_after_two_agreeing_nodes_keeps_every_node_with_its_own_receipt(
    monkeypatch,
):
    """With agree=3, A and B agree and C contradicts: all three are on record.

    Each receipt is told apart by `seen_at`, which is not part of the answer
    compared, so the record shows whose receipt is attributed to whom.
    """
    heights = {A: 7, B: 7, C: 9}

    def verify(block_hash, expect_raw, account, rpc_url):
        return nano_settlement_verify.Receipt(
            settled=True,
            amount_raw=expect_raw,
            height=heights[rpc_url],
            account=account,
            seen_at={A: 1, B: 2, C: 3}[rpc_url],
        )

    monkeypatch.setattr(nano_settlement_verify, "verify", verify)
    with pytest.raises(Disagreement) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], agree=3)
    error = caught.value
    assert list(error.observations) == [A, B, C]
    assert {url: r.seen_at for url, r in error.observations.items()} == {A: 1, B: 2, C: 3}
    assert list(error.observed_answers) == [A, B, C]
    assert error.observed_answers[A] == error.observed_answers[B] != error.observed_answers[C]
    record = json.loads(json.dumps(error.record(), allow_nan=False))
    assert [o["rpc_url"] for o in record["observations"]] == [A, B, C]
    assert [o["payload"]["height"] for o in record["observations"]] == [7, 7, 9]
    assert all(o["answer"] is not None for o in record["observations"])
    assert record["served"] is None


def test_a_balance_disagreement_after_two_agreeing_nodes_keeps_every_node(monkeypatch):
    nodes(monkeypatch, {A: info(ONE_XNO, 5), B: info(ONE_XNO, 5), C: info(ONE_XNO - 1, 5)})
    with pytest.raises(Disagreement) as caught:
        balance_corroborated(HOLDER, [A, B, C], agree=3)
    assert caught.value.observations == {A: (ONE_XNO, 5), B: (ONE_XNO, 5), C: (ONE_XNO - 1, 5)}


def test_a_disagreement_record_is_always_json_even_for_types_json_does_not_know():
    """record() feeds a dispute log; it must never raise in json.dumps."""

    class Opaque:
        def __repr__(self):
            return "Opaque()"

    class BadRepr:
        def __repr__(self):
            raise RuntimeError("no")

    from decimal import Decimal

    error = Disagreement(
        {A: "x", B: "y"},
        observations={
            A: {"blob": b"\x00\xff", "d": Decimal("1.5"), "o": Opaque(), 3: BadRepr()},
            B: (float("nan"), float("inf"), {Opaque()}, 10**60, None, True),
        },
    )
    text = json.dumps(error.record(), allow_nan=False)
    record = json.loads(text)
    a, b = (o["payload"] for o in record["observations"])
    assert a == [
        ["blob", repr(b"\x00\xff")],
        ["d", "Decimal('1.5')"],
        ["o", "Opaque()"],
        [3, "<unrepresentable BadRepr>"],
    ]
    assert b == ["nan", "inf", ["Opaque()"], 10**60, None, True]
    assert isinstance(b[3], int)
    looped = []
    looped.append(looped)
    json.dumps(Disagreement({A: "x"}, observations={A: looped}).record(), allow_nan=False)


def _three_receipts(monkeypatch, heights):
    def verify(block_hash, expect_raw, account, rpc_url):
        return nano_settlement_verify.Receipt(
            settled=True, amount_raw=expect_raw, height=heights[rpc_url], account=account
        )

    monkeypatch.setattr(nano_settlement_verify, "verify", verify)


def test_with_agree_3_a_disagreement_keeps_the_answers_and_message_it_always_had(monkeypatch):
    """`answers` and the message name the first settled endpoint and the contradictor.

    Callers written before observations existed read exactly two entries; the
    agreeing B is recorded only in the new, additive attributes.
    """
    _three_receipts(monkeypatch, {A: 7, B: 7, C: 9})
    with pytest.raises(Disagreement) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], agree=3)
    a7 = str(("settled", ONE_XNO, 7, PAYEE))
    c9 = str(("settled", ONE_XNO, 9, PAYEE))
    assert caught.value.answers == {A: a7, C: c9}
    assert str(caught.value) == f"endpoints disagree: {A}: {a7}; {C}: {c9}"
    assert list(caught.value.observations) == [A, B, C]
    assert caught.value.observed_answers == {A: a7, B: a7, C: c9}
    record = caught.value.record()
    assert [(o["rpc_url"], o["answer"]) for o in record["observations"]] == [
        (A, a7), (B, a7), (C, c9)
    ]


def test_with_agree_3_a_balance_disagreement_keeps_the_answers_it_always_had(monkeypatch):
    nodes(monkeypatch, {A: info(ONE_XNO, 5), B: info(ONE_XNO, 5), C: info(ONE_XNO - 1, 5)})
    with pytest.raises(Disagreement) as caught:
        balance_corroborated(HOLDER, [A, B, C], agree=3)
    assert caught.value.answers == {A: str((ONE_XNO, 5)), C: str((ONE_XNO - 1, 5))}
    assert str(caught.value) == (
        f"endpoints disagree: {A}: {(ONE_XNO, 5)}; {C}: {(ONE_XNO - 1, 5)}"
    )


def test_a_disagreement_record_never_raises_on_caller_built_observations():
    """Hostile or odd values are written, not raised: record() feeds a dispute log."""

    class Hostile:
        def __getattr__(self, name):
            raise RuntimeError("no attribute for you")

    deep = []
    node = deep
    for _ in range(5000):
        node.append([])
        node = node[0]
    error = Disagreement(
        {b"raw-url": "x", A: "y"},
        observations={A: Hostile(), B: deep},
    )
    record = json.loads(json.dumps(error.record(), allow_nan=False))
    by_url = {o["rpc_url"]: o for o in record["observations"]}
    assert set(by_url) == {A, B, repr(b"raw-url")}
    assert by_url[A]["payload"].startswith("<") and "Hostile" in by_url[A]["payload"]
    assert by_url[repr(b"raw-url")]["answer"] == "x"
    assert record["served"] is None


def test_a_disagreement_built_from_non_mappings_is_a_type_error():
    """The one refusal is structural, a TypeError, before anything is recorded."""
    with pytest.raises(TypeError, match="observations must be a mapping"):
        Disagreement({A: "x"}, observations=[1, 2])
    with pytest.raises(TypeError, match="answers must be a mapping"):
        Disagreement([(A, "x")])
    error = Disagreement({A: "x"})
    error.observations = "not a mapping"
    with pytest.raises(TypeError, match="observations must be a mapping"):
        error.record()


def test_a_disagreement_record_keeps_seen_at_and_the_callers_keys():
    receipt = nano_settlement_verify.Receipt(
        settled=True, amount_raw=ONE_XNO, height=7, account=PAYEE, seen_at=1700000000
    )
    error = Disagreement(
        {A: "x", B: "y"},
        observations={A: receipt, B: {1: "int key", "1": "str key", "k": "v"}},
    )
    a, b = (o["payload"] for o in json.loads(json.dumps(error.record()))["observations"])
    assert a["seen_at"] == 1700000000 and a["not_after"] is None
    assert a["amount_raw"] == ONE_XNO and a["height"] == 7 and a["account"] == PAYEE
    assert b == [[1, "int key"], ["1", "str key"], ["k", "v"]]
    plain = Disagreement({A: "x"}, observations={A: {"Rpc-Url": 1, "seen_at": 2}}).record()
    assert plain["observations"][0]["payload"] == {"Rpc-Url": 1, "seen_at": 2}


def test_a_disagreement_is_not_resolved_by_a_third_vote(monkeypatch):
    """Two against one is still two nodes that cannot both be right."""
    nodes(monkeypatch, {A: send_block(height=7), B: send_block(height=9), C: send_block(height=9)})
    with pytest.raises(Disagreement):
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], agree=2)


def test_one_node_saying_it_paid_someone_else_refuses_at_once(monkeypatch):
    """B is never asked: a confirmed block cannot be un-confirmed by another node."""
    called = nodes(monkeypatch, {A: send_block(payee="nano_1stranger")})
    with pytest.raises(Mismatch):
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert called == [A]


def test_one_node_reporting_a_short_amount_refuses_at_once(monkeypatch):
    nodes(monkeypatch, {A: send_block(amount=ONE_XNO - 1)})
    with pytest.raises(Mismatch) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert caught.value.got == ONE_XNO - 1


def test_a_receive_block_is_refused_however_many_nodes_confirm_it(monkeypatch):
    reply = send_block()
    reply["subtype"] = "receive"
    nodes(monkeypatch, {A: reply})
    with pytest.raises(Mismatch) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert caught.value.expected == "send"


def test_a_float_expectation_is_refused_before_a_single_endpoint_is_called(monkeypatch):
    called = nodes(monkeypatch, {})
    with pytest.raises(TypeError, match="must be an int of raw"):
        verify_corroborated(HASH, 1e30, PAYEE, [A, B])
    assert called == []


# --- silence is not a no --------------------------------------------------------


def test_every_endpoint_unreachable_is_not_checked_rather_than_not_paid(monkeypatch):
    """The costly confusion: refusing a call the buyer already paid for."""
    nodes(monkeypatch, {A: OSError("connection refused"), B: OSError("timed out")})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert caught.value.answered == 0
    assert set(caught.value.failures) == {A, B}


def test_one_endpoint_down_and_one_confirming_is_not_corroborated(monkeypatch):
    """Not an unsettled receipt: one witness short is "could not look", not "not yet"."""
    nodes(monkeypatch, {A: OSError("refused"), B: send_block()})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert caught.value.answered == 1
    assert caught.value.agree == 2


def test_a_proxys_html_error_page_counts_as_silence_not_as_an_answer(monkeypatch):
    """json.JSONDecodeError is a ValueError; it means the endpoint told us nothing."""
    nodes(
        monkeypatch,
        {A: json.JSONDecodeError("Expecting value", "<html>503</html>", 0), B: send_block()},
    )
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert "JSONDecodeError" in caught.value.failures[A]


def test_json_that_is_not_a_node_reply_counts_as_silence(monkeypatch):
    """`verify` raises NotANodeReply on a reply with neither `error` nor `confirmed`.

    That is deliberate there - it must not read as settled or as unsettled - and
    here it means the same as a closed socket: this endpoint told us nothing.
    `NotANodeReply` is a ValueError, so `_UNREADABLE` catches it exactly as it
    caught the bare KeyError this used to raise; what changed is only that a
    seller calling `verify` on its own can now catch it too.
    """
    nodes(monkeypatch, {A: {"status": "ok"}, B: send_block()})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert "NotANodeReply" in caught.value.failures[A]


def test_a_reply_that_is_not_a_json_object_counts_as_failed_not_answered(monkeypatch):
    """A proxy answering `"error"` is silence, not a node saying "not seen".

    It used to reach `verify` as NotFound and count as an answer, so with A
    confirming the pair came back as an unsettled Corroboration. Now `verify`
    raises NotANodeReply, B is a failed endpoint, and one witness is short.
    """
    nodes(monkeypatch, {A: send_block(), B: "error"})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], agree=2)
    assert caught.value.answered == 1
    assert list(caught.value.failures) == [B]
    assert "NotANodeReply" in caught.value.failures[B]


def test_a_dead_endpoint_does_not_stop_two_live_ones_agreeing(monkeypatch):
    nodes(monkeypatch, {A: OSError("refused"), B: send_block(), C: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C])
    assert out.receipt.settled is True
    assert out.agreed == (B, C)
    assert out.failed == (A,)


def test_an_endpoint_is_not_retried(monkeypatch):
    called = nodes(monkeypatch, {A: OSError("refused"), B: send_block(), C: send_block()})
    verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C])
    assert called.count(A) == 1


# --- the record ------------------------------------------------------------------


def test_the_json_record_carries_raw_as_an_integer_and_names_the_witnesses(monkeypatch):
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    text = out.to_json()
    assert f'"amount_raw": {ONE_XNO}' in text  # unquoted: a float would have truncated it
    assert json.loads(text)["agreed"] == [A, B]
    assert json.loads(text)["amount_raw"] == ONE_XNO


# --- failover, which is not corroboration -------------------------------------------


def test_failover_returns_the_first_endpoint_that_answers(monkeypatch):
    nodes(monkeypatch, {A: OSError("refused"), B: {"representative": "nano_1rep"}})
    reply, rpc_url = post_json_failover([A, B], {"action": "account_info"})
    assert reply == {"representative": "nano_1rep"}
    assert rpc_url == B


def test_failover_does_not_ask_a_second_endpoint_once_one_answered(monkeypatch):
    called = nodes(monkeypatch, {A: {"ok": True}})
    post_json_failover([A, B], {"action": "version"})
    assert called == [A]


def test_failover_with_every_endpoint_dead_says_nothing_was_read(monkeypatch):
    nodes(monkeypatch, {A: OSError("refused"), B: OSError("refused")})
    with pytest.raises(NotCorroborated):
        post_json_failover([A, B], {"action": "version"})


def test_failover_refuses_a_bare_url_string(monkeypatch):
    with pytest.raises(TypeError, match="not one URL string"):
        post_json_failover(A, {"action": "version"})


# --- balances ------------------------------------------------------------------------


def info(balance, receivable=0):
    return {"confirmed_balance": str(balance), "confirmed_receivable": str(receivable)}


def test_two_nodes_agreeing_on_a_confirmed_balance(monkeypatch):
    nodes(monkeypatch, {A: info(ONE_XNO, 5), B: info(ONE_XNO, 5)})
    assert balance_corroborated(HOLDER, [A, B]) == (ONE_XNO, 5)


def test_a_balance_comes_back_as_integers_of_raw_not_as_strings(monkeypatch):
    nodes(monkeypatch, {A: info(ONE_XNO), B: info(ONE_XNO)})
    balance, receivable = balance_corroborated(HOLDER, [A, B])
    assert isinstance(balance, int) and isinstance(receivable, int)
    assert balance == ONE_XNO  # not 1e30, which is 19884624838656 raw short


def test_two_nodes_reporting_different_confirmed_balances_disagree(monkeypatch):
    nodes(monkeypatch, {A: info(ONE_XNO), B: info(ONE_XNO - 1)})
    with pytest.raises(Disagreement):
        balance_corroborated(HOLDER, [A, B])


def test_a_balance_disagreement_keeps_both_figures(monkeypatch):
    nodes(monkeypatch, {A: info(ONE_XNO, 5), B: info(ONE_XNO - 1, 5)})
    with pytest.raises(Disagreement) as caught:
        balance_corroborated(HOLDER, [A, B])
    assert caught.value.observations == {A: (ONE_XNO, 5), B: (ONE_XNO - 1, 5)}
    record = json.loads(json.dumps(caught.value.record()))
    assert record["served"] is None
    assert [o["payload"] for o in record["observations"]] == [[ONE_XNO, 5], [ONE_XNO - 1, 5]]


def test_an_account_neither_node_has_seen_opened_is_a_balance_of_nothing(monkeypatch):
    nodes(monkeypatch, {A: {"error": "Account not found"}, B: {"error": "Account not found"}})
    assert balance_corroborated(HOLDER, [A, B]) == (0, 0)


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param("error", id="the bare string 'error'"),
        pytest.param("no error here", id="a status page mentioning the word error"),
        pytest.param("rate limit error: slow down", id="a rate-limit envelope"),
        pytest.param(["error"], id="a JSON array containing 'error'"),
        pytest.param(7, id="a bare number"),
        pytest.param("maintenance", id="a maintenance page"),
    ],
)
def test_a_reply_that_is_not_a_json_object_counts_as_failed_not_as_a_zero_balance(
    monkeypatch, reply
):
    """README.md: "An endpoint whose reply is not a JSON object (a proxy's
    `"error"`, a bare number) is silence too: it counts as failed, not as
    answered."

    `verify` was given this refusal by #27; this function reads a reply
    directly and was not. `"error" in reply` on a string is a SUBSTRING test,
    so every proxy body carrying the word took the unopened-account branch and
    counted as an endpoint reporting a confirmed balance of nothing. Two of
    them corroborated a balance of nothing for an account that may hold a
    fortune - the worst possible direction for a seller deciding whether a
    buyer can pay.
    """
    nodes(monkeypatch, {A: reply, B: reply})
    with pytest.raises(NotCorroborated):
        balance_corroborated(HOLDER, [A, B])


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(1e30, id="a JSON float that cannot represent 10**30"),
        pytest.param(True, id="the JSON true"),
        pytest.param(float("inf"), id="an infinite JSON number"),
        pytest.param(float("nan"), id="a NaN JSON number"),
    ],
)
def test_a_balance_that_is_a_json_number_is_refused_not_rounded(monkeypatch, value):
    """A node sends raw as a decimal string. `int(1e30)` is
    1000000000000000019884624838656 - 19884624838656 raw ABOVE one XNO, because
    no float represents 10**30 - and a balance read too high says an account
    can cover a price it cannot. `int(True)` is 1.

    The infinite case is also a crash: `int(float("inf"))` raises
    OverflowError, which is NOT a ValueError and so is not in `_UNREADABLE`.
    On main it escaped the `(OSError, ValueError)` family README.md tells a
    caller to catch, out of a function whose whole contract is to raise
    `NotCorroborated` or `Disagreement`.
    """
    reply = {"confirmed_balance": value, "confirmed_receivable": "0"}
    nodes(monkeypatch, {A: reply, B: reply})
    with pytest.raises(NotCorroborated):
        balance_corroborated(HOLDER, [A, B])


def test_a_receivable_that_is_a_json_number_is_refused_too(monkeypatch):
    """Both figures are money; the receivable gets the same rule."""
    reply = {"confirmed_balance": str(ONE_XNO), "confirmed_receivable": 1e30}
    nodes(monkeypatch, {A: reply, B: reply})
    with pytest.raises(NotCorroborated):
        balance_corroborated(HOLDER, [A, B])


def test_an_error_envelope_from_a_real_node_is_still_a_balance_of_nothing(monkeypatch):
    """The guard above must not take the unopened-account branch away: a node's
    own `{"error": ...}` object is still two nodes agreeing on nothing."""
    nodes(monkeypatch, {A: {"error": "Account not found"}, B: {"error": "Account not found"}})
    assert balance_corroborated(HOLDER, [A, B]) == (0, 0)


def test_a_balance_one_endpoint_short_is_not_corroborated(monkeypatch):
    nodes(monkeypatch, {A: OSError("refused"), B: info(ONE_XNO)})
    with pytest.raises(NotCorroborated):
        balance_corroborated(HOLDER, [A, B])


def test_the_default_agreement_is_two(monkeypatch):
    assert AGREE_DEFAULT == 2


def test_a_node_that_ignores_include_confirmed_has_not_answered(monkeypatch):
    """Its `balance` is the UNCONFIRMED figure - the one that must not be trusted.

    Reading it anyway would let two endpoints "agree" on a number neither was
    asked for, which is worse than no answer at all.
    """
    nodes(monkeypatch, {A: {"balance": str(ONE_XNO)}, B: info(ONE_XNO)})
    with pytest.raises(NotCorroborated) as caught:
        balance_corroborated(HOLDER, [A, B])
    assert "KeyError" in caught.value.failures[A]


def test_an_account_not_found_reply_is_zero_even_though_it_carries_a_balance(monkeypatch):
    """A real node answers `{"error": "Account not found", "balance": "0"}`."""
    not_found = {"error": "Account not found", "balance": "0"}
    nodes(monkeypatch, {A: not_found, B: not_found})
    assert balance_corroborated(HOLDER, [A, B]) == (0, 0)


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param({"error": "Rate limit exceeded"}, id="a rate-limit object"),
        pytest.param({"error": "Invalid API key"}, id="an API-key refusal"),
        pytest.param({"error": "Unable to parse JSON"}, id="a node refusing the request"),
        pytest.param({"error": None, "confirmed_balance": "5", "confirmed_receivable": "0"},
                     id="error null alongside figures"),
        pytest.param({"error": ""}, id="an empty error"),
    ],
)
def test_an_error_other_than_account_not_found_counts_as_failed_not_as_zero(
    monkeypatch, reply
):
    """Only "Account not found" is a balance of nothing; `nano_claim._opened`
    reads it the same way. Any other `error` is an endpoint that did not answer
    the question: two rate-limited endpoints corroborated a balance of nothing
    for an account that may hold a fortune. An `error` key of null next to
    figures is not a node's account_info reply either, so it is not read."""
    nodes(monkeypatch, {A: reply, B: reply})
    with pytest.raises(NotCorroborated) as caught:
        balance_corroborated(HOLDER, [A, B])
    assert "NotANodeReply" in caught.value.failures[A]


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("-5", id="a negative string"),
        pytest.param(-5, id="a negative integer"),
        pytest.param("1_000", id="underscores"),
        pytest.param(" 7 ", id="surrounding whitespace"),
        pytest.param("+9", id="a plus sign"),
        pytest.param("٣", id="an Arabic-Indic digit"),
        pytest.param("", id="an empty string"),
        pytest.param(None, id="null"),
        pytest.param([], id="a list"),
    ],
)
def test_a_balance_that_is_not_a_digit_string_is_refused(monkeypatch, value):
    """`int()` reads all of these; a node sends none of them. This is the rule
    `nano_payers._int_field` aims at for a history row's amount, made
    ASCII-only: `_int_field` uses `isdigit()` alone, so it would pass the
    Arabic-Indic digit that a balance here refuses."""
    reply = {"confirmed_balance": value, "confirmed_receivable": "0"}
    nodes(monkeypatch, {A: reply, B: reply})
    with pytest.raises(NotCorroborated) as caught:
        balance_corroborated(HOLDER, [A, B])
    assert "NotANodeReply" in caught.value.failures[A]


def test_a_balance_sent_as_a_json_integer_is_still_read(monkeypatch):
    reply = {"confirmed_balance": ONE_XNO, "confirmed_receivable": 0}
    nodes(monkeypatch, {A: reply, B: reply})
    assert balance_corroborated(HOLDER, [A, B]) == (ONE_XNO, 0)


@pytest.mark.parametrize(
    "account",
    [
        pytest.param("nano_1payee", id="truncated"),
        pytest.param(HOLDER[:-1] + ("9" if HOLDER[-1] != "9" else "8"), id="a bad checksum"),
        pytest.param("bc1qexample", id="no nano prefix"),
        pytest.param("", id="empty"),
        pytest.param(None, id="not a string"),
    ],
)
def test_a_malformed_address_is_the_callers_error_and_no_node_is_asked(
    monkeypatch, account
):
    """A node answers a mistyped address with "Bad account number". Counted as
    a failed endpoint that would be NotCorroborated, which says "ask again" -
    forever, for an address that cannot exist. It is a ValueError instead."""
    bad = {"error": "Bad account number"}
    called = nodes(monkeypatch, {A: bad, B: bad})
    with pytest.raises(ValueError, match="not a Nano address") as caught:
        balance_corroborated(account, [A, B])
    assert not isinstance(caught.value, NotCorroborated)
    assert called == []


def test_a_valid_unopened_address_still_reads_as_nothing(monkeypatch):
    called = nodes(
        monkeypatch,
        {A: {"error": "Account not found"}, B: {"error": "Account not found"}},
    )
    assert balance_corroborated(HOLDER, [A, B]) == (0, 0)
    assert called == [A, B]


# --- one broken proxy must not override a node that read the ledger -----------


def test_a_proxy_that_ignores_json_block_is_skipped_not_believed(monkeypatch):
    """`verify_corroborated` raises on the first `mismatch` it hears, because a
    confirmed block's contents are fixed and no later endpoint can overturn
    them. That reasoning holds for an endpoint that READ the block. An endpoint
    whose `contents` came back as an opaque string read nothing, so its
    "mismatch" was manufactured - and raising on it refused a good payment and
    left the honest endpoints after it unasked.
    """
    good = send_block()
    proxy = {**good, "contents": json.dumps(good["contents"])}
    called = nodes(monkeypatch, {A: proxy, B: good, C: good})

    result = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], agree=2)

    assert result.receipt.settled is True
    assert result.agreed == (B, C)
    assert A in result.failed
    assert called == [A, B, C], "the proxy was asked, skipped, and the others still answered"


def test_an_endpoint_that_really_reports_another_payee_still_refuses(monkeypatch):
    """The control: a readable mismatch is still immediate and still terminal."""
    nodes(monkeypatch, {A: send_block(payee="nano_1someoneelse"), B: send_block()})

    with pytest.raises(Mismatch):
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], agree=2)


def test_every_endpoint_unreadable_is_not_corroborated_not_a_mismatch(monkeypatch):
    """"Nobody could tell us" keeps its own name even when every node is a proxy."""
    good = send_block()
    proxy = {**good, "contents": json.dumps(good["contents"])}
    nodes(monkeypatch, {A: proxy, B: proxy})

    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], agree=2)

    assert caught.value.answered == 0


# --- which node said which, and when ---------------------------------------------


def ticking_clock(*moments):
    """A clock for `verify_corroborated(clock=...)`: one fixed UTC moment per read.

    The clock is read twice per node asked (before the request, and once it
    returns); each moment is given for both, so a node's `attempted_at`,
    `read_at` and `returned_at` are the same moment here.
    """
    from datetime import datetime, timezone

    queue = [datetime(2026, 11, 9, 12, 0, s, tzinfo=timezone.utc) for s in moments for _ in (0, 1)]
    return lambda: queue.pop(0)


def test_an_unsettled_receipt_keeps_not_seen_apart_from_unconfirmed(monkeypatch):
    """A has no such block, B has it but not confirmed. Both leave the receipt
    unsettled, but they are different facts, and the record names who said which
    and when rather than folding them into one "not settled"."""
    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=ticking_clock(1, 2))
    assert out.receipt.settled is False
    assert [(o.rpc_url, o.state, o.read_at) for o in out.observations] == [
        (A, "not-seen", "2026-11-09T12:00:01.000Z"),
        (B, "unconfirmed", "2026-11-09T12:00:02.000Z"),
    ]


def test_an_unreadable_node_is_listed_beside_the_two_that_settle(monkeypatch):
    nodes(monkeypatch, {A: OSError("timed out"), B: send_block(), C: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], clock=ticking_clock(1, 2, 3))
    assert out.receipt.settled is True
    assert out.agreed == (B, C)
    assert [(o.rpc_url, o.state) for o in out.observations] == [
        (A, "unreadable"), (B, "confirmed"), (C, "confirmed"),
    ]
    assert "timed out" in out.observations[0].detail
    assert out.observations[0].read_at == "2026-11-09T12:00:01.000Z"


def test_the_json_record_carries_each_node_its_state_and_read_time(monkeypatch):
    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=ticking_clock(1, 2))
    record = json.loads(out.to_json())
    assert record["settled"] is False
    assert record["observations"] == [o.to_dict() for o in out.observations]
    assert record["observations"][0] == {
        "ask_index": 0, "rpc_url": A, "state": "not-seen", "read_at": "2026-11-09T12:00:01.000Z",
        "attempted_at": "2026-11-09T12:00:01.000Z", "returned_at": "2026-11-09T12:00:01.000Z", "detail": "",
    }
    assert record["observations"][1]["state"] == "unconfirmed"


def test_not_corroborated_names_the_node_that_answered_and_the_one_that_did_not(monkeypatch):
    nodes(monkeypatch, {A: OSError("refused"), B: send_block()})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=ticking_clock(1, 2))
    assert [(o.rpc_url, o.state) for o in caught.value.observations] == [
        (A, "unreadable"), (B, "confirmed"),
    ]


def test_read_at_without_a_clock_is_utc_iso_8601(monkeypatch):
    from datetime import datetime

    nodes(monkeypatch, {A: send_block(confirmed="false"), B: send_block(confirmed="false")})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    for seen in out.observations:
        assert seen.read_at.endswith("Z")
        assert datetime.fromisoformat(seen.read_at.replace("Z", "+00:00")).utcoffset().total_seconds() == 0


# --- the state vocabulary is pinned in the record itself ------------------------------


def test_the_json_record_pins_the_node_state_vocabulary_and_its_schema(monkeypatch):
    """A stored receipt must say what its states mean without the code beside it:
    above all that "not-seen" is an answer and "unreadable" is the lack of one."""
    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    record = json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).to_json())
    assert record["schema"] == nano_quorum.RECEIPT_SCHEMA
    assert record["node_states"] == nano_quorum.NODE_STATES
    assert list(record["node_states"]) == [
        "confirmed", "unconfirmed", "not-seen", "unreadable", "mismatch", "not-asked",
    ]
    assert "answered" in record["node_states"]["not-seen"]
    assert "no answer" in record["node_states"]["unreadable"]
    assert record["node_states"]["not-seen"] != record["node_states"]["unreadable"]


def test_the_json_record_carries_the_hash_of_its_node_state_table(monkeypatch):
    """The record pins its own vocabulary by hash, and a stranger can recompute
    it from the record alone with the documented canonical form."""
    import hashlib

    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    text = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).to_json()
    record = json.loads(text)
    canonical = json.dumps(
        record["node_states"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    assert record["node_states_sha256"] == hashlib.sha256(canonical).hexdigest()
    assert record["node_states_sha256"] == nano_quorum.NODE_STATES_SHA256
    assert nano_quorum.node_states_sha256(record["node_states"]) == record["node_states_sha256"]
    assert nano_quorum.verify_receipt_vocabulary(text) is True
    assert nano_quorum.verify_receipt_vocabulary(record) is True


def test_editing_one_meaning_in_a_stored_record_is_detected(monkeypatch):
    """Rewording a single state in a stored record, with or without re-hashing
    it, no longer matches the vocabulary the schema string names."""
    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    record = json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).to_json())

    edited = json.loads(json.dumps(record))
    edited["node_states"]["not-seen"] = "the node gave no answer"
    assert nano_quorum.verify_receipt_vocabulary(edited) is False

    rehashed = json.loads(json.dumps(edited))
    rehashed["node_states_sha256"] = nano_quorum.node_states_sha256(rehashed["node_states"])
    assert nano_quorum.verify_receipt_vocabulary(rehashed) is False

    missing = json.loads(json.dumps(record))
    del missing["node_states_sha256"]
    assert nano_quorum.verify_receipt_vocabulary(missing) is False

    other_schema = json.loads(json.dumps(record))
    other_schema["schema"] = "nano_quorum.corroboration/1"
    assert nano_quorum.verify_receipt_vocabulary(other_schema) is False


def test_a_vocabulary_that_disagrees_with_the_pinned_hash_is_refused():
    """Changing NODE_STATES without bumping the schema must fail loudly, and the
    pinned constant is the hash of the shipped table."""
    assert nano_quorum.node_states_sha256(nano_quorum.NODE_STATES) == nano_quorum.NODE_STATES_SHA256
    nano_quorum._check_vocabulary_pin(nano_quorum.NODE_STATES, nano_quorum.NODE_STATES_SHA256)
    changed = dict(nano_quorum.NODE_STATES)
    changed["unreadable"] = "the node said nothing"
    with pytest.raises(AssertionError, match="RECEIPT_SCHEMA"):
        nano_quorum._check_vocabulary_pin(changed, nano_quorum.NODE_STATES_SHA256)


def test_an_unreadable_entry_carries_its_error_and_a_not_seen_entry_does_not(monkeypatch):
    """A node that errored is a different fact from a node that answered empty,
    and the record shows it: the errored one names its error, the other has none."""
    nodes(monkeypatch, {
        A: OSError("timed out"),
        B: {"error": "Block not found"},
        C: send_block(confirmed="false"),
    })
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], agree=2)
    assert out.receipt.settled is False
    unreadable, not_seen, unconfirmed = json.loads(out.to_json())["observations"]
    assert unreadable["state"] == "unreadable"
    assert unreadable["error"] == {"kind": "OSError", "message": "timed out"}
    assert not_seen["state"] == "not-seen"
    assert "error" not in not_seen
    assert unconfirmed["state"] == "unconfirmed"
    assert "error" not in unconfirmed


def test_every_state_written_is_in_the_pinned_vocabulary(monkeypatch):
    """Whatever path ends the call - settled, unsettled, NotCorroborated,
    Disagreement, Mismatch - each observation's state is a NODE_STATES key."""
    seen = []

    nodes(monkeypatch, {A: OSError("refused"), B: send_block(), C: send_block()})
    seen += verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C]).observations

    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    seen += verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).observations

    nodes(monkeypatch, {A: OSError("refused"), B: send_block()})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    seen += caught.value.observations

    nodes(monkeypatch, {A: send_block(height=7), B: send_block(height=8)})
    with pytest.raises(Disagreement) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    seen += caught.value.node_observations

    nodes(monkeypatch, {A: send_block(amount=ONE_XNO - 1)})
    with pytest.raises(Mismatch) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    seen += caught.value.observations

    states = {o.state for o in seen}
    assert states == set(nano_quorum.NODE_STATES)
    for o in seen:
        assert (o.state == "unreadable") == ("error" in o.to_dict())


def test_an_observation_outside_the_vocabulary_or_an_errorless_unreadable_is_refused():
    at = "2026-11-09T12:00:00.000Z"
    with pytest.raises(ValueError, match="unknown node state"):
        nano_quorum.Observation(A, "empty", at)
    with pytest.raises(ValueError, match="must say what the error was"):
        nano_quorum.Observation(A, "unreadable", at)
    with pytest.raises(ValueError, match="carries no error"):
        nano_quorum.Observation(A, "not-seen", at, error_kind="OSError")


# --- a confirmed answer about a DIFFERENT block is a refusal, not agreement -----------


def state_send(previous="11" * 32, payer_key=bytes(range(1, 33)), height=7, block_account=None):
    """A real node's block_info reply for a confirmed state send of ONE_XNO to HOLDER.

    Its contents are complete, so `nano_five_fields.block_hash_of` recomputes the
    block's hash from them. Returns (reply, the hash its contents hash to).
    `previous` is the `previous` of the block before it (registered in
    PREVIOUS, 6 XNO), so two values give two different sends of ONE_XNO.
    """
    from nano_settlement_verify.five_fields import _address_of_key, block_hash_of

    payer = _address_of_key(payer_key)
    contents = {
        "type": "state",
        "account": payer,
        "previous": _previous_of(payer, 6 * ONE_XNO, seed=previous),
        "representative": payer,
        "balance": str(5 * ONE_XNO),
        "link": nano_settlement_verify.public_key_from_address(HOLDER).hex().upper(),
        "link_as_account": HOLDER,
    }
    reply = {
        "block_account": block_account or payer,
        "amount": str(ONE_XNO),
        "height": str(height),
        "confirmed": "true",
        "subtype": "send",
        "contents": contents,
    }
    return reply, block_hash_of(contents)


def test_two_nodes_confirming_full_contents_of_the_requested_block_settle_it(monkeypatch):
    """The control for the laws below: honest nodes with complete contents still agree."""
    reply, asked = state_send()
    nodes(monkeypatch, {A: reply, B: reply})
    out = verify_corroborated(asked, ONE_XNO, HOLDER, [A, B])
    assert out.receipt.settled is True
    assert out.agreed == (A, B)


def test_a_confirmed_answer_whose_contents_hash_to_another_block_is_a_disagreement(monkeypatch):
    """dynamo's block-hash-mismatch test. A and B both answer `confirmed`, with the
    same amount, payee and height, but B's contents are another block (a different
    `previous`), so they hash to something other than the hash asked for. Amount,
    payee and height alone would count that as a second witness and settle; it
    must refuse (case 3) instead, and say which hashes it saw."""
    right, asked = state_send(previous="11" * 32)
    wrong, other = state_send(previous="22" * 32)
    assert other != asked
    nodes(monkeypatch, {A: right, B: wrong})
    with pytest.raises(Disagreement) as caught:
        verify_corroborated(asked, ONE_XNO, HOLDER, [A, B], clock=ticking_clock(1, 2))
    assert caught.value.answers[B] == f"contents that hash to {other}"
    assert asked in caught.value.answers["requested"]
    assert [(o.rpc_url, o.state) for o in caught.value.node_observations] == [
        (A, "confirmed"), (B, "mismatch"),
    ]
    assert other in caught.value.node_observations[1].detail
    # main's #37 view of the same refusal: each endpoint that answered, with what it returned.
    assert list(caught.value.observations) == [A, B]
    assert caught.value.observations[B] is None
    assert caught.value.observed_answers[B] == f"contents that hash to {other}"


def test_two_nodes_agreeing_about_another_block_do_not_settle_the_one_asked_for(monkeypatch):
    """Both nodes describe the same block - just not the requested one. Their
    agreement is about the wrong block, so the first such answer refuses and the
    second node is not asked."""
    wrong, other = state_send(previous="22" * 32)
    asked = "33" * 32
    called = nodes(monkeypatch, {A: wrong, B: wrong})
    with pytest.raises(Disagreement):
        verify_corroborated(asked, ONE_XNO, HOLDER, [A, B])
    assert called == [A]


def test_the_requested_hash_is_compared_whatever_its_letter_case(monkeypatch):
    reply, asked = state_send()
    nodes(monkeypatch, {A: reply, B: reply})
    assert verify_corroborated(asked.lower(), ONE_XNO, HOLDER, [A, B]).receipt.settled is True


def sparse_send(reply):
    """`reply` with its contents cut to what cannot be hashed: payee only."""
    return {**reply, "contents": {"link_as_account": reply["contents"]["link_as_account"]}}


def test_answers_too_sparse_to_hash_are_not_witnesses_and_cannot_settle(monkeypatch):
    """rossum's report. Two nodes answer `confirmed` with the right amount, payee and
    height, but contents too sparse to recompute a block hash from. Nothing ties
    their answers to the block asked for, so neither counts as an agreeing witness:
    the check could not look, and nothing is served."""
    reply, asked = state_send()
    sparse = sparse_send(reply)
    nodes(monkeypatch, {A: sparse, B: sparse})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, ONE_XNO, HOLDER, [A, B])
    assert [o.state for o in caught.value.observations] == ["unreadable", "unreadable"]
    assert {o.error_kind for o in caught.value.observations} == {"UnhashableContents"}
    assert set(caught.value.failures) == {A, B}


def test_a_sparse_answer_does_not_help_one_full_answer_settle(monkeypatch):
    """One honest full answer plus one sparse one is one witness, not two; a third
    full answer then completes the quorum."""
    reply, asked = state_send()
    nodes(monkeypatch, {A: sparse_send(reply), B: reply, C: reply})
    out = verify_corroborated(asked, ONE_XNO, HOLDER, [A, B, C])
    assert out.receipt.settled is True
    assert out.agreed == (B, C)
    assert out.failed == (A,)


# --- an answer is bound to its hashed contents, not only to their hash ----------------
#
# The block hash covers `link`/`destination` and `account`, not a node's rendering
# of them. Two colluding nodes that return the REAL contents of a real block H -
# so the hash check passes - but render another payee, operation or payer chain
# must not settle H as a payment it is not. Each forgery below is replayed by
# both nodes of a two-node quorum; none settles, and each is "unreadable" with
# error kind "UnboundAnswer", not a witness.

_STRANGER_KEY = bytes(range(40, 72))


def _expect_not_a_witness(monkeypatch, forged, asked):
    nodes(monkeypatch, {A: forged, B: forged})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, ONE_XNO, HOLDER, [A, B])
    assert [o.state for o in caught.value.observations] == ["unreadable", "unreadable"]
    assert {o.error_kind for o in caught.value.observations} == {"UnboundAnswer"}
    assert set(caught.value.failures) == {A, B}
    return caught.value


@pytest.mark.parametrize("where", ["contents", "top-level"])
def test_a_state_send_to_someone_else_rendered_as_paying_the_seller_does_not_settle(
    monkeypatch, where
):
    """Forgery 1. H is a real state send whose `link` pays a stranger; the nodes
    render `link_as_account` as the seller. The hash is H's, the payee is not."""
    from nano_settlement_verify.five_fields import _address_of_key, block_hash_of

    reply, _ = state_send()
    contents = dict(reply["contents"])
    contents["link"] = _STRANGER_KEY.hex().upper()
    contents["link_as_account"] = _address_of_key(_STRANGER_KEY)
    asked = block_hash_of(contents)
    if where == "contents":
        contents["link_as_account"] = HOLDER
        forged = {**reply, "contents": contents}
    else:
        del contents["link_as_account"]
        forged = {**reply, "contents": contents, "link_as_account": HOLDER}
    assert block_hash_of(forged["contents"]) == asked
    raised = _expect_not_a_witness(monkeypatch, forged, asked)
    assert "hashed contents pay" in raised.failures[A]


def test_a_legacy_send_with_an_extra_link_as_account_does_not_settle(monkeypatch):
    """Forgery 2. H is a real legacy send to a stranger (`destination` is hashed);
    the nodes add a `link_as_account` naming the seller, which a legacy block does
    not have and the hash does not cover, and which is read before `destination`."""
    from nano_settlement_verify.five_fields import _address_of_key, block_hash_of

    contents = {
        "type": "send",
        "previous": "11" * 32,
        "destination": _address_of_key(_STRANGER_KEY),
        "balance": "0" * 31 + "5",
    }
    asked = block_hash_of(contents)
    forged = {
        "amount": str(ONE_XNO),
        "height": "7",
        "confirmed": "true",
        "contents": {**contents, "link_as_account": HOLDER},
    }
    assert block_hash_of(forged["contents"]) == asked
    _expect_not_a_witness(monkeypatch, forged, asked)


def test_a_receive_passed_off_as_a_send_does_not_settle(monkeypatch):
    """Forgery 3. H is a real state RECEIVE on the seller's own chain: its `link`
    is the source block's hash. The nodes call it a send and render its payee as
    the seller. The hashed `link`, read as an account, is no seller's address."""
    from nano_settlement_verify.five_fields import block_hash_of

    contents = {
        "type": "state",
        "account": HOLDER,
        "previous": "11" * 32,
        "representative": HOLDER,
        "balance": str(6 * ONE_XNO),
        "link": "CD" * 32,  # the source send's hash, not a public key
        "link_as_account": HOLDER,
    }
    asked = block_hash_of(contents)
    forged = {
        "block_account": HOLDER,
        "amount": str(ONE_XNO),
        "height": "7",
        "confirmed": "true",
        "subtype": "send",
        "contents": contents,
    }
    _expect_not_a_witness(monkeypatch, forged, asked)


def test_a_forged_block_account_on_a_state_send_is_not_a_witness(monkeypatch):
    """Forgery 4. H is a real state send to the seller, but the nodes name another
    chain as `block_account` than the `account` H's contents hash: the payer they
    assert is not H's payer, so the answer is not one."""
    from nano_settlement_verify.five_fields import _address_of_key

    reply, asked = state_send()
    forged = {**reply, "block_account": _address_of_key(_STRANGER_KEY)}
    raised = _expect_not_a_witness(monkeypatch, forged, asked)
    assert "block_account" in raised.failures[A]

    # One forged answer beside two honest ones is not counted; the honest pair settles.
    nodes(monkeypatch, {A: forged, B: reply, C: reply})
    out = verify_corroborated(asked, ONE_XNO, HOLDER, [A, B, C])
    assert out.receipt.settled is True
    assert out.agreed == (B, C)
    assert out.failed == (A,)


def test_a_state_reply_whose_block_account_is_the_hashed_account_still_settles(monkeypatch):
    """The control for forgery 4: either spelling of the hashed account is that account."""
    reply, asked = state_send()
    xrb = {**reply, "block_account": "xrb_" + reply["block_account"][len("nano_"):]}
    nodes(monkeypatch, {A: reply, B: xrb})
    assert verify_corroborated(asked, ONE_XNO, HOLDER, [A, B]).receipt.settled is True


def legacy_send_block(height=7):
    """A node's block_info reply for a confirmed legacy (pre-state) send to PAYEE.

    A legacy send hashes only `previous`, `destination` and `balance`: the chain
    it sits on is not in the hash, so `block_account` is the node's word, and two
    nodes naming different chains for one LEGACY_HASH is still a contradiction
    the quorum must catch. (A state block hashes its `account`, so there a
    `block_account` naming another chain is not a witness at all.)
    """
    return {
        "amount": str(ONE_XNO),
        "height": str(height),
        "confirmed": "true",
        "contents": {
            "type": "send",
            # The legacy send before it left ONE_XNO + 5 raw; this one leaves 5.
            "previous": _legacy_previous_of(ONE_XNO + 5),
            "destination": PAYEE,
            "balance": "0" * 31 + "5",
        },
    }


LEGACY_HASH = _block_hash_of(legacy_send_block()["contents"])


def test_two_confirmed_sends_on_different_payer_chains_disagree(monkeypatch):
    """Same amount, payee and height, but the nodes name different chains the block
    sits on: two different blocks, so not one payment seen twice. (Legacy sends:
    their chain is not hashed, so only the comparison can catch this.)"""
    from nano_settlement_verify.five_fields import _address_of_key

    one = legacy_send_block()
    one["block_account"] = _address_of_key(bytes(range(1, 33)))
    two = legacy_send_block()
    two["block_account"] = _address_of_key(bytes(range(2, 34)))
    nodes(monkeypatch, {A: one, B: two})
    with pytest.raises(Disagreement):
        verify_corroborated(LEGACY_HASH, ONE_XNO, PAYEE, [A, B])


def test_both_spellings_of_one_payer_chain_still_agree(monkeypatch):
    from nano_settlement_verify.five_fields import _address_of_key

    payer = _address_of_key(bytes(range(1, 33)))
    one = send_block()
    one["block_account"] = payer
    two = send_block()
    two["block_account"] = "xrb_" + payer[len("nano_"):]
    nodes(monkeypatch, {A: one, B: two})
    assert verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).receipt.settled is True


# --- the per-node record names the payer chain each node reported ---------------------


def test_a_payer_chain_disagreement_names_each_nodes_own_chain(monkeypatch):
    """Same block facts, different `block_account`: each node's own Observation,
    not only `answers`, says which chain that node reported, as a nano_ address."""
    from nano_settlement_verify.five_fields import _address_of_key

    first = _address_of_key(bytes(range(1, 33)))
    second = _address_of_key(bytes(range(2, 34)))
    one = legacy_send_block()
    one["block_account"] = first
    two = legacy_send_block()
    two["block_account"] = "xrb_" + second[len("nano_"):]
    nodes(monkeypatch, {A: one, B: two})
    with pytest.raises(Disagreement) as raised:
        verify_corroborated(LEGACY_HASH, ONE_XNO, PAYEE, [A, B])
    seen = {o.rpc_url: o for o in raised.value.node_observations}
    assert seen[A].state == seen[B].state == "confirmed"
    assert seen[A].payer_account == first
    assert seen[B].payer_account == second
    assert seen[A].to_dict()["payer_account"] == first
    assert seen[B].to_dict()["payer_account"] == second
    assert raised.value.answers[A].endswith("on payer chain " + first)
    assert raised.value.answers[B].endswith("on payer chain " + second)


def test_a_corroboration_records_the_payer_chain_on_every_confirmed_node(monkeypatch):
    reply, asked = state_send()
    nodes(monkeypatch, {A: reply, B: reply})
    out = verify_corroborated(asked, ONE_XNO, HOLDER, [A, B])
    assert out.receipt.settled is True
    payer = reply["block_account"]
    assert [o.payer_account for o in out.observations] == [payer, payer]
    record = json.loads(out.to_json())
    assert [entry["payer_account"] for entry in record["observations"]] == [payer, payer]


def test_a_reply_naming_no_payer_chain_records_none(monkeypatch):
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert out.receipt.settled is True
    for seen in out.observations:
        assert seen.payer_account == ""
        assert set(seen.to_dict()) == {"ask_index", "rpc_url", "state", "read_at", "attempted_at", "returned_at", "detail"}


def test_only_a_confirmed_observation_names_a_payer_chain():
    from nano_settlement_verify.five_fields import _address_of_key

    at = "2026-11-09T12:00:00.000Z"
    payer = _address_of_key(bytes(range(1, 33)))
    assert nano_quorum.Observation(A, "confirmed", at, payer_account=payer).payer_account == payer
    with pytest.raises(ValueError, match="only a confirmed one does"):
        nano_quorum.Observation(A, "not-seen", at, payer_account=payer)
    with pytest.raises(ValueError, match="not a Nano address"):
        nano_quorum.Observation(A, "confirmed", at, payer_account="nano_garbage")


# --- two "wait" incidents a postmortem can tell apart ------------------------------------


D = "http://127.0.0.1:7074"


def test_three_nodes_behind_and_two_nodes_unreachable_are_different_records(monkeypatch):
    """Both incidents leave the payment unsettled ("wait"), and both receipts are
    the same empty Receipt. What tells them apart is the per-node state, which
    each record carries in `observations` and in to_json: three nodes that
    ANSWERED and were behind, against two that gave no answer at all."""
    nodes(monkeypatch, {
        A: {"error": "Block not found"},
        B: send_block(confirmed="false"),
        C: {"error": "Block not found"},
    })
    behind = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], agree=3,
                                 clock=ticking_clock(1, 2, 3))
    nodes(monkeypatch, {
        A: OSError("connection refused"),
        B: OSError("timed out"),
        C: send_block(confirmed="false"),
        D: send_block(confirmed="false"),
    })
    unreachable = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C, D],
                                      clock=ticking_clock(1, 2, 3, 4))

    assert behind.receipt == unreachable.receipt
    assert behind.receipt.settled is False
    assert behind != unreachable
    assert [o.state for o in behind.observations] == ["not-seen", "unconfirmed", "not-seen"]
    assert [o.state for o in unreachable.observations] == [
        "unreadable", "unreadable", "unconfirmed", "unconfirmed",
    ]
    assert behind.failed == ()
    assert unreachable.failed == (A, B)

    behind_json = json.loads(behind.to_json())
    unreachable_json = json.loads(unreachable.to_json())
    assert [o["state"] for o in behind_json["observations"]] == ["not-seen", "unconfirmed", "not-seen"]
    assert all("error" not in o for o in behind_json["observations"])
    assert [o["state"] for o in unreachable_json["observations"]] == [
        "unreadable", "unreadable", "unconfirmed", "unconfirmed",
    ]
    assert [o["error"] for o in unreachable_json["observations"][:2]] == [
        {"kind": "OSError", "message": "connection refused"},
        {"kind": "OSError", "message": "timed out"},
    ]


def test_two_unreachable_of_three_is_not_corroborated_and_still_names_each_node(monkeypatch):
    """When the two unreachable nodes leave too few answers, the outcome is
    NotCorroborated rather than an unsettled receipt, and it still says which
    node was unreachable and which answered."""
    nodes(monkeypatch, {A: OSError("refused"), B: OSError("timed out"),
                        C: send_block(confirmed="false")})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], clock=ticking_clock(1, 2, 3))
    assert [(o.rpc_url, o.state) for o in caught.value.observations] == [
        (A, "unreadable"), (B, "unreadable"), (C, "unconfirmed"),
    ]


# --- equality ignores when an answer was read; the record does not ---------------------


def test_two_identical_calls_a_second_apart_are_equal_and_hash_alike(monkeypatch):
    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    first = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=ticking_clock(1, 2))
    second = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=ticking_clock(3, 4))
    assert first == second
    assert hash(first) == hash(second)
    assert len({first, second}) == 1
    assert first.to_json() != second.to_json()  # the record still says when each was read


def test_calls_whose_nodes_said_different_things_are_not_equal(monkeypatch):
    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    first = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=ticking_clock(1, 2))
    nodes(monkeypatch, {A: send_block(confirmed="false"), B: send_block(confirmed="false")})
    second = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=ticking_clock(1, 2))
    assert first != second
    assert first != "not a Corroboration"


# --- credentials in an endpoint URL are not written into the record ------------------


def test_credentials_in_an_endpoint_url_are_redacted_in_the_json_record(monkeypatch):
    keyed = "http://agent:s3cret@127.0.0.1:7071"
    nodes(monkeypatch, {keyed: send_block(), B: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [keyed, B])
    assert out.agreed == (keyed, B)  # in memory, the URL is kept exactly as given
    text = out.to_json()
    assert "s3cret" not in text and "agent" not in text
    record = json.loads(text)
    assert record["agreed"] == ["http://***@127.0.0.1:7071", B]
    assert record["observations"][0]["rpc_url"] == "http://***@127.0.0.1:7071"


def test_redact_url_leaves_a_plain_url_alone_and_handles_an_at_in_the_password():
    assert nano_quorum.redact_url(A) == A
    assert nano_quorum.redact_url("https://u:p@ss@node.example/rpc?x=1") == "https://***@node.example/rpc?x=1"
    assert nano_quorum.redact_url("https://node.example/a@b") == "https://node.example/a@b"


# --- a payer chain is compared only when both answers name one ---------------------


def test_one_node_naming_its_payer_chain_and_one_naming_none_still_settle(monkeypatch):
    """main settled this; a missing `block_account` is no payer named, not another payer."""
    from nano_settlement_verify.five_fields import _address_of_key

    named = send_block()
    named["block_account"] = _address_of_key(bytes(range(1, 33)))
    nodes(monkeypatch, {A: named, B: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert out.receipt.settled is True
    assert out.agreed == (A, B)
    nodes(monkeypatch, {A: send_block(), B: named})
    assert verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).receipt.settled is True


def test_a_payer_that_is_not_an_address_is_no_payer_named(monkeypatch):
    """A valid payer beside garbage, and garbage beside garbage that differs only by
    case, are not two payer chains: each such answer settles as it did on main."""
    from nano_settlement_verify.five_fields import _address_of_key

    valid = send_block()
    valid["block_account"] = _address_of_key(bytes(range(1, 33)))
    junk = send_block()
    junk["block_account"] = "not-an-address"
    nodes(monkeypatch, {A: valid, B: junk})
    assert verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).receipt.settled is True

    upper = send_block()
    upper["block_account"] = "NOT-AN-ADDRESS"
    nodes(monkeypatch, {A: junk, B: upper})
    assert verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).receipt.settled is True


def test_a_node_naming_no_payer_does_not_bridge_two_different_payers(monkeypatch):
    """X, then none, then Y: the answer naming none says nothing about the chain,
    so X and Y are still compared, and differ."""
    from nano_settlement_verify.five_fields import _address_of_key

    one = legacy_send_block()
    one["block_account"] = _address_of_key(bytes(range(1, 33)))
    two = legacy_send_block()
    two["block_account"] = _address_of_key(bytes(range(2, 34)))
    nodes(monkeypatch, {A: one, B: legacy_send_block(), C: two})
    with pytest.raises(Disagreement) as caught:
        verify_corroborated(LEGACY_HASH, ONE_XNO, PAYEE, [A, B, C], agree=3)
    assert set(caught.value.answers) == {A, C}


def test_a_missing_payer_does_not_make_a_different_amount_agree(monkeypatch):
    """The payer is set apart from what is compared, not in place of it."""
    nodes(monkeypatch, {A: send_block(height=7), B: send_block(height=8)})
    with pytest.raises(Disagreement):
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])


# --- a replaced `verify` still takes effect, as it did on main ------------------------


def test_a_stubbed_verify_is_still_what_each_endpoint_is_asked_through(monkeypatch):
    """Code that stubbed `nano_settlement_verify.verify` (and not `post_json`) must
    not be bypassed into the real network: the autouse fixture refuses a socket."""
    from nano_settlement_verify import NotFound, Receipt

    asked = []

    def stub(block_hash, expect_raw, account, rpc_url, *args, **kwargs):
        asked.append(rpc_url)
        if rpc_url == C:
            raise NotFound(block_hash)
        return Receipt(settled=True, amount_raw=expect_raw, height=7, account=account)

    monkeypatch.setattr(nano_settlement_verify, "verify", stub)
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [C, A, B], clock=ticking_clock(1, 2, 3))
    assert asked == [C, A, B]
    assert out.receipt.settled is True
    assert out.receipt.amount_raw == ONE_XNO
    assert out.agreed == (A, B)
    assert [(o.rpc_url, o.state) for o in out.observations] == [
        (C, "not-seen"), (A, "confirmed"), (B, "confirmed"),
    ]


def test_a_stubbed_verify_that_raises_mismatch_still_refuses(monkeypatch):
    def stub(block_hash, expect_raw, account, rpc_url, *args, **kwargs):
        raise Mismatch(got=1, expected=expect_raw)

    monkeypatch.setattr(nano_settlement_verify, "verify", stub)
    with pytest.raises(Mismatch) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    assert [o.state for o in caught.value.observations] == ["mismatch", "not-asked"]


# --- credentials quoted in an error are not written into the record -------------------


def test_credentials_quoted_in_an_unreadable_error_are_redacted_in_the_json_record(monkeypatch):
    keyed = "http://agent:s3cret@127.0.0.1:7071"
    nodes(monkeypatch, {
        keyed: OSError(f"could not reach {keyed}/rpc: refused"),
        B: send_block(), C: send_block(),
    })
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [keyed, B, C])
    assert "s3cret" in out.observations[0].error_message  # in memory, kept as given
    text = out.to_json()
    assert "s3cret" not in text and "agent" not in text
    entry = json.loads(text)["observations"][0]
    assert entry["error"]["message"] == "could not reach http://***@127.0.0.1:7071/rpc: refused"
    assert entry["detail"] == "OSError: could not reach http://***@127.0.0.1:7071/rpc: refused"


def test_redact_url_handles_leading_whitespace_and_a_scheme_relative_url():
    assert nano_quorum.redact_url("  http://u:p@node.example/rpc") == "  http://***@node.example/rpc"
    assert nano_quorum.redact_url("//u:p@node.example/rpc") == "//***@node.example/rpc"
    assert nano_quorum.redact_url("\thttps://tok@node.example") == "\thttps://***@node.example"
    assert nano_quorum.redact_url("//node.example/a@b") == "//node.example/a@b"


def test_a_disagreement_record_is_bounded_on_shared_substructures():
    """`a = [a, a]` forty times is 2**40 leaves as a tree; record() must not walk them all."""
    import threading

    shared = []
    for _ in range(40):
        shared = [shared, shared]
    error = Disagreement({A: "x"}, observations={A: shared})
    out = {}
    worker = threading.Thread(
        target=lambda: out.update(text=json.dumps(error.record(), allow_nan=False)),
        daemon=True,
    )
    worker.start()
    worker.join(timeout=20)
    assert not worker.is_alive(), "record() did not finish on a shared structure"
    assert "<omitted" in out["text"]
    assert len(out["text"]) < 1_000_000


def test_a_disagreement_record_writes_an_int_too_long_for_str_as_capped_hex():
    """Python refuses str() of an int over 4300 digits; record() writes it as hex, capped."""
    huge = 10**5000 + 7
    record = Disagreement({A: "x"}, observations={A: {"amount": huge}}).record()
    text = json.dumps(record, allow_nan=False)
    written = json.loads(text)["observations"][0]["payload"]["amount"]
    full = "<int %s>" % hex(huge)
    assert written == "%s...<truncated int of %d chars>" % (full[:1_000], len(full))
    assert full.startswith(written[:1_000])
    assert Disagreement({A: "x"}, observations={A: ONE_XNO}).record()[
        "observations"][0]["payload"] == ONE_XNO


def test_a_disagreement_record_survives_a_key_whose_hash_starts_raising():
    """A key that hashed at construction but raises now is written, not raised."""

    class Key:
        broken = False

        def __hash__(self):
            if Key.broken:
                raise TypeError("rehash refused")
            return 1

        def __eq__(self, other):
            if Key.broken:
                raise TypeError("compare refused")
            return self is other

    key = Key()
    error = Disagreement({key: "x", A: "y"}, observations={key: {"p": 1}, A: 2})
    Key.broken = True
    record = json.loads(json.dumps(error.record(), allow_nan=False))
    entries = record["observations"]
    assert len(entries) == 2
    assert "Key" in entries[0]["rpc_url"]
    assert entries[0]["answer"] == "x" and entries[0]["payload"] == {"p": 1}
    assert entries[1] == {"rpc_url": A, "answer": "y", "payload": 2}


def test_a_disagreement_record_does_not_merge_distinct_keys_that_share_a_text():
    """Two str-subclass keys the mapping keeps apart stay apart in the record."""

    class Tagged(str):
        def __new__(cls, text, tag):
            made = super().__new__(cls, text)
            made.tag = tag
            return made

        def __eq__(self, other):
            return isinstance(other, Tagged) and (str(self), self.tag) == (str(other), other.tag)

        def __hash__(self):
            return hash((str(self), self.tag))

        def __str__(self):
            return "shouted " + str.__str__(self).upper()

    first, second = Tagged("node", 1), Tagged("node", 2)
    payload = {first: "one", second: "two"}
    assert len(payload) == 2
    record = Disagreement({A: "x"}, observations={A: payload}).record()
    written = json.loads(json.dumps(record, allow_nan=False))["observations"][0]["payload"]
    assert written == [["node", "one"], ["node", "two"]]
    # Keys that do not collide stay an object, keyed by their own text.
    lone = Disagreement({A: "x"}, observations={A: {first: "one"}}).record()
    assert lone["observations"][0]["payload"] == {"node": "one"}


def test_a_disagreement_record_names_every_endpoint_however_large_the_first_answer():
    """One shared budget let the first endpoint's answer omit the second's url."""
    big = [["leaf"] * 10 for _ in range(1500)]
    error = Disagreement({A: big, B: "different"}, observations={A: big, B: {"amount": 1}})
    entries = error.record()["observations"]
    assert entries[1] == {"rpc_url": B, "answer": "different", "payload": {"amount": 1}}


def test_a_disagreement_built_from_an_int_too_long_for_str_does_not_raise():
    """str() of an int over 4300 digits raises ValueError; the message writes it as hex."""
    huge = 10**5000 + 7
    error = Disagreement({A: huge, huge: "y"}, observations={A: huge})
    message = str(error)
    full = "<int %s>" % hex(huge)
    capped = "%s...<truncated int of %d chars>" % (full[:1_000], len(full))
    assert f"{A}: {capped}" in message
    assert f"{capped}: y" in message
    assert error.answers[A] == huge
    record = json.loads(json.dumps(error.record(), allow_nan=False))
    assert record["observations"][0]["answer"] == capped
    assert str(Disagreement({A: "1 XNO", B: "2 XNO"})) == (
        f"endpoints disagree: {A}: 1 XNO; {B}: 2 XNO"
    )


class _RehashRaises:
    """Hashes once (when the caller's dict is built), raises on every later hash."""

    def __init__(self):
        self.hashed = False

    def __hash__(self):
        if self.hashed:
            raise TypeError("rehash refused")
        self.hashed = True
        return 1

    def __eq__(self, other):
        return self is other


@pytest.mark.parametrize("field", ["answers", "observations", "observed_answers"])
def test_a_disagreement_keeps_a_dict_key_whose_hash_raises_when_asked_again(field):
    """dict(value.items()) rehashed every key; dict(value) reuses the stored hash."""
    key = _RehashRaises()
    given = {key: "x", A: "y"}
    arguments = {"answers": {A: "y"}}
    arguments[field] = given
    error = Disagreement(**arguments)
    kept = getattr(error, field)
    assert type(kept) is dict and kept == given and kept is not given
    assert list(kept)[0] is key
    record = json.loads(json.dumps(error.record(), allow_nan=False))
    assert len(record["observations"]) >= 1


def test_a_disagreement_from_a_non_dict_mapping_with_an_unhashable_key_uses_a_placeholder():
    """A mapping that is not a dict is rebuilt; a key that cannot be hashed is a placeholder."""
    from collections.abc import Mapping

    class Pairs(Mapping):
        def __init__(self, pairs):
            self._pairs = pairs

        def __getitem__(self, key):
            for candidate, value in self._pairs:
                if candidate is key:
                    return value
            raise KeyError(key)

        def __iter__(self):
            return iter([key for key, _ in self._pairs])

        def __len__(self):
            return len(self._pairs)

    error = Disagreement(Pairs([([1], "x"), (A, "y")]))
    assert error.answers == {"<unhashable list #0>": "x", A: "y"}
    assert "<unhashable list #0>: x" in str(error)


# --- record() stays bounded once the budget is spent -------------------------


@pytest.mark.parametrize(
    "build",
    [
        lambda n: list(range(n)),
        lambda n: tuple(range(n)),
        lambda n: {str(i): i for i in range(n)},
        lambda n: {i: i for i in range(n)},
    ],
    ids=["list", "tuple", "str-keyed dict", "int-keyed dict"],
)
def test_a_huge_container_is_recorded_with_one_omitted_marker_not_one_per_element(build):
    """3,000,000 elements once wrote 3,000,000 `<omitted int>` markers (~51 MB of JSON).

    Past the 10,000-value budget the container writes ONE marker naming how many
    it left out, so the record stays small whatever the size of the value.
    """
    n = 3_000_000
    value = build(n)
    record = Disagreement({A: "x"}, observations={A: value}).record()
    text = json.dumps(record, allow_nan=False)
    assert len(text) < 1_000_000
    assert text.count("<omitted") == 1
    payload = record["observations"][0]["payload"]
    if isinstance(payload, dict):
        written = len(payload) - 1
        assert payload["<omitted>"] == "%d of %d entries" % (n - written, n)
    else:
        written = len(payload) - 1
        assert payload[-1] == "<omitted %d of %d items>" % (n - written, n)
    assert 0 < written < 10_000
    assert record["observations"][0]["rpc_url"] == A


def test_a_long_string_is_recorded_capped_with_its_original_length():
    long = "x" * 1_000_000
    record = Disagreement({A: "x"}, observations={A: {"note": long, long: 1}}).record()
    text = json.dumps(record, allow_nan=False)
    assert len(text) < 10_000
    payload = record["observations"][0]["payload"]
    capped = "x" * 1_000 + "...<truncated str of 1000000 chars>"
    assert payload == {"note": capped, capped: 1}
    # Under the cap a string is written exactly as it is.
    assert Disagreement({A: "x"}, observations={A: "y" * 1_000}).record()[
        "observations"][0]["payload"] == "y" * 1_000


def test_a_long_repr_is_recorded_capped():
    record = Disagreement({A: "x"}, observations={A: b"\x00" * 1_000_000}).record()
    payload = record["observations"][0]["payload"]
    assert payload.startswith("b'\\x00")
    assert payload.endswith("...<truncated repr of %d chars>" % len(repr(b"\x00" * 1_000_000)))
    assert len(payload) < 1_100


def test_bounding_the_record_leaves_answers_message_and_decisions_unchanged(monkeypatch):
    """Only the record is bounded: answers, the message and the verdict are as before."""
    huge = list(range(3_000_000))
    long = "z" * 100_000
    error = Disagreement({A: long, B: "b"}, observations={A: huge, B: long})
    assert error.answers == {A: long, B: "b"}
    cut = "z" * 1_000 + "...<truncated str of 100000 chars>"
    assert str(error) == f"endpoints disagree: {A}: {cut}; {B}: b"
    assert error.observations[A] is huge and error.observations[B] is long
    nodes(monkeypatch, {A: send_block(height=7), B: send_block(height=9)})
    with pytest.raises(Disagreement) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    a7 = str(("settled", ONE_XNO, 7, PAYEE))
    b9 = str(("settled", ONE_XNO, 9, PAYEE))
    assert caught.value.answers == {A: a7, B: b9}
    assert [o["payload"]["height"] for o in caught.value.record()["observations"]] == [7, 9]
    nodes(monkeypatch, {A: send_block(height=7), B: send_block(height=7)})
    assert verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).receipt.settled


def test_a_record_of_many_huge_ints_stays_within_its_documented_bound():
    """Uncapped hex let 10**200000 repeated 10,000 times make a 1.66 GB record.

    Each walk is bounded by about `_MAX_NODES * _MAX_STR_CHARS` characters
    (plus a short truncation marker per value); a huge int is now cut like a
    string, so this smaller case shows the per-value cap holds.
    """
    huge = 10**200_000
    n = 200
    error = Disagreement({A: "x", B: "y"}, observations={A: [huge] * n})
    text = json.dumps(error.record(), allow_nan=False)
    per_value = nano_quorum._MAX_STR_CHARS + len("...<truncated int of 1000000 chars>") + 4
    assert len(text) < n * per_value + 1_000
    written = json.loads(text)["observations"][0]["payload"]
    assert len(written) == n
    assert all(item.startswith("<int 0x") and "<truncated int of " in item for item in written)
    assert len(str(error)) < 3 * per_value


def test_a_capped_int_hex_matches_capping_the_whole_hex_text():
    """`_int_hex` computes only the leading digits, but writes what `_cap` would."""
    for value in (0, 7, -7, 16**990 - 1, 16**995, -(10**5000), 10**5000 + 7):
        assert nano_quorum._int_hex(value) == nano_quorum._cap("<int %s>" % hex(value), "int")


def test_a_verify_disagreement_records_endpoints_that_answered_not_seen_or_not_yet(monkeypatch):
    """An endpoint that answered without settling is on record with None, not dropped."""
    NotFound = nano_quorum.NotFound
    D = "http://127.0.0.1:7074"

    def verify(block_hash, expect_raw, account, rpc_url):
        if rpc_url == A:
            return nano_settlement_verify.Receipt(
                settled=True, amount_raw=expect_raw, height=7, account=account
            )
        if rpc_url == B:
            raise NotFound("not seen")
        if rpc_url == C:
            return nano_settlement_verify.Receipt(
                settled=False, amount_raw=0, height=0, account=""
            )
        return nano_settlement_verify.Receipt(
            settled=True, amount_raw=expect_raw, height=9, account=account
        )

    monkeypatch.setattr(nano_settlement_verify, "verify", verify)
    with pytest.raises(Disagreement) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C, D], agree=3)
    error = caught.value
    a7 = str(("settled", ONE_XNO, 7, PAYEE))
    d9 = str(("settled", ONE_XNO, 9, PAYEE))
    assert error.answers == {A: a7, D: d9}
    assert list(error.observations) == [A, B, C, D]
    assert error.observations[B] is None and error.observations[C] is None
    assert error.observed_answers == {
        A: a7, B: str(("not-seen",)), C: str(("not-yet",)), D: d9
    }
    record = json.loads(json.dumps(error.record(), allow_nan=False))
    assert [o["rpc_url"] for o in record["observations"]] == [A, B, C, D]


class _IntBadInt(int):
    def __int__(self):
        raise RuntimeError("no int")

    def __repr__(self):
        return "i" * 10_000_000


class _FloatBadFloat(float):
    def __float__(self):
        raise RuntimeError("no float")

    def __repr__(self):
        return "f" * 10_000_000


class _MappingBadItems(Mapping):
    def __getitem__(self, key):
        raise KeyError(key)

    def __iter__(self):
        return iter(())

    def __len__(self):
        return 0

    def items(self):
        raise RuntimeError("no items")

    def __repr__(self):
        return "m" * 10_000_000


class _ReprRaises:
    def __repr__(self):
        raise RuntimeError("no repr")


@pytest.mark.parametrize(
    "value", [_IntBadInt(5), _FloatBadFloat(1.5), _MappingBadItems()],
    ids=["int-subclass", "float-subclass", "mapping-items-raises"],
)
def test_a_value_whose_inspection_raises_has_its_repr_cut(value):
    """The fallback for a value that raises while it is written is cut like any repr."""
    record = Disagreement({A: value, B: "b"}, observations={A: value}).record()
    entry = record["observations"][0]
    for written in (entry["answer"], entry["payload"]):
        assert written.endswith("...<truncated repr of 10000000 chars>")
        assert len(written) < 1_100
    assert len(json.dumps(record, allow_nan=False)) < 5_000


def test_a_repr_that_raises_in_the_fallback_is_a_short_placeholder():
    written = nano_quorum._capped_repr(_ReprRaises())
    assert written == "<unrepresentable _ReprRaises>"


def test_a_long_string_answer_is_cut_in_the_message():
    error = Disagreement({A: "q" * 10**7, B: "b"})
    assert len(str(error)) < 1_200
    assert "...<truncated str of 10000000 chars>" in str(error)


def test_a_non_finite_float_subclass_with_a_huge_repr_is_capped():
    """A NaN or infinite float subclass is written by its repr, cut like any other repr."""

    class LoudFloat(float):
        def __repr__(self):
            return "N" * 5_000_000

    cap = nano_quorum._MAX_STR_CHARS
    for value in (LoudFloat("nan"), LoudFloat("inf"), LoudFloat("-inf")):
        written = nano_quorum._jsonable(value)
        assert written == "N" * cap + "...<truncated repr of 5000000 chars>"
        record = json.dumps(nano_quorum._jsonable({"a": [value, value]}))
        assert len(record) < 3 * (cap + 100)
    # A finite one stays a number, and a plain NaN stays its repr text.
    assert nano_quorum._jsonable(LoudFloat("1.5")) == 1.5
    assert nano_quorum._jsonable(float("nan")) == "nan"


def test_a_huge_type_name_is_capped_in_every_placeholder():
    """`<cycle T>`, `<too deep T>`, `<omitted T>`, `<unhashable T #i>`, `<unprintable T>`
    and `<unrepresentable T>` name the type cut to `_MAX_STR_CHARS`, so a 2 MB class name
    cannot make a 2 MB record."""
    cap = nano_quorum._MAX_STR_CHARS
    name = "T" * 2_000_000
    capped = "T" * cap + "...<truncated str of 2000000 chars>"
    Big = type(name, (list,), {})

    looped = Big()
    looped.append(looped)
    assert nano_quorum._jsonable(looped) == ["<cycle %s>" % capped]

    deep = inner = Big()
    for _ in range(nano_quorum._MAX_DEPTH + 2):
        nxt = Big()
        inner.append(nxt)
        inner = nxt
    record = json.dumps(nano_quorum._jsonable(deep))
    assert ("<too deep %s>" % capped) in record and len(record) < 200 * (cap + 100)

    walk = nano_quorum._Walk()
    walk.left = 0
    assert nano_quorum._jsonable(Big(), walk) == "<omitted %s>" % capped

    assert nano_quorum._type_name(Big()) == capped
    Unhashable = type(name, (), {"__hash__": None})
    BadText = type(name, (), {"__format__": lambda self, spec: 1 / 0,
                              "__repr__": lambda self: 1 / 0})
    assert nano_quorum._text(BadText()) == "<unprintable %s>" % capped
    written = nano_quorum._capped_repr(BadText())
    assert written.startswith("<unrepresentable TTT") and len(written) < cap + 100
    assert nano_quorum._repr(BadText()) == "<unrepresentable %s>" % capped

    class Pairs:
        def items(self):
            return [(Unhashable(), "x")]
    assert nano_quorum._mapping("answers", Pairs()) == {"<unhashable %s #0>" % capped: "x"}
    with pytest.raises(TypeError) as error:
        nano_quorum._mapping("answers", BadText())
    assert len(str(error.value)) < cap + 200


# --- every configured node is in the record, including the ones never asked ------------

E = "http://127.0.0.1:7075"


def test_a_node_after_the_quorum_is_listed_as_not_asked_not_left_out(monkeypatch):
    """C is configured but the quorum is reached before its turn. It is not
    called (the stub would fail the test), and the record still names it, as
    "not-asked" with no read time, so an audit can tell "never contacted" from
    "asked and silent"."""
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], clock=ticking_clock(1, 2))
    assert out.receipt.settled is True
    assert [(o.rpc_url, o.state) for o in out.observations] == [
        (A, "confirmed"), (B, "confirmed"), (C, "not-asked"),
    ]
    entry = json.loads(out.to_json())["observations"][2]
    assert entry["rpc_url"] == C and entry["state"] == "not-asked"
    assert entry["read_at"] is None
    assert "quorum" in entry["detail"]
    assert "error" not in entry and "payer_account" not in entry


def test_not_asked_unreadable_and_not_seen_are_three_different_states(monkeypatch):
    """One record, five configured nodes: one errored, one answered "no such
    block", two confirmed, one was never asked. Each is listed exactly once."""
    nodes(monkeypatch, {
        A: OSError("timed out"), B: {"error": "Block not found"},
        C: send_block(), D: send_block(),
    })
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C, D, E])
    record = json.loads(out.to_json())
    assert [(o["rpc_url"], o["state"]) for o in record["observations"]] == [
        (A, "unreadable"), (B, "not-seen"), (C, "confirmed"), (D, "confirmed"), (E, "not-asked"),
    ]
    assert len({o["state"] for o in record["observations"]}) == 4
    assert "not-asked" in record["node_states"]
    assert "never queried" in record["node_states"]["not-asked"]


def test_nodes_after_a_refusal_are_listed_as_not_asked(monkeypatch):
    """A mismatch or a disagreement ends the check early; the nodes it never
    reached are still in the per-node record, as not-asked."""
    nodes(monkeypatch, {A: send_block(amount=ONE_XNO - 1)})
    with pytest.raises(Mismatch) as mismatch:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C])
    assert [(o.rpc_url, o.state) for o in mismatch.value.observations] == [
        (A, "mismatch"), (B, "not-asked"), (C, "not-asked"),
    ]

    nodes(monkeypatch, {A: send_block(height=7), B: send_block(height=8)})
    with pytest.raises(Disagreement) as disagreement:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C])
    assert [(o.rpc_url, o.state) for o in disagreement.value.node_observations] == [
        (A, "confirmed"), (B, "confirmed"), (C, "not-asked"),
    ]


def test_a_cached_unsettled_receipt_says_it_is_not_a_refusal_and_to_ask_again(monkeypatch):
    """An unsettled receipt stored and read later must not read as "rejected"
    by omission: the record itself says it is no refusal and to ask again."""
    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    unsettled = json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).to_json())
    assert unsettled["settled"] is False
    assert unsettled["refusal"] is False
    assert unsettled["ask_again"] is True

    nodes(monkeypatch, {A: send_block(), B: send_block()})
    settled = json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).to_json())
    assert settled["refusal"] is False
    assert settled["ask_again"] is False


def test_a_not_asked_node_has_its_credentials_redacted_and_no_read_time():
    keyed = "http://user:s3cret@127.0.0.1:7079"
    entry = nano_quorum.Observation(keyed, "not-asked", "", "not asked: quorum").to_dict()
    assert entry["rpc_url"] == "http://***@127.0.0.1:7079"
    assert entry["read_at"] is None
    with pytest.raises(ValueError, match="never read"):
        nano_quorum.Observation(A, "not-asked", "2026-11-09T12:00:00.000Z")


# --- every asked node's record says when it was read ----------------------------------


def clock_at(*moments):
    """A clock for `verify_corroborated(clock=...)` returning the given "HH:MM:SS" UTC times.

    Each moment is given twice, for a node's attempt and its return (see `ticking_clock`).
    """
    from datetime import datetime, timezone

    queue = [
        datetime(2026, 11, 9, *(int(part) for part in moment.split(":")), tzinfo=timezone.utc)
        for moment in moments for _ in (0, 1)
    ]
    return lambda: queue.pop(0)


def test_every_asked_state_writes_its_own_read_time_into_the_json(monkeypatch):
    """In one unsettled receipt, an unreadable, a not-seen, an unconfirmed and a
    confirmed node each carry, in the JSON, the moment that node was read."""
    nodes(monkeypatch, {
        A: OSError("timed out"), B: {"error": "Block not found"},
        C: send_block(confirmed="false"), D: send_block(),
    })
    out = verify_corroborated(
        HASH, ONE_XNO, PAYEE, [A, B, C, D], clock=clock_at("12:00:01", "12:00:02", "12:00:03", "12:00:04"),
    )
    assert out.receipt.settled is False
    record = json.loads(out.to_json())
    assert record["ask_again"] is True
    assert [(o["state"], o["read_at"]) for o in record["observations"]] == [
        ("unreadable", "2026-11-09T12:00:01.000Z"),
        ("not-seen", "2026-11-09T12:00:02.000Z"),
        ("unconfirmed", "2026-11-09T12:00:03.000Z"),
        ("confirmed", "2026-11-09T12:00:04.000Z"),
    ]


def test_a_mismatch_observation_carries_its_read_time(monkeypatch):
    nodes(monkeypatch, {A: send_block(payee="nano_1someoneelse"), B: send_block()})
    with pytest.raises(Mismatch) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=clock_at("12:00:05"))
    assert [(o.state, o.to_dict()["read_at"]) for o in caught.value.observations] == [
        ("mismatch", "2026-11-09T12:00:05.000Z"), ("not-asked", None),
    ]


def test_not_seen_at_12_00_and_at_12_30_are_different_records(monkeypatch):
    """The same node, the same "not seen", read half an hour apart: the stored
    records differ by that node's read_at. `==` ignores read_at on purpose (see
    `Corroboration`), so the JSON, not equality, is what tells their ages apart;
    the pinned node_states_sha256 hashes the state vocabulary only, so it is the
    same for both and says nothing about when."""
    replies = {A: {"error": "Block not found"}, B: {"error": "Block not found"}}
    nodes(monkeypatch, replies)
    early = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=clock_at("12:00:00", "12:00:00"))
    nodes(monkeypatch, replies)
    late = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=clock_at("12:30:00", "12:30:00"))

    early_record, late_record = json.loads(early.to_json()), json.loads(late.to_json())
    assert early_record["observations"][0] == {
        "ask_index": 0, "rpc_url": A, "state": "not-seen", "read_at": "2026-11-09T12:00:00.000Z",
        "attempted_at": "2026-11-09T12:00:00.000Z", "returned_at": "2026-11-09T12:00:00.000Z", "detail": "",
    }
    assert late_record["observations"][0] == {
        "ask_index": 0, "rpc_url": A, "state": "not-seen", "read_at": "2026-11-09T12:30:00.000Z",
        "attempted_at": "2026-11-09T12:30:00.000Z", "returned_at": "2026-11-09T12:30:00.000Z", "detail": "",
    }
    assert early.to_json() != late.to_json()
    assert early == late and hash(early) == hash(late)
    assert early_record["node_states_sha256"] == late_record["node_states_sha256"]


@pytest.mark.parametrize("state", ["confirmed", "unconfirmed", "not-seen", "unreadable", "mismatch"])
def test_an_asked_observation_with_no_read_time_is_refused(state):
    """A node that was asked was read at some moment; a record of it with no
    moment cannot say how old its answer is, so it cannot be made."""
    error = {"error_kind": "OSError", "error_message": "timed out"} if state == "unreadable" else {}
    with pytest.raises(ValueError, match="read_at"):
        nano_quorum.Observation(A, state, "", **error)


@pytest.mark.parametrize("read_at", ["12:00", "2026-11-09T12:00:00", "2026-11-09T14:00:00.000+02:00", "soon"])
def test_an_asked_observation_read_time_must_be_utc_iso_8601(read_at):
    with pytest.raises(ValueError, match="read_at"):
        nano_quorum.Observation(A, "not-seen", read_at)


# --- each asked node says when its request started and when the answer came back -------


def seconds_clock(*seconds):
    """A clock returning 2026-11-09T12:00:SS UTC for each given second, one per call."""
    from datetime import datetime, timezone

    queue = [datetime(2026, 11, 9, 12, 0, s, tzinfo=timezone.utc) for s in seconds]
    return lambda: queue.pop(0)


def at(second):
    return "2026-11-09T12:00:%02d.000Z" % second


def test_each_asked_node_records_when_it_was_attempted_and_when_it_returned(monkeypatch):
    """A errors, B answers "no such block", C confirms, D confirms: quorum at D,
    E never asked. Each asked node's request start and return are written; the
    unreadable one returned nothing, the not-asked one was never attempted."""
    nodes(monkeypatch, {
        A: OSError("timed out"), B: {"error": "Block not found"}, C: send_block(), D: send_block(),
    })
    out = verify_corroborated(
        HASH, ONE_XNO, PAYEE, [A, B, C, D, E], clock=seconds_clock(1, 6, 7, 8, 10, 11, 12, 14),
    )
    record = json.loads(out.to_json())
    assert [
        (o["state"], o["attempted_at"], o["returned_at"], o["read_at"]) for o in record["observations"]
    ] == [
        ("unreadable", at(1), None, at(6)),
        ("not-seen", at(7), at(8), at(8)),
        ("confirmed", at(10), at(11), at(11)),
        ("confirmed", at(12), at(14), at(14)),
        ("not-asked", None, None, None),
    ]


@pytest.mark.parametrize("state, kwargs, match", [
    ("unreadable", {"returned_at": at(2), "error_kind": "OSError"}, "returned_at"),
    ("not-seen", {"attempted_at": at(1), "returned_at": at(3)}, "must equal read_at"),
    ("not-seen", {"attempted_at": at(5), "returned_at": at(2)}, "after read_at"),
    ("not-seen", {"attempted_at": at(1)}, "returned_at"),
    ("not-seen", {"attempted_at": "12:00", "returned_at": at(2)}, "attempted_at"),
])
def test_attempt_and_return_times_that_contradict_the_read_are_refused(state, kwargs, match):
    with pytest.raises(ValueError, match=match):
        nano_quorum.Observation(A, state, at(2), **kwargs)


# The "exhausted" stop reason as /4 and /5 wrote it, before it named `permanent`.
EXHAUSTED_4_5 = (
    "every configured endpoint was asked and fewer than k reported the same confirmed "
    "send: the receipt is unsettled (ask again), or NotCorroborated is raised when fewer "
    "than k answered at all"
)
STOP_REASONS_SHA256_4_5 = "10cd1fcb6b1e1d6d8c3669184a2be0d47697364bd6b13b246ad33cae8c1e1342"


def as_schema_4_or_5(record, schema):
    """`record` as 2.0.0 (/5) or /4 wrote it: the old stop-reason table, no "permanent"."""
    record = json.loads(json.dumps(record))
    record["schema"] = schema
    record["stop_reasons"]["exhausted"] = EXHAUSTED_4_5
    record["stop_reasons_sha256"] = STOP_REASONS_SHA256_4_5
    del record["permanent"]
    return record


def test_the_record_with_permanent_is_schema_6(monkeypatch):
    """The record gained "permanent", and the "exhausted" stop reason now says a
    permanent receipt is not asked again, so the schema string says so and the
    stop-reason table is re-pinned (deliberately: 10cd1fcb... -> 13bdc8e3...; 2.1.0 drafts pinned 9a507588... and 0eb556db...).
    The node-state pin is the one /3 pinned, so the same record relabelled /3
    still reads as that vocabulary; relabelled /4 or /5 it carries the wrong
    stop-reason table, and under any other schema it does not read at all."""
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    record = json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).to_json())
    assert record["schema"] == "nano_quorum.corroboration/6"
    assert nano_quorum.verify_receipt_vocabulary(record) is True
    assert record["node_states_sha256"] == "3db25e35737038c4d04d16d1306184d7b70746ab726794e6473bf4c51ad4448c"
    assert record["stop_reasons_sha256"] == "13bdc8e3ab54f16522906faf6afb2e75868f4a4e1365523d1958d18617c646c7"
    record["schema"] = "nano_quorum.corroboration/3"
    # Relabelled /3 it still carries the /6-only "permanent" key, so it does not
    # read as /3; without that key it does.
    assert nano_quorum.verify_receipt_vocabulary(record) is False
    permanent = record.pop("permanent")
    assert nano_quorum.verify_receipt_vocabulary(record) is True
    record["permanent"] = permanent
    for other in ("nano_quorum.corroboration/4", "nano_quorum.corroboration/5",
                  "nano_quorum.corroboration/2", "nano_quorum.corroboration/7", "", None, 6):
        record["schema"] = other
        assert nano_quorum.verify_receipt_vocabulary(record) is False


@pytest.mark.parametrize("schema", ["nano_quorum.corroboration/4", "nano_quorum.corroboration/5"])
def test_a_stored_schema_4_or_5_receipt_still_verifies_with_its_own_stop_reasons(monkeypatch, schema):
    """A /5 receipt 2.0.0 wrote carries the stop-reason table it pinned; it still
    reads as /5 (and /4), and not as /6, whose table is a different one."""
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    record = as_schema_4_or_5(
        json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).to_json()), schema)
    assert nano_quorum.node_states_sha256(record["stop_reasons"]) == STOP_REASONS_SHA256_4_5
    assert nano_quorum.verify_receipt_vocabulary(record) is True
    record["schema"] = "nano_quorum.corroboration/6"
    assert nano_quorum.verify_receipt_vocabulary(record) is False


# A receipt exactly as main (schema /3) wrote it: verify_corroborated on main
# 42908a4 with two confirming nodes and a one-read-per-node clock.
MAIN_SCHEMA_3_RECORD = pathlib.Path(__file__).resolve().parent / "fixtures" / "receipt_main_schema3.json"


def test_a_stored_schema_3_receipt_from_main_still_verifies():
    """The node-state vocabulary and its hash are unchanged since /3, so a /3
    receipt main wrote still validates, from its text and from its dict."""
    text = MAIN_SCHEMA_3_RECORD.read_text()
    record = json.loads(text)
    assert record["schema"] == "nano_quorum.corroboration/3"
    assert "stop_reasons" not in record
    assert nano_quorum.verify_receipt_vocabulary(text) is True
    assert nano_quorum.verify_receipt_vocabulary(record) is True


@pytest.mark.parametrize("schema", [
    "nano_quorum.corroboration/2", "nano_quorum.corroboration/7", "nano_quorum.corroboration/30",
    "nano_quorum.corroboration/3 ", "other/3", None, 3,
])
def test_a_schema_3_receipt_under_an_unknown_schema_is_refused(schema):
    record = json.loads(MAIN_SCHEMA_3_RECORD.read_text())
    record["schema"] = schema
    assert nano_quorum.verify_receipt_vocabulary(record) is False
    del record["schema"]
    assert nano_quorum.verify_receipt_vocabulary(record) is False


@pytest.mark.parametrize("edit", ["meaning", "extra-state", "dropped-state", "hash", "no-hash", "no-table"])
def test_a_schema_3_receipt_with_an_altered_vocabulary_is_refused(edit):
    record = json.loads(MAIN_SCHEMA_3_RECORD.read_text())
    table = record["node_states"]
    if edit == "meaning":
        table["confirmed"] += " (edited)"
    elif edit == "extra-state":
        table["paid-maybe"] = "the node said probably"
    elif edit == "dropped-state":
        del table["not-asked"]
    elif edit == "hash":
        record["node_states_sha256"] = "0" * 64
    elif edit == "no-hash":
        del record["node_states_sha256"]
    else:
        del record["node_states"]
    assert nano_quorum.verify_receipt_vocabulary(record) is False
    if edit in ("meaning", "extra-state", "dropped-state"):
        # Re-hashing the edited table so the record agrees with itself is not enough:
        # it must still hash to the pinned vocabulary.
        record["node_states_sha256"] = nano_quorum.node_states_sha256(table)
        assert nano_quorum.verify_receipt_vocabulary(record) is False


@pytest.mark.parametrize("schema", [
    "nano_quorum.corroboration/4", "nano_quorum.corroboration/5", "nano_quorum.corroboration/6",
])
def test_a_schema_4_or_5_receipt_still_needs_its_stop_reasons_table(monkeypatch, schema):
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    record = json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).to_json())
    if schema != "nano_quorum.corroboration/6":
        record = as_schema_4_or_5(record, schema)
    assert nano_quorum.verify_receipt_vocabulary(record) is True
    record["stop_reasons"]["quorum-reached"] += " (edited)"
    assert nano_quorum.verify_receipt_vocabulary(record) is False
    del record["stop_reasons"]
    assert nano_quorum.verify_receipt_vocabulary(record) is False


def one_read_per_node_clock(*moments):
    """A main-era test clock: one moment per node asked, then StopIteration."""
    from datetime import datetime, timezone

    return iter([datetime(2026, 11, 9, 12, 0, s, tzinfo=timezone.utc) for s in moments]).__next__


def test_a_one_read_per_node_clock_settles_as_on_main(monkeypatch):
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=one_read_per_node_clock(1, 2))
    assert out.receipt.settled is True
    assert out.agreed == (A, B)
    # The clock ran dry on B's attempt read: B reuses the last moment given.
    assert [(o.attempted_at, o.read_at, o.returned_at) for o in out.observations] == [
        ("2026-11-09T12:00:01.000Z", "2026-11-09T12:00:02.000Z", "2026-11-09T12:00:02.000Z"),
        ("2026-11-09T12:00:02.000Z", "2026-11-09T12:00:02.000Z", "2026-11-09T12:00:02.000Z"),
    ]
    assert nano_quorum.verify_receipt_vocabulary(out.to_json()) is True


def test_a_clock_that_runs_out_on_the_return_read_reuses_the_attempt(monkeypatch):
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=one_read_per_node_clock(1, 2, 3))
    assert out.receipt.settled is True
    assert [(o.attempted_at, o.returned_at) for o in out.observations] == [
        ("2026-11-09T12:00:01.000Z", "2026-11-09T12:00:02.000Z"),
        ("2026-11-09T12:00:03.000Z", "2026-11-09T12:00:03.000Z"),
    ]


def test_a_one_read_per_node_clock_keeps_every_verdict(monkeypatch):
    """Unsettled, not corroborated and a disagreement come out as with a fresh clock."""
    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=one_read_per_node_clock(1, 2))
    assert out.receipt.settled is False
    assert [o.state for o in out.observations] == ["not-seen", "unconfirmed"]
    nodes(monkeypatch, {A: OSError("refused"), B: send_block()})
    with pytest.raises(NotCorroborated):
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=one_read_per_node_clock(1, 2))
    nodes(monkeypatch, {A: send_block(), B: send_block(amount=ONE_XNO + 1)})
    with pytest.raises(Mismatch):
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    with pytest.raises(Mismatch):
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=one_read_per_node_clock(1, 2))


def test_a_clock_that_gives_no_moment_at_all_still_raises(monkeypatch):
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    with pytest.raises(StopIteration):
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=one_read_per_node_clock())


@pytest.mark.parametrize("name", ["attempted_at", "returned_at"])
def test_a_not_asked_node_has_no_attempt_or_return_time(name):
    with pytest.raises(ValueError, match="never asked"):
        nano_quorum.Observation(A, "not-asked", "", **{name: at(1)})


# --- the record says why the loop stopped, and the k of n in force ---------------------


def test_a_settled_receipt_says_the_quorum_was_reached_at_k_of_n(monkeypatch):
    """Two of three agree; the record says so, with the rule, and a reader can
    re-run the decision from the record alone."""
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], clock=ticking_clock(1, 2))
    record = json.loads(out.to_json())
    assert record["stop"] == {"reason": "quorum-reached", "quorum": {"k": 2, "n": 3}, "at": at(2)}
    assert out.stop == nano_quorum.Stop("quorum-reached", 2, 3, at(2))
    # The decision again, from the record alone.
    confirmed = [o for o in record["observations"] if o["state"] == "confirmed"]
    assert len(confirmed) >= record["stop"]["quorum"]["k"]
    assert len(record["observations"]) == record["stop"]["quorum"]["n"]
    assert confirmed[-1]["read_at"] == record["stop"]["at"]
    assert [o["state"] for o in record["observations"][len(confirmed):]] == ["not-asked"]


def test_an_unsettled_receipt_says_every_endpoint_was_asked(monkeypatch):
    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false"), C: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], agree=2, clock=ticking_clock(1, 2, 3))
    assert out.receipt.settled is False
    assert json.loads(out.to_json())["stop"] == {
        "reason": "exhausted", "quorum": {"k": 2, "n": 3}, "at": at(3),
    }


def test_a_mismatch_says_the_check_stopped_on_it(monkeypatch):
    nodes(monkeypatch, {A: send_block(), B: send_block(amount=ONE_XNO - 1)})
    with pytest.raises(Mismatch) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], agree=3, clock=ticking_clock(1, 2))
    assert caught.value.stop.to_dict() == {"reason": "mismatch", "quorum": {"k": 3, "n": 3}, "at": at(2)}


def test_a_disagreement_says_the_check_stopped_on_it(monkeypatch):
    nodes(monkeypatch, {A: send_block(height=7), B: send_block(height=8)})
    with pytest.raises(Disagreement) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], clock=ticking_clock(1, 2))
    assert caught.value.stop == nano_quorum.Stop("disagreement", 2, 3, at(2))


def test_too_few_answers_says_every_endpoint_was_asked(monkeypatch):
    nodes(monkeypatch, {A: OSError("refused"), B: send_block(), C: OSError("timed out")})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], clock=ticking_clock(1, 2, 3))
    assert caught.value.stop == nano_quorum.Stop("exhausted", 2, 3, at(3))


def test_the_stop_vocabulary_is_the_real_exit_paths_pinned_in_the_record(monkeypatch):
    """Four ways the loop ends, no deadline or budget (the code has none), and
    the table is pinned by hash like the node states."""
    assert list(nano_quorum.STOP_REASONS) == ["quorum-reached", "exhausted", "mismatch", "disagreement"]
    assert nano_quorum.node_states_sha256(nano_quorum.STOP_REASONS) == nano_quorum.STOP_REASONS_SHA256
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    record = json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).to_json())
    assert record["stop_reasons"] == nano_quorum.STOP_REASONS
    assert record["stop_reasons_sha256"] == nano_quorum.STOP_REASONS_SHA256
    assert nano_quorum.verify_receipt_vocabulary(record) is True
    edited = json.loads(json.dumps(record))
    edited["stop_reasons"]["exhausted"] = "gave up"
    assert nano_quorum.verify_receipt_vocabulary(edited) is False
    with pytest.raises(AssertionError, match="STOP_REASONS"):
        nano_quorum._check_vocabulary_pin(edited["stop_reasons"], nano_quorum.STOP_REASONS_SHA256, "STOP_REASONS")


@pytest.mark.parametrize("args, match", [
    (("deadline", 2, 3, "2026-11-09T12:00:00.000Z"), "unknown stop reason"),
    (("exhausted", 4, 3, "2026-11-09T12:00:00.000Z"), "cannot be met"),
    (("exhausted", 2, 3, "12:00"), "UTC"),
])
def test_a_stop_that_is_not_a_real_exit_is_refused(args, match):
    with pytest.raises(ValueError, match=match):
        nano_quorum.Stop(*args)


# --- ask_again says from when, not only whether ----------------------------------------


def test_an_unsettled_receipt_says_when_to_ask_again(monkeypatch):
    """not_before is the moment the check stopped plus the configured delay; the
    boolean ask_again is kept beside it."""
    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=ticking_clock(1, 2), retry_after=30)
    record = json.loads(out.to_json())
    assert record["ask_again"] is True
    assert record["stop"]["at"] == at(2)
    assert record["ask_again_not_before"] == at(32)
    assert record["retry_after_s"] == 30
    assert out.not_before == at(32)


def test_with_no_delay_configured_ask_again_is_not_before_the_stop(monkeypatch):
    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    record = json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=ticking_clock(1, 2)).to_json())
    assert record["ask_again_not_before"] == record["stop"]["at"] == at(2)
    assert record["retry_after_s"] == 0


def test_a_settled_receipt_has_no_time_to_ask_again(monkeypatch):
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    record = json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], retry_after=30).to_json())
    assert record["ask_again"] is False
    assert record["ask_again_not_before"] is None


def test_not_corroborated_says_when_to_ask_again(monkeypatch):
    nodes(monkeypatch, {A: OSError("refused"), B: OSError("refused")})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], clock=ticking_clock(1, 2), retry_after=1.5)
    assert caught.value.not_before == "2026-11-09T12:00:03.500Z"


@pytest.mark.parametrize("delay, error", [
    (-1, ValueError), (float("nan"), ValueError), (float("inf"), ValueError),
    (10**9 + 1, ValueError), pytest.param(10**400, ValueError, id="10**400"),
    pytest.param(-(10**400), ValueError, id="-10**400"), (True, TypeError), ("30", TypeError),
])
def test_a_retry_delay_that_is_not_a_time_is_refused_before_any_call(monkeypatch, delay, error):
    nodes(monkeypatch, {})
    # "seconds" is in both refusals, and not in Python's own "unexpected keyword" error.
    with pytest.raises(error, match="retry_after must be a .*seconds"):
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], retry_after=delay)


# --- the amount is the hashed balances' difference, not a node's word ------------------


def _send_after(previous_contents, balance_raw, amount_raw):
    """A confirmed state send to HOLDER after `previous_contents`, leaving `balance_raw`.

    The node says it moved `amount_raw`. Returns (reply, its hash, the hash of
    the block before it). Nothing is registered in PREVIOUS: the endpoints of
    these tests serve the block before it themselves, honestly or not.
    """
    from nano_settlement_verify.five_fields import block_hash_of

    payer = previous_contents["account"]
    before = block_hash_of(previous_contents)
    contents = {
        "type": "state",
        "account": payer,
        "previous": before,
        "representative": payer,
        "balance": str(balance_raw),
        "link": nano_settlement_verify.public_key_from_address(HOLDER).hex().upper(),
        "link_as_account": HOLDER,
    }
    reply = {
        "block_account": payer,
        "amount": str(amount_raw),
        "height": "7",
        "confirmed": "true",
        "subtype": "send",
        "contents": contents,
    }
    return reply, block_hash_of(contents), before


def _state_block(balance_raw, seed="33" * 32):
    payer = _key_address(bytes(range(1, 33)))
    return {
        "type": "state",
        "account": payer,
        "previous": seed,
        "representative": payer,
        "balance": str(balance_raw),
        "link": "00" * 32,
    }


def _chain(monkeypatch, served):
    """Wire `served[(endpoint, hash)]` as each endpoint's block_info answer; return the asks."""
    asked = []

    def post_json(rpc_url, payload):
        asked.append((rpc_url, payload["hash"]))
        reply = served[(rpc_url, payload["hash"])]
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr(nano_settlement_verify, "post_json", post_json)
    return asked


def _forged_previous(kind, previous_contents):
    """What two colluding nodes serve for the block before the send."""
    if kind == "the genuine block":
        return {"confirmed": "true", "subtype": "change", "contents": previous_contents}
    if kind == "a block that does not hash to previous":
        # The balance that would make their amount true, on contents that are not the block.
        return {"confirmed": "true", "subtype": "change",
                "contents": {**previous_contents, "balance": str(6 * ONE_XNO)}}
    if kind == "no block":
        return {"error": "Block not found"}
    raise AssertionError(kind)


@pytest.mark.parametrize("kind", [
    "the genuine block", "a block that does not hash to previous", "no block",
])
def test_two_colluding_nodes_forging_the_amount_do_not_settle(monkeypatch, kind):
    """The block H really moved 1 raw: the block before it left 5 XNO + 1 raw, H
    leaves 5 XNO. Two colluding nodes serve H's genuine, hashing contents and its
    genuine payee, but say it moved ONE_XNO - the amount is not in H's hash, so
    agreeing on it proved nothing. The amount is the hashed balances' difference:
    a previous block whose balance does not give ONE_XNO, one that does not hash
    to H's `previous`, or none at all, leaves the answer no witness, never one
    settled on the nodes' word."""
    previous_contents = _state_block(5 * ONE_XNO + 1)
    forged, asked, before = _send_after(previous_contents, 5 * ONE_XNO, ONE_XNO)
    previous = _forged_previous(kind, previous_contents)
    _chain(monkeypatch, {(A, asked): forged, (B, asked): forged,
                         (A, before): previous, (B, before): previous})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, ONE_XNO, HOLDER, [A, B])
    assert [o.state for o in caught.value.observations] == ["unreadable", "unreadable"]
    assert {o.error_kind for o in caught.value.observations} == {"UnboundAnswer"}
    assert set(caught.value.failures) == {A, B}
    if kind == "the genuine block":
        assert "hashed balances move 1" in caught.value.failures[A]


def test_a_genuine_send_with_its_previous_block_settles_for_the_balances_difference(monkeypatch):
    """The control: the block before H left 5 XNO + 7 raw, H leaves 2 XNO, both
    nodes say 3 XNO + 7 raw. Each node is asked for H's `previous` itself, after
    its answer about H, and the receipt is for exactly that difference."""
    amount = 3 * ONE_XNO + 7
    previous_contents = _state_block(5 * ONE_XNO + 7)
    reply, asked, before = _send_after(previous_contents, 2 * ONE_XNO, amount)
    previous = {"confirmed": "true", "subtype": "change", "contents": previous_contents}
    calls = _chain(monkeypatch, {(A, asked): reply, (B, asked): reply,
                                 (A, before): previous, (B, before): previous})
    out = verify_corroborated(asked, amount, HOLDER, [A, B])
    assert out.receipt.settled is True
    assert out.receipt.amount_raw == amount
    assert out.agreed == (A, B)
    assert calls == [(A, asked), (A, before), (B, asked), (B, before)]


def test_a_legacy_send_settles_for_the_difference_from_the_legacy_send_before_it(monkeypatch):
    """The same law for a legacy send: both balances are the hashed 32-hex fields."""
    reply = legacy_send_block()
    before = reply["contents"]["previous"]
    calls = _chain(monkeypatch, {(A, LEGACY_HASH): reply, (B, LEGACY_HASH): reply,
                                 (A, before): PREVIOUS[before], (B, before): PREVIOUS[before]})
    out = verify_corroborated(LEGACY_HASH, ONE_XNO, PAYEE, [A, B])
    assert out.receipt.settled is True
    assert out.receipt.amount_raw == ONE_XNO
    assert calls == [(A, LEGACY_HASH), (A, before), (B, LEGACY_HASH), (B, before)]


def test_the_two_new_refusals_are_exported():
    assert {"UnboundAnswer", "UnhashableContents"} <= set(nano_quorum.__all__)


# --- a send after a legacy open, receive or change block -----------------------------

# Live-network blocks, as rpc.nano.to served them (2026-11-21): the genesis open,
# and the legacy send after it (genesis account, height 2). The genesis open is a
# legacy block, which hashes no balance; it is the one whose balance is known
# anyway - the protocol's whole supply - so the send after it can be bound.
GENESIS_ACCOUNT = "nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3"
GENESIS_OPEN = {
    "block_account": GENESIS_ACCOUNT,
    "amount": "340282366920938463463374607431768211455",
    "height": "1",
    "confirmed": "true",
    "contents": {
        "type": "open",
        "source": "E89208DD038FBB269987689621D52292AE9C35941A7484756ECCED92A65093BA",
        "representative": GENESIS_ACCOUNT,
        "account": GENESIS_ACCOUNT,
    },
}
GENESIS_OPEN_HASH = "991CF190094C00F0B68E2E5F75F6BEE95A2E0BD93CEAA4A6734DB9F19B728948"
SECOND_GENESIS_BLOCK = "A170D51B94E00371ACE76E35AC81DC9405D5D04D4CEBC399AEACE07AE05DD293"
SECOND_GENESIS_PAYEE = "nano_13ezf4od79h1tgj9aiu4djzcmmguendtjfuhwfukhuucboua8cpoihmh8byo"
SECOND_GENESIS_AMOUNT = 3271945835778254456378601994536232802
SECOND_GENESIS_SEND = {
    "block_account": GENESIS_ACCOUNT,
    "amount": str(SECOND_GENESIS_AMOUNT),
    "height": "2",
    "confirmed": "true",
    "contents": {
        "type": "send",
        "previous": GENESIS_OPEN_HASH,
        "destination": SECOND_GENESIS_PAYEE,
        "balance": "FD89D89D89D89D89D89D89D89D89D89D",
    },
}


def test_the_live_genesis_blocks_hash_to_their_real_hashes():
    assert nano_quorum._legacy_hash_of(GENESIS_OPEN["contents"]) == GENESIS_OPEN_HASH
    assert _block_hash_of(SECOND_GENESIS_SEND["contents"]) == SECOND_GENESIS_BLOCK


def test_a_real_send_after_the_genesis_open_settles(monkeypatch):
    """Block A170D51B... settled before sparse answers stopped being witnesses; a
    send whose previous block is the legacy genesis open must still settle, for
    the amount the genesis supply less its hashed balance gives."""
    asked = SECOND_GENESIS_BLOCK
    _chain(monkeypatch, {(A, asked): SECOND_GENESIS_SEND, (B, asked): SECOND_GENESIS_SEND,
                         (A, GENESIS_OPEN_HASH): GENESIS_OPEN, (B, GENESIS_OPEN_HASH): GENESIS_OPEN})
    out = verify_corroborated(asked, SECOND_GENESIS_AMOUNT, SECOND_GENESIS_PAYEE, [A, B])
    assert out.receipt.settled is True
    assert out.receipt.amount_raw == SECOND_GENESIS_AMOUNT
    assert out.agreed == (A, B)


def test_the_genesis_send_claimed_for_another_amount_does_not_settle(monkeypatch):
    """The control: the genesis balance binds the amount, it does not wave it through."""
    forged = {**SECOND_GENESIS_SEND, "amount": str(SECOND_GENESIS_AMOUNT + 1)}
    asked = SECOND_GENESIS_BLOCK
    _chain(monkeypatch, {(A, asked): forged, (B, asked): forged,
                         (A, GENESIS_OPEN_HASH): GENESIS_OPEN, (B, GENESIS_OPEN_HASH): GENESIS_OPEN})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, SECOND_GENESIS_AMOUNT + 1, SECOND_GENESIS_PAYEE, [A, B])
    assert {o.error_kind for o in caught.value.observations} == {"UnboundAnswer"}


def _legacy_unsent(kind):
    """Contents of a legacy open, receive or change block (not genesis), and its hash.

    The hash is computed here, independently of the library: blake2b-256 of
    open (source, representative, account), receive (previous, source) or
    change (previous, representative).
    """
    import hashlib

    from nano_settlement_verify.five_fields import _address_of_key

    owner_key = bytes(range(1, 33))
    owner = _address_of_key(owner_key)
    contents, parts = {
        "open": ({"type": "open", "source": "44" * 32, "representative": owner, "account": owner},
                 (bytes.fromhex("44" * 32), owner_key, owner_key)),
        "receive": ({"type": "receive", "previous": "55" * 32, "source": "44" * 32},
                    (bytes.fromhex("55" * 32), bytes.fromhex("44" * 32))),
        "change": ({"type": "change", "previous": "55" * 32, "representative": owner},
                   (bytes.fromhex("55" * 32), owner_key)),
    }[kind]
    return contents, hashlib.blake2b(b"".join(parts), digest_size=32).hexdigest().upper()


@pytest.mark.parametrize("kind", ["open", "receive", "change"])
def test_a_send_after_a_legacy_block_is_refused_as_unbindable_not_as_forged(monkeypatch, kind):
    """A genuine legacy send whose previous block is a legacy open, receive or
    change block: that block hashes, so it is genuine, but it hashes no balance.
    The amount cannot be bound from the hash, so the answer is no witness - and
    the reason says so; it does not say the previous block failed to hash."""
    before_contents, before = _legacy_unsent(kind)
    contents = {"type": "send", "previous": before, "destination": PAYEE,
                "balance": format(5, "032X")}
    reply = {"amount": str(ONE_XNO), "height": "3", "confirmed": "true", "contents": contents}
    asked = _block_hash_of(contents)
    previous = {"confirmed": "true", "contents": before_contents}
    _chain(monkeypatch, {(A, asked): reply, (B, asked): reply,
                         (A, before): previous, (B, before): previous})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, ONE_XNO, PAYEE, [A, B])
    assert {o.error_kind for o in caught.value.observations} == {"UnbindableAmount"}
    why = caught.value.failures[A]
    assert f"is a legacy {kind} block" in why
    assert "amount cannot be bound from the hash" in why
    assert "does not hash" not in why


def _send_after_legacy_receive(monkeypatch, not_seen_on=()):
    """A genuine legacy send after a (non-genesis) legacy receive.

    Served by A and B, except that the endpoints in `not_seen_on` answer that
    they have no such block; C is wired only when it is one of them.
    """
    before_contents, before = _legacy_unsent("receive")
    contents = {"type": "send", "previous": before, "destination": PAYEE,
                "balance": format(5, "032X")}
    reply = {"amount": str(ONE_XNO), "height": "3", "confirmed": "true", "contents": contents}
    asked = _block_hash_of(contents)
    previous = {"confirmed": "true", "contents": before_contents}
    served = {(A, asked): reply, (B, asked): reply, (A, before): previous, (B, before): previous}
    for url in not_seen_on:
        served[(url, asked)] = {"error": "Block not found"}
    _chain(monkeypatch, served)
    return asked


def test_a_send_after_a_legacy_block_is_permanent_and_says_do_not_retry(monkeypatch):
    """Block 18563C81... settled on its node's word before 2.1.0 and this version
    cannot settle it: its previous block is fixed by its hash, so asking again cannot
    help. The refusal says so - `permanent`, no `not_before` - and its message
    does not claim that nobody answered, since both endpoints answered confirmed."""
    asked = _send_after_legacy_receive(monkeypatch)
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, ONE_XNO, PAYEE, [A, B], retry_after=30)
    out = caught.value
    assert out.permanent is True
    assert out.not_before is None
    assert out.witnessless == 2
    assert out.answered == 0
    text = str(out)
    assert "PERMANENT" in text and "do not retry" in text
    assert "0 of 2 endpoints answered," not in text
    assert "2 more answered confirmed" in text
    assert "(permanent: this version cannot bind it from any node, do not retry)" in out.failures[A]


def test_one_endpoint_showing_the_legacy_previous_makes_the_unsettled_receipt_permanent(monkeypatch):
    """With a third endpoint that has not seen the block, enough endpoints answered,
    so an unsettled Corroboration comes back instead - and it says permanent too."""
    asked = _send_after_legacy_receive(monkeypatch, not_seen_on=(B, C))
    out = verify_corroborated(asked, ONE_XNO, PAYEE, [A, B, C], retry_after=30)
    assert out.receipt.settled is False
    assert out.permanent is True
    assert out.not_before is None


def test_a_permanent_unsettled_record_says_permanent_and_keeps_ask_again_true(monkeypatch):
    """The stored record of a permanent unsettled receipt says so in itself:
    "permanent" true (do not retry) and "ask_again_not_before" null, while
    "ask_again" stays true exactly because it is unsettled - so a /5 reader that
    serves when neither "refusal" nor "ask_again" is set holds it. It is still
    no refusal, and its vocabulary still verifies."""
    asked = _send_after_legacy_receive(monkeypatch, not_seen_on=(B, C))
    record = json.loads(verify_corroborated(asked, ONE_XNO, PAYEE, [A, B, C], retry_after=30).to_json())
    assert record["settled"] is False
    assert record["refusal"] is False
    assert record["permanent"] is True
    assert record["ask_again"] is True
    assert record["ask_again_not_before"] is None
    assert record["stop"]["reason"] == "exhausted"
    assert nano_quorum.verify_receipt_vocabulary(record) is True


def test_an_ordinary_unsettled_record_is_not_permanent_and_says_ask_again(monkeypatch):
    """The control: an unsettled receipt nobody showed to be unbindable is a
    retry, and its record says so; a settled one is neither."""
    nodes(monkeypatch, {A: send_block(), B: send_block(confirmed="false"), C: OSError("refused")})
    record = json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], retry_after=30).to_json())
    assert record["settled"] is False
    assert record["permanent"] is False
    assert record["ask_again"] is True
    assert record["ask_again_not_before"] is not None
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    record = json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).to_json())
    assert record["settled"] is True
    assert record["permanent"] is False
    assert record["ask_again"] is False


def test_the_exhausted_stop_reason_keeps_ask_again_true_and_says_permanent_is_do_not_retry():
    text = nano_quorum.STOP_REASONS["exhausted"]
    assert "ask_again is true" in text
    assert "never serve" in text
    assert "permanent is also true" in text
    assert "do not retry" in text
    assert "ask_again is false" not in text


def test_an_ordinary_not_corroborated_is_not_permanent_and_keeps_its_message(monkeypatch):
    """The control: endpoints that gave nothing are a retry, as before."""
    nodes(monkeypatch, {A: OSError("refused"), B: OSError("refused")})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B], retry_after=30)
    assert caught.value.permanent is False
    assert caught.value.witnessless == 0
    assert caught.value.not_before is not None
    assert str(caught.value).startswith("0 of 2 endpoints answered, 2 needed to agree (")


def test_a_bindable_refusal_is_not_permanent(monkeypatch):
    """A previous block that does not hash is a node's fault, not the block's: retry."""
    before_contents, before = _legacy_unsent("receive")
    contents = {"type": "send", "previous": before, "destination": PAYEE,
                "balance": format(5, "032X")}
    reply = {"amount": str(ONE_XNO), "height": "3", "confirmed": "true", "contents": contents}
    asked = _block_hash_of(contents)
    altered = {"confirmed": "true", "contents": {**before_contents, "source": "66" * 32}}
    _chain(monkeypatch, {(A, asked): reply, (B, asked): reply,
                         (A, before): altered, (B, before): altered})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, ONE_XNO, PAYEE, [A, B])
    assert caught.value.permanent is False
    assert caught.value.not_before is not None
    assert {o.error_kind for o in caught.value.observations} == {"UnboundAnswer"}


def test_a_legacy_open_on_the_genesis_account_that_is_not_the_genesis_open_is_unbindable(monkeypatch):
    """The genesis exception is matched by the recomputed hash, never by the
    account: another legacy open naming the genesis account hashes no balance,
    and taking the whole supply as its balance would bind any amount at all."""
    import hashlib

    from nano_settlement_verify.five_fields import public_key_from_address

    key = public_key_from_address(GENESIS_ACCOUNT)
    fake_open = {"type": "open", "source": "44" * 32, "representative": GENESIS_ACCOUNT,
                 "account": GENESIS_ACCOUNT}
    before = hashlib.blake2b(bytes.fromhex("44" * 32) + key + key,
                             digest_size=32).hexdigest().upper()
    assert before != GENESIS_OPEN_HASH
    balance = 5
    claimed = 2**128 - 1 - balance
    contents = {"type": "send", "previous": before, "destination": PAYEE,
                "balance": format(balance, "032X")}
    reply = {"block_account": GENESIS_ACCOUNT, "amount": str(claimed), "height": "2",
             "confirmed": "true", "contents": contents}
    asked = _block_hash_of(contents)
    previous = {"block_account": GENESIS_ACCOUNT, "confirmed": "true", "contents": fake_open}
    _chain(monkeypatch, {(A, asked): reply, (B, asked): reply,
                         (A, before): previous, (B, before): previous})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, claimed, PAYEE, [A, B])
    assert {o.error_kind for o in caught.value.observations} == {"UnbindableAmount"}
    assert "is a legacy open block" in caught.value.failures[A]


def test_a_legacy_previous_block_that_does_not_hash_is_still_refused_as_not_hashing(monkeypatch):
    """The control: a legacy block whose contents were altered is not the previous block."""
    before_contents, before = _legacy_unsent("receive")
    contents = {"type": "send", "previous": before, "destination": PAYEE,
                "balance": format(5, "032X")}
    reply = {"amount": str(ONE_XNO), "height": "3", "confirmed": "true", "contents": contents}
    asked = _block_hash_of(contents)
    altered = {"confirmed": "true", "contents": {**before_contents, "source": "66" * 32}}
    _chain(monkeypatch, {(A, asked): reply, (B, asked): reply,
                         (A, before): altered, (B, before): altered})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, ONE_XNO, PAYEE, [A, B])
    assert "does not hash to" in caught.value.failures[A]


def test_a_previous_block_on_another_account_is_not_this_sends_balance(monkeypatch):
    """Forgery: a state send on chain X whose `previous` is a block on chain Y.
    Both blocks hash, and Y's balance less the send's gives exactly the amount
    the nodes claim - but Y's balance is not X's, so nothing is bound."""
    from nano_settlement_verify.five_fields import _address_of_key, block_hash_of

    other_chain = {**_state_block(6 * ONE_XNO), "account": _address_of_key(_STRANGER_KEY),
                   "representative": _address_of_key(_STRANGER_KEY)}
    before = block_hash_of(other_chain)
    payer = _key_address(bytes(range(1, 33)))
    contents = {
        "type": "state",
        "account": payer,
        "previous": before,
        "representative": payer,
        "balance": str(5 * ONE_XNO),
        "link": nano_settlement_verify.public_key_from_address(HOLDER).hex().upper(),
        "link_as_account": HOLDER,
    }
    forged = {"block_account": payer, "amount": str(ONE_XNO), "height": "7",
              "confirmed": "true", "subtype": "send", "contents": contents}
    asked = block_hash_of(contents)
    previous = {"confirmed": "true", "subtype": "change", "contents": other_chain}
    _chain(monkeypatch, {(A, asked): forged, (B, asked): forged,
                         (A, before): previous, (B, before): previous})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, ONE_XNO, HOLDER, [A, B])
    assert [o.state for o in caught.value.observations] == ["unreadable", "unreadable"]
    assert {o.error_kind for o in caught.value.observations} == {"UnboundAnswer"}
    assert "is on account" in caught.value.failures[A]


def _ed_keypair(seed: bytes):
    """A test-only ed25519/blake2b key (it holds nothing): (scalar, prefix, public key)."""
    import hashlib

    from nano_settlement_verify import offline as off

    d = hashlib.blake2b(seed, digest_size=64).digest()
    a = int.from_bytes(d[:32], "little")
    a = (a & ((1 << 254) - 8)) | (1 << 254)
    x, y, z, _ = off._mul(a, off._BASE)
    zi = pow(z, off.P - 2, off.P)
    x, y = x * zi % off.P, y * zi % off.P
    return a, d[32:], (y | ((x & 1) << 255)).to_bytes(32, "little")


def _ed_sign(seed: bytes, block_hash: str) -> str:
    """The signature of `block_hash` by the test key `seed`, as Nano block contents carry it."""
    import hashlib

    from nano_settlement_verify import offline as off

    def h(*parts):
        return int.from_bytes(hashlib.blake2b(b"".join(parts), digest_size=64).digest(), "little")

    a, prefix, pub = _ed_keypair(seed)
    msg = bytes.fromhex(block_hash)
    r = h(prefix, msg) % off.L
    x, y, z, _ = off._mul(r, off._BASE)
    zi = pow(z, off.P - 2, off.P)
    x, y = x * zi % off.P, y * zi % off.P
    big_r = (y | ((x & 1) << 255)).to_bytes(32, "little")
    s = (r + h(big_r, pub, msg) % off.L * a) % off.L
    return (big_r + s.to_bytes(32, "little")).hex().upper()


def _state_send_after_legacy_send(monkeypatch, signer_seed, sign=True):
    """A state send on chain X whose previous block is a legacy send signed by `signer_seed`.

    X is the key of seed b"chain X". The legacy send leaves 6 XNO, the state
    send 5, so the hashed balances move exactly the 1 XNO both nodes claim,
    whichever chain the legacy send is on.
    """
    from nano_settlement_verify.five_fields import block_hash_of

    payer = _key_address(_ed_keypair(b"chain X")[2])
    legacy = {"type": "send", "previous": "77" * 32,
              "destination": _key_address(bytes.fromhex("EE" * 32)),
              "balance": format(6 * ONE_XNO, "032X")}
    before = block_hash_of(legacy)
    if sign:
        legacy["signature"] = _ed_sign(signer_seed, before)
    contents = {
        "type": "state",
        "account": payer,
        "previous": before,
        "representative": payer,
        "balance": str(5 * ONE_XNO),
        "link": nano_settlement_verify.public_key_from_address(HOLDER).hex().upper(),
        "link_as_account": HOLDER,
    }
    reply = {"block_account": payer, "amount": str(ONE_XNO), "height": "7",
             "confirmed": "true", "subtype": "send", "contents": contents}
    asked = block_hash_of(contents)
    # The nodes say the legacy send is on X: that is only their word.
    previous = {"block_account": payer, "confirmed": "true", "contents": legacy}
    _chain(monkeypatch, {(A, asked): reply, (B, asked): reply,
                         (A, before): previous, (B, before): previous})
    return asked


def test_a_state_send_after_a_legacy_send_on_another_chain_does_not_settle(monkeypatch):
    """Forgery: a state send on chain X whose `previous` is a legacy send on chain
    Y. A legacy send hashes no account, so the hashed-account comparison has
    nothing to compare; the nodes call it X's. Its signature is Y's, so its
    balance is not X's and nothing is bound."""
    asked = _state_send_after_legacy_send(monkeypatch, b"chain Y")
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, ONE_XNO, HOLDER, [A, B])
    assert {o.error_kind for o in caught.value.observations} == {"UnboundAnswer"}
    assert "hashes no account" in caught.value.failures[A]
    assert caught.value.permanent is False


def test_a_state_send_after_an_unsigned_legacy_send_does_not_settle(monkeypatch):
    """With no signature, the legacy send's chain is only the node's word: refused."""
    asked = _state_send_after_legacy_send(monkeypatch, b"chain X", sign=False)
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, ONE_XNO, HOLDER, [A, B])
    assert "hashes no account" in caught.value.failures[A]


def test_a_state_send_after_its_own_chains_legacy_send_settles(monkeypatch):
    """The control: the first state block after an account's last legacy send,
    signed by that account's own key, binds its amount and settles."""
    asked = _state_send_after_legacy_send(monkeypatch, b"chain X")
    out = verify_corroborated(asked, ONE_XNO, HOLDER, [A, B])
    assert out.receipt.settled is True
    assert out.receipt.amount_raw == ONE_XNO


@pytest.mark.parametrize("error", [
    http.client.IncompleteRead(b"{\"conf", 40),
    http.client.BadStatusLine("garbage"),
])
def test_a_body_cut_short_is_an_unreadable_node_not_a_crash(monkeypatch, error):
    """http.client.HTTPException is not an OSError; a node whose reply is cut off
    mid-body is still a node that told us nothing, and the others still settle."""
    nodes(monkeypatch, {A: error, B: send_block(), C: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C])
    assert out.receipt.settled is True
    assert out.failed == (A,)
    assert out.agreed == (B, C)


def test_a_body_nested_too_deeply_to_parse_is_an_unreadable_node_not_a_crash(monkeypatch):
    """`json.loads` raises RecursionError (not ValueError) on a deeply nested
    body; that node told us nothing, and the others still settle."""
    def too_deep(payload):
        return json.loads("[" * 200000 + "]" * 200000)

    nodes(monkeypatch, {A: too_deep, B: send_block(), C: send_block()})
    out = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C])
    assert out.receipt.settled is True
    assert out.failed == (A,)
    assert out.observations[0].error_kind == "RecursionError"
    assert nano_quorum.post_json_failover([A, B], {"action": "block_info"})[1] == B


# --- a /5 reader never serves an unsettled /6 record -------------------------------------
#
# main's README promised "ask_again true exactly when unsettled", so a reader
# written against /5 may decide with `refusal ? refuse : ask_again ? retry : serve`.
# A draft of /6 wrote "ask_again": false for a permanent unsettled receipt, and
# that reader then SERVED it. Every unsettled shape must keep it from serving.


def _reader_of_schema_5(record):
    """A reader written against /5: it knows "refusal" and "ask_again", nothing else."""
    if record["refusal"]:
        return "refuse"
    if record["ask_again"]:
        return "retry"
    return "serve"


def _unsettled_records(monkeypatch):
    """One stored record of each unsettled shape the check returns, by name."""
    shapes = {}
    nodes(monkeypatch, {A: send_block(), B: send_block(confirmed="false"), C: OSError("refused")})
    shapes["unconfirmed"] = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B, C], retry_after=30)
    nodes(monkeypatch, {A: {"error": "Block not found"}, B: send_block(confirmed="false")})
    shapes["not_seen"] = verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B])
    reply, asked = state_send()
    nodes(monkeypatch, {A: sparse_send(reply), B: {"error": "Block not found"}, C: {"error": "Block not found"}})
    shapes["sparse"] = verify_corroborated(asked, ONE_XNO, HOLDER, [A, B, C])
    asked = _send_after_legacy_receive(monkeypatch, not_seen_on=(B, C))
    shapes["legacy_three"] = verify_corroborated(asked, ONE_XNO, PAYEE, [A, B, C], retry_after=30)
    return {name: json.loads(out.to_json()) for name, out in shapes.items()}


def test_a_schema_5_reader_never_serves_an_unsettled_record_permanent_or_not(monkeypatch):
    records = _unsettled_records(monkeypatch)
    assert records["legacy_three"]["permanent"] is True
    assert records["sparse"]["observations"][0]["error"]["kind"] == "UnhashableContents"
    for name, record in records.items():
        assert record["settled"] is False, name
        assert _reader_of_schema_5(record) != "serve", name
        assert record["ask_again"] is True, name
    # The control: a settled record is served.
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    settled = json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).to_json())
    assert _reader_of_schema_5(settled) == "serve"


def test_ask_again_is_unsettled_and_not_before_is_null_when_settled_or_permanent(monkeypatch):
    for name, record in _unsettled_records(monkeypatch).items():
        assert record["ask_again"] is (not record["settled"]), name
        assert (record["ask_again_not_before"] is None) is record["permanent"], name
    record = _unsettled_records(monkeypatch)["legacy_three"]
    assert record["permanent"] is True and record["ask_again_not_before"] is None


def test_replay_re_derives_the_retry_fields_and_does_not_trust_the_record(monkeypatch):
    """replay_receipt matches each untouched record, and catches any edit of
    "permanent", "ask_again" or "ask_again_not_before" the observations do not give."""
    records = _unsettled_records(monkeypatch)
    for name, record in records.items():
        assert nano_quorum.replay_receipt(record)["verdict"] == "match", (name, nano_quorum.replay_receipt(record))
    edits = {
        "legacy_three": [("permanent", False), ("ask_again", False),
                         ("ask_again_not_before", "2026-11-09T12:00:00.000Z")],
        "unconfirmed": [("permanent", True), ("ask_again", False), ("ask_again_not_before", None)],
        "sparse": [("permanent", True), ("ask_again_not_before", None)],
    }
    for name, changes in edits.items():
        for key, value in changes:
            tampered = json.loads(json.dumps(records[name]))
            tampered[key] = value
            out = nano_quorum.replay_receipt(tampered)
            assert out["verdict"] == "mismatch", (name, key)
            assert any(key in problem for problem in out["problems"]), (name, key, out["problems"])
    # A /6 record without "permanent" is no /6 record.
    missing = json.loads(json.dumps(records["legacy_three"]))
    del missing["permanent"]
    assert nano_quorum.replay_receipt(missing)["verdict"] == "mismatch"


@pytest.mark.parametrize("schema", ["nano_quorum.corroboration/4", "nano_quorum.corroboration/5"])
def test_a_schema_4_or_5_record_carrying_permanent_is_refused(monkeypatch, schema):
    """"permanent" is a /6 key: a record labelled /4 or /5 that carries it is not
    in that vocabulary, and does not replay; without it, it does both."""
    record = _unsettled_records(monkeypatch)["unconfirmed"]
    old = as_schema_4_or_5(record, schema)
    assert nano_quorum.verify_receipt_vocabulary(old) is True
    assert nano_quorum.replay_receipt(old)["verdict"] == "match"
    for value in (False, True):
        old["permanent"] = value
        assert nano_quorum.verify_receipt_vocabulary(old) is False
        assert nano_quorum.replay_receipt(old)["verdict"] == "mismatch"


# --- 2.1.0 settles where an answer that is no witness made 2.0.0 refuse ------------------


def test_a_sparse_answer_between_two_bound_answers_settles_where_2_0_0_disagreed(monkeypatch):
    """The README's sparse case, pinned. A and C answer in full, bound to the block,
    at height 7; B answers sparse, at height 8. 2.0.0 compared B's height with A's and
    raised `Disagreement`. 2.1.0 holds B as no witness (`UnhashableContents`), neither
    agreement nor disagreement, and settles on A and C."""
    reply, asked = state_send(height=7)
    sparse_at_8 = sparse_send({**reply, "height": "8"})
    assert sparse_at_8["height"] == "8"
    nodes(monkeypatch, {A: reply, B: sparse_at_8, C: reply})
    out = verify_corroborated(asked, ONE_XNO, HOLDER, [A, B, C], agree=2)
    assert out.receipt.settled is True
    assert out.receipt.height == 7
    assert out.agreed == (A, C)
    assert out.failed == (B,)
    assert [o.state for o in out.observations] == ["confirmed", "unreadable", "confirmed"]
    assert out.observations[1].error_kind == "UnhashableContents"


def test_two_sparse_answers_that_differ_from_each_other_are_no_disagreement(monkeypatch):
    """The README's case of two answers that are no witness, pinned. B answers sparse at
    height 8 and D sparse at height 9: 2.0.0 compared the two and raised
    `Disagreement`. 2.1.0 holds both as no witness, so with two bound answers
    beside them it settles on those two, and with only the two sparse answers the
    refusal becomes a hold: `NotCorroborated`, ask again, never a `Disagreement`."""
    D = "http://127.0.0.1:7074"
    reply, asked = state_send(height=7)
    sparse_at_8 = sparse_send({**reply, "height": "8"})
    sparse_at_9 = sparse_send({**reply, "height": "9"})
    nodes(monkeypatch, {B: sparse_at_8, D: sparse_at_9, A: reply, C: reply})
    out = verify_corroborated(asked, ONE_XNO, HOLDER, [B, D, A, C], agree=2)
    assert out.receipt.settled is True
    assert out.receipt.height == 7
    assert out.agreed == (A, C)
    assert out.failed == (B, D)
    assert [o.error_kind for o in out.observations[:2]] == ["UnhashableContents"] * 2

    nodes(monkeypatch, {B: sparse_at_8, D: sparse_at_9})
    with pytest.raises(NotCorroborated) as caught:
        verify_corroborated(asked, ONE_XNO, HOLDER, [B, D], agree=2)
    assert not isinstance(caught.value, Disagreement)
    assert caught.value.permanent is False
    assert caught.value.answered == 0
    assert [o.error_kind for o in caught.value.observations] == ["UnhashableContents"] * 2


def test_a_forged_block_account_between_two_bound_answers_settles_where_2_0_0_disagreed(monkeypatch):
    """The README's forged `block_account` case, pinned. A and C answer in full, bound to the block;
    B gives the same hashed contents but names another chain as `block_account`.
    2.0.0 saw two confirmed nodes naming different payers and raised `Disagreement`.
    2.1.0 holds B as no witness (`UnboundAnswer`) and settles on A and C."""
    from nano_settlement_verify.five_fields import _address_of_key

    reply, asked = state_send()
    forged = {**reply, "block_account": _address_of_key(_STRANGER_KEY)}
    nodes(monkeypatch, {A: reply, B: forged, C: reply})
    out = verify_corroborated(asked, ONE_XNO, HOLDER, [A, B, C], agree=2)
    assert out.receipt.settled is True
    assert out.agreed == (A, C)
    assert out.failed == (B,)
    assert [o.state for o in out.observations] == ["confirmed", "unreadable", "confirmed"]
    assert out.observations[1].error_kind == "UnboundAnswer"


def test_an_answer_with_a_forged_previous_between_two_bound_answers_settles_where_2_0_0_disagreed(monkeypatch):
    """The general rule the README states, pinned on the amount binding. A and C
    answer in full and serve the genuine previous block. B serves the same hashed
    contents at another height (8), and for the block before it contents that do
    not hash to `previous`. 2.0.0 never asked for the previous block and compared
    B's height with A's: `Disagreement`. 2.1.0 holds B as no witness
    (`UnboundAnswer`), not as a confirmed answer, and settles on A and C alone."""
    amount = 3 * ONE_XNO + 7
    previous_contents = _state_block(5 * ONE_XNO + 7)
    reply, asked, before = _send_after(previous_contents, 2 * ONE_XNO, amount)
    genuine = {"confirmed": "true", "subtype": "change", "contents": previous_contents}
    forged = _forged_previous("a block that does not hash to previous", previous_contents)
    at_8 = {**reply, "height": "8"}
    _chain(monkeypatch, {(A, asked): reply, (B, asked): at_8, (C, asked): reply,
                         (A, before): genuine, (B, before): forged, (C, before): genuine})
    out = verify_corroborated(asked, amount, HOLDER, [A, B, C], agree=2)
    assert out.receipt.settled is True
    assert out.receipt.amount_raw == amount
    assert out.receipt.height == 7
    assert out.agreed == (A, C)
    assert out.failed == (B,)
    assert [o.state for o in out.observations] == ["confirmed", "unreadable", "confirmed"]
    assert out.observations[1].error_kind == "UnboundAnswer"
    assert "does not hash to" in out.observations[1].detail


# --- replay: a retry delay that gives no moment is a mismatch, never a crash -------------


@pytest.mark.parametrize("delay", [
    pytest.param(10**400, id="10**400"), pytest.param(-(10**400), id="-10**400"),
    10**9 + 1, -1, "30", None, True, [30],
])
def test_replay_of_a_retry_delay_that_is_not_a_time_is_a_mismatch_not_a_crash(monkeypatch, delay):
    """An int too large for a float made `math.isfinite` raise OverflowError, which
    the replay did not catch: a stored record could crash `replay_receipt`."""
    record = _unsettled_records(monkeypatch)["unconfirmed"]
    assert nano_quorum.replay_receipt(record)["verdict"] == "match"
    record["retry_after_s"] = delay
    out = nano_quorum.replay_receipt(json.dumps(record))
    assert out["verdict"] == "mismatch"
    assert any("ask_again_not_before" in problem for problem in out["problems"]), out["problems"]


@pytest.mark.parametrize("literal", [
    pytest.param("1" + "0" * 400, id="1e400-as-int"), "1e400", "-1e400", "NaN", "Infinity",
])
def test_the_replay_cli_reports_a_huge_retry_delay_as_a_mismatch(monkeypatch, tmp_path, capsys, literal):
    """`--replay` on a record whose "retry_after_s" is a huge or non-finite JSON number
    exits 1 with a mismatch, and prints no traceback."""
    record = _unsettled_records(monkeypatch)["unconfirmed"]
    text = json.dumps(record).replace('"retry_after_s": 30', '"retry_after_s": ' + literal)
    assert ('"retry_after_s": ' + literal) in text
    stored = tmp_path / "receipt.json"
    stored.write_text(text, encoding="utf-8")
    assert nano_quorum._main(["--replay", str(stored)]) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["verdict"] == "mismatch"


# --- replay: a record replays only in a schema this module knows -------------------------


@pytest.mark.parametrize("shape", ["settled", "legacy_three", "unconfirmed"])
@pytest.mark.parametrize("schema", [["nano_quorum.corroboration/6"], {"nano_quorum.corroboration/6": 1}])
def test_replay_refuses_an_unhashable_schema_with_permanent_rather_than_raising(monkeypatch, shape, schema):
    """A list or dict "schema" beside "permanent" raised TypeError (the `in` test
    hashes it) instead of failing closed. It is a mismatch, like any other schema
    this module does not know."""
    if shape == "settled":
        record = _settled_record(monkeypatch)
    else:
        record = _unsettled_records(monkeypatch)[shape]
    assert "permanent" in record
    record["schema"] = schema
    out = nano_quorum.replay_receipt(record)
    assert out["verdict"] == "mismatch", (shape, schema)
    assert any(problem.startswith("schema is") for problem in out["problems"]), out["problems"]


def test_a_stored_schema_3_receipt_from_main_replays_as_main_replays_it():
    """Pins current behaviour, unchanged from main: a /3 record main wrote carries
    no configured_order, ask_order or stop, so there is no walk to re-run and it
    replays as a mismatch for that reason alone - not for its schema."""
    record = json.loads(MAIN_SCHEMA_3_RECORD.read_text())
    out = nano_quorum.replay_receipt(record)
    assert out["verdict"] == "mismatch"
    assert out["problems"] == ["the record lacks configured_order, ask_order, observations or stop"]


@pytest.mark.parametrize("shape", ["settled", "unsettled"])
def test_a_schema_3_label_is_a_known_schema_for_replay(monkeypatch, shape):
    """/3 is a schema replay knows: a record with the walk's fields, relabelled /3
    and without the /6 "permanent" key, still replays as a match. A replay that
    refused /3 for its schema would fail here."""
    if shape == "settled":
        record = _settled_record(monkeypatch)
    else:
        record = _unsettled_records(monkeypatch)["unconfirmed"]
    record["schema"] = "nano_quorum.corroboration/3"
    del record["permanent"]
    out = nano_quorum.replay_receipt(record)
    assert out["verdict"] == "match", out["problems"]


@pytest.mark.parametrize("shape", ["settled", "legacy_three", "unconfirmed"])
@pytest.mark.parametrize("edit", ["delete-schema", "delete-schema-and-permanent", "/7", "/2", "", None, 6])
def test_replay_requires_a_known_schema(monkeypatch, shape, edit):
    """With "schema" deleted or changed, the /6 rules for "permanent" and
    "ask_again_not_before" were skipped and a permanent record with both edited
    still replayed as a match. A record in no schema this module knows does not replay."""
    if shape == "settled":
        record = _settled_record(monkeypatch)
    else:
        record = _unsettled_records(monkeypatch)[shape]
    assert nano_quorum.replay_receipt(record)["verdict"] == "match"
    if edit == "delete-schema":
        del record["schema"]
    elif edit == "delete-schema-and-permanent":
        del record["schema"], record["permanent"]
    elif edit in ("/7", "/2"):
        record["schema"] = "nano_quorum.corroboration" + edit
    else:
        record["schema"] = edit
    out = nano_quorum.replay_receipt(record)
    assert out["verdict"] == "mismatch", (shape, edit)
    assert any(problem.startswith("schema is") for problem in out["problems"]), out["problems"]


# --- replay: the keys a reader decides on are required, in every schema ------------------


def _settled_record(monkeypatch):
    nodes(monkeypatch, {A: send_block(), B: send_block()})
    return json.loads(verify_corroborated(HASH, ONE_XNO, PAYEE, [A, B]).to_json())


def _get_style_reader(record):
    """A reader that defaults a missing key to false: it serves on silence."""
    if record.get("refusal"):
        return "refuse"
    if record.get("ask_again"):
        return "retry"
    return "serve"


def test_a_schema_5_unsettled_record_with_refusal_and_ask_again_deleted_does_not_replay(monkeypatch):
    """The serve-unpaid path: a main /5 unsettled record with "ask_again" and
    "refusal" deleted is served by a .get-style reader, so it must not replay as
    a match."""
    record = as_schema_4_or_5(_unsettled_records(monkeypatch)["unconfirmed"],
                              "nano_quorum.corroboration/5")
    assert nano_quorum.replay_receipt(record)["verdict"] == "match"
    del record["refusal"], record["ask_again"]
    assert record["settled"] is False
    assert _get_style_reader(record) == "serve"
    out = nano_quorum.replay_receipt(record)
    assert out["verdict"] == "mismatch"
    assert any("refusal" in problem for problem in out["problems"]), out["problems"]
    assert any("ask_again" in problem for problem in out["problems"]), out["problems"]


@pytest.mark.parametrize("schema", ["nano_quorum.corroboration/5", "nano_quorum.corroboration/6"])
@pytest.mark.parametrize("shape", ["settled", "unsettled"])
@pytest.mark.parametrize("key", ["settled", "refusal", "ask_again"])
def test_replay_requires_settled_refusal_and_ask_again(monkeypatch, schema, shape, key):
    if shape == "settled":
        record = _settled_record(monkeypatch)
    else:
        record = _unsettled_records(monkeypatch)["unconfirmed"]
    if schema != nano_quorum.RECEIPT_SCHEMA:
        record = as_schema_4_or_5(record, schema)
    assert nano_quorum.replay_receipt(record)["verdict"] == "match"
    del record[key]
    out = nano_quorum.replay_receipt(record)
    assert out["verdict"] == "mismatch", (schema, shape, key)
    assert any(key in problem for problem in out["problems"]), out["problems"]


@pytest.mark.parametrize("schema", ["nano_quorum.corroboration/5", "nano_quorum.corroboration/6"])
@pytest.mark.parametrize("shape", ["settled", "unsettled"])
@pytest.mark.parametrize("value", [True, None, 0, "false", []])
def test_replay_requires_refusal_to_be_false(monkeypatch, schema, shape, value):
    """A Corroboration is never a refusal, settled or not: anything but false is an edit."""
    if shape == "settled":
        record = _settled_record(monkeypatch)
    else:
        record = _unsettled_records(monkeypatch)["unconfirmed"]
    if schema != nano_quorum.RECEIPT_SCHEMA:
        record = as_schema_4_or_5(record, schema)
    record["refusal"] = value
    out = nano_quorum.replay_receipt(record)
    assert out["verdict"] == "mismatch", (schema, shape, value)
    assert any("refusal" in problem for problem in out["problems"]), out["problems"]


@pytest.mark.parametrize("schema", ["nano_quorum.corroboration/5", "nano_quorum.corroboration/6"])
def test_replay_requires_ask_again_to_be_not_settled(monkeypatch, schema):
    for shape, record in (("settled", _settled_record(monkeypatch)),
                          ("unsettled", _unsettled_records(monkeypatch)["unconfirmed"])):
        if schema != nano_quorum.RECEIPT_SCHEMA:
            record = as_schema_4_or_5(record, schema)
        record["ask_again"] = record["settled"]
        out = nano_quorum.replay_receipt(record)
        assert out["verdict"] == "mismatch", (schema, shape)
        assert any("ask_again" in problem for problem in out["problems"]), out["problems"]


# --- replay: what counts as a permanent observation -------------------------------------


def test_replay_does_not_count_an_oserror_relabelled_unbindable_as_permanent(monkeypatch):
    """An OSError observation edited to kind "UnbindableAmount", with "permanent" true
    and "ask_again_not_before" null to match, is not an observation the check wrote:
    its detail still says OSError. It does not replay as permanent."""
    record = _unsettled_records(monkeypatch)["unconfirmed"]
    failed = record["observations"][2]
    assert failed["error"]["kind"] == "OSError" and failed["detail"].startswith("OSError: ")
    failed["error"]["kind"] = "UnbindableAmount"
    record["permanent"] = True
    record["ask_again_not_before"] = None
    out = nano_quorum.replay_receipt(record)
    assert out["verdict"] == "mismatch"
    assert any("permanent" in problem for problem in out["problems"]), out["problems"]


def test_replay_is_consistency_not_proof_an_observation_edited_in_full_still_matches(monkeypatch):
    """The README's scope, pinned: kind, detail and message edited together, and the
    retry fields to match, replay as a match. replay_receipt cannot tell an edited
    observation from a real one."""
    record = _unsettled_records(monkeypatch)["unconfirmed"]
    failed = record["observations"][2]
    failed["error"] = {"kind": "UnbindableAmount", "message": "edited"}
    failed["detail"] = "UnbindableAmount: edited"
    record["permanent"] = True
    record["ask_again_not_before"] = None
    assert nano_quorum.replay_receipt(record)["verdict"] == "match"


def test_a_settled_receipt_with_an_unbindable_observation_is_not_permanent(monkeypatch):
    """`permanent` needs the receipt unsettled. A settled receipt with an
    "UnbindableAmount" observation (built here by relabelling a sparse one) is not
    permanent, its record says false, and replay agrees: neither
    `Corroboration.permanent` nor the replay may drop "not settled"."""
    import dataclasses

    reply, asked = state_send()
    nodes(monkeypatch, {A: sparse_send(reply), B: reply, C: reply})
    out = verify_corroborated(asked, ONE_XNO, HOLDER, [A, B, C], retry_after=30)
    assert out.receipt.settled is True
    first = dataclasses.replace(
        out.observations[0], error_kind="UnbindableAmount",
        error_message="relabelled", detail="UnbindableAmount: relabelled",
    )
    relabelled = dataclasses.replace(out, observations=(first, *out.observations[1:]))
    assert nano_quorum._is_permanent(relabelled.observations) is True
    assert relabelled.permanent is False
    assert relabelled.not_before is None
    record = json.loads(relabelled.to_json())
    assert record["permanent"] is False
    assert record["ask_again"] is False
    assert record["observations"][0]["error"]["kind"] == "UnbindableAmount"
    replay = nano_quorum.replay_receipt(record)
    assert replay["verdict"] == "match", replay["problems"]
    record["permanent"] = True
    assert nano_quorum.replay_receipt(record)["verdict"] == "mismatch"


# --- replay: a list or dict where the record holds a string is a mismatch, not a crash ----


def _with_unhashable(record, field, value):
    """`record` with `field` ("order_rule" or a confirmed node's "payer_account") set to `value`."""
    if field == "order_rule":
        record["order_rule"] = value
    else:
        confirmed = [seen for seen in record["observations"] if seen["state"] == "confirmed"]
        assert confirmed
        confirmed[0]["payer_account"] = value
    return record


@pytest.mark.parametrize("value", [[], {}, ["seed-sha256"], {"as-given": 1}], ids=repr)
@pytest.mark.parametrize("field", ["order_rule", "payer_account"])
def test_replay_of_an_unhashable_order_rule_or_payer_is_a_mismatch_not_a_crash(monkeypatch, field, value):
    """A list or dict "order_rule" (the `in ORDER_RULES` test) or confirmed
    "payer_account" (the payer set) raised TypeError from replay_receipt instead
    of failing closed. Each is a mismatch naming the field."""
    record = _settled_record(monkeypatch)
    assert nano_quorum.replay_receipt(record)["verdict"] == "match"
    record = _with_unhashable(record, field, value)
    for given in (record, json.dumps(record)):
        out = nano_quorum.replay_receipt(given)
        assert out["verdict"] == "mismatch", (field, value)
        assert any(field in problem for problem in out["problems"]), out["problems"]


@pytest.mark.parametrize("value", [[], {}], ids=repr)
@pytest.mark.parametrize("field", ["order_rule", "payer_account"])
def test_the_replay_cli_reports_an_unhashable_order_rule_or_payer_as_a_mismatch(
        monkeypatch, tmp_path, capsys, field, value):
    """`--replay` on such a record exits 1 with a mismatch and prints no traceback."""
    record = _with_unhashable(_settled_record(monkeypatch), field, value)
    stored = tmp_path / "receipt.json"
    stored.write_text(json.dumps(record), encoding="utf-8")
    assert nano_quorum._main(["--replay", str(stored)]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["verdict"] == "mismatch"
    assert "Traceback" not in captured.err


def test_the_replay_cli_as_a_process_prints_no_traceback_for_an_unhashable_order_rule(monkeypatch, tmp_path):
    """The same through `python3 -m nano_settlement_verify.quorum --replay`, as a stranger runs it."""
    import subprocess
    import sys

    root = pathlib.Path(__file__).resolve().parent.parent
    for field in ("order_rule", "payer_account"):
        for value in ([], {}):
            record = _with_unhashable(_settled_record(monkeypatch), field, value)
            stored = tmp_path / "receipt.json"
            stored.write_text(json.dumps(record), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-m", "nano_settlement_verify.quorum", "--replay", str(stored)],
                cwd=root, capture_output=True, text=True,
            )
            assert proc.returncode == 1, (field, value, proc.stderr)
            assert "Traceback" not in proc.stderr, proc.stderr
            assert json.loads(proc.stdout)["verdict"] == "mismatch"


@pytest.mark.parametrize("key", ["node_states", "stop_reasons"])
@pytest.mark.parametrize("where", ["key", "value"])
def test_verify_receipt_vocabulary_is_false_for_a_lone_surrogate_not_a_crash(monkeypatch, key, where):
    """A table holding a lone surrogate ("\\ud800", valid JSON) has no UTF-8 form:
    hashing it raised UnicodeEncodeError. It is not the pinned table: False."""
    record = _settled_record(monkeypatch)
    assert nano_quorum.verify_receipt_vocabulary(record) is True
    table = record[key]
    first = next(iter(table))
    if where == "key":
        table["\ud800"] = table.pop(first)
    else:
        table[first] = table[first] + "\ud800"
    assert nano_quorum.verify_receipt_vocabulary(record) is False
    text = json.dumps(record)
    assert "\\ud800" in text
    assert nano_quorum.verify_receipt_vocabulary(text) is False


def test_the_exhausted_stop_reason_calls_a_permanent_receipt_a_hold_not_a_refusal():
    """The record of a permanent receipt says "refusal": false, so the table that
    explains it must not say it can never be bound or call it a refusal."""
    text = nano_quorum.STOP_REASONS["exhausted"]
    assert "can never be bound" not in text
    assert "permanent hold, not a refusal" in text
    assert nano_quorum.node_states_sha256(nano_quorum.STOP_REASONS) == nano_quorum.STOP_REASONS_SHA256
