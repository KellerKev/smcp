"""Results back to the sender (A2A spec §9): reply tickets, signed result messages, poll and
push, and everything a sender refuses."""
import asyncio
import copy
import secrets
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import smcp_federated_auth as fa  # noqa: E402
from smcp_config import SMCPConfig  # noqa: E402
from smcp_federated_auth import (  # noqa: E402
    FederatedAuthManager,
    FederatedSCPNode,
    ResultInbox,
    ResultOutbox,
    create_test_jwt,
    new_reply,
    reply_tip,
)

SECRET = "federation_shared_secret_for_results_001"


def _config(**security):
    cfg = SMCPConfig(node_id="node", jwt_secret=secrets.token_urlsafe(32),
                     secret_key="results_test_secret_key_value_00000",
                     kdf_salt="results_test_salt")
    cfg.security.federation_hmac_secret = SECRET
    for k, v in security.items():
        setattr(cfg.security, k, v)
    return cfg


def _jwt():
    return create_test_jwt("alice@corp", ["task:*"], ["node*"], secret=SECRET)


class _SlowNode(FederatedSCPNode):
    """A worker whose task goes on after the forward is answered."""

    async def _process_task_with_client_auth(self, task, client_payload, metadata, context=None):
        metadata["reply_pending"] = True
        self.pending = metadata["reply_ticket"]
        return {"accepted": True}


@pytest.fixture
def pair(monkeypatch):
    a = FederatedSCPNode(_config(), "nodeA")
    b = FederatedSCPNode(_config(), "nodeB")
    a.add_peer("nodeB", "ws://unused")
    b.add_peer("nodeA", "ws://unused")
    monkeypatch.setitem(fa.DEMO_FEDERATION_NODES, "nodeB", b)
    return a, b


def test_a_task_that_finishes_at_once_answers_once(pair):
    a, b = pair

    async def go():
        r = await a.forward_request({"task_id": "t1", "type": "storage"}, "nodeB", _jwt(), reply=True)
        first = await a.poll_results("nodeB", r["reply"]["ticket"])
        again = await a.poll_results("nodeB", r["reply"]["ticket"])
        return r, first, again

    r, first, again = asyncio.run(go())
    assert r["status"] == "success" and r["reply"]["accepted"]
    assert [m["status"] for m in first] == ["done"] and first[0]["final"]
    assert first[0]["result"] == r["result"] and first[0]["from"] == "nodeB"
    assert again == []
    assert r["reply"]["ticket"] not in b.outbox.tickets  # final and acknowledged: forgotten


def test_a_long_task_reports_each_change_and_a_poll_waits(monkeypatch):
    a = FederatedSCPNode(_config(), "nodeA")
    b = _SlowNode(_config(), "nodeB")
    a.add_peer("nodeB", "ws://unused")
    b.add_peer("nodeA", "ws://unused")
    monkeypatch.setitem(fa.DEMO_FEDERATION_NODES, "nodeB", b)

    async def go():
        r = await a.forward_request({"task_id": "t2", "type": "storage"}, "nodeB", _jwt(), reply=True)
        ticket = r["reply"]["ticket"]
        assert await a.poll_results("nodeB", ticket) == []
        loop = asyncio.get_running_loop()

        def later():
            time.sleep(0.3)
            b.post_result(b.pending, "running", note="half way")
            time.sleep(0.3)
            b.post_result(b.pending, "done", result={"rows": 3})

        worker = loop.run_in_executor(None, later)
        start = time.monotonic()
        running = await a.poll_results("nodeB", ticket, wait=10)
        waited = time.monotonic() - start
        done = await a.poll_results("nodeB", ticket, wait=10)
        await worker
        return running, waited, done, a.results.tickets[ticket]

    running, waited, done, record = asyncio.run(go())
    assert [m["status"] for m in running] == ["running"] and 0.2 < waited < 5
    assert [m["status"] for m in done] == ["done"] and done[0]["result"] == {"rows": 3}
    assert [m["seq"] for m in record["results"]] == [1, 2] and record["final"]
    assert b.post_result(b.pending, "running") is None  # nothing after the final one


# -- what a sender refuses ----------------------------------------------------------------------


def _issued(worker_mgr=None, **reply_kw):
    a = FederatedAuthManager(_config(), "nodeA")
    b = worker_mgr or FederatedAuthManager(_config(), "nodeB")
    inbox, outbox = ResultInbox(a), ResultOutbox(b)
    reply = new_reply("nodeA", **reply_kw)
    inbox.issue("nodeB", "h" * 64, reply)
    outbox.register(reply, "h" * 64, "nodeA")
    return a, b, inbox, outbox, reply["ticket"]


def _resigned(mgr, signed, **changes):
    msg = dict(signed["result"], **changes)
    sig, alg = mgr._sign_message(fa._canonical_json(msg))
    return {"result": msg, "signature": sig, "sig_alg": alg}


def test_a_sender_refuses_what_is_not_the_answer_to_its_ticket():
    a, b, inbox, outbox, ticket = _issued()
    one = outbox.post(ticket, "running")
    two = outbox.post(ticket, "running", note="still")
    third = FederatedAuthManager(_config(), "nodeC")

    def refused(signed, match, from_node=None):
        with pytest.raises(ValueError, match=match):
            inbox.accept([signed], from_node)

    refused(dict(one, signature="00" * 32), "invalid result signature")
    refused(_resigned(b, one, to="nodeX"), "addressed to another node")
    refused(_resigned(third, one, **{"from": "nodeC"}), "not from the node")
    refused(one, "not from the node", from_node="nodeC")
    refused(_resigned(b, one, task_hash="0" * 64), "another task")
    refused(_resigned(b, one, ticket="ab" * 32), "did not issue")
    refused(_resigned(b, one, issued_at=time.time() + 3600), "in the future")
    refused(two, "where 1 belongs")                     # a gap: ask again from 1
    assert [m["seq"] for m in inbox.accept([one])] == [1]
    assert inbox.accept([one]) == []                     # a duplicate is dropped
    final = outbox.post(ticket, "done", result=1)
    assert [m["seq"] for m in inbox.accept([two, final])] == [2, 3]
    refused(_resigned(b, final, seq=4, final=False), "after the final one")


def test_a_result_after_accept_until_and_a_downgrade_are_refused(tmp_path):
    from tools.generate_jwt_keys import generate_rsa_keypair

    a, b, inbox, outbox, ticket = _issued(accept_until=time.time() + 60)
    late = _resigned(b, outbox.post(ticket, "running"),
                     issued_at=inbox.tickets[ticket]["accept_until"] + 1)
    with pytest.raises(ValueError, match="accept_until"):
        inbox.accept([late], now=late["result"]["issued_at"])
    # nodeB has a registered public key at nodeA: an HMAC result from it is a downgrade
    priv, pub = generate_rsa_keypair(2048)
    (tmp_path / "b.pub").write_bytes(pub)
    a.register_peer_public_key("nodeB", str(tmp_path / "b.pub"))
    hmac_one = outbox.post(ticket, "running")
    with pytest.raises(ValueError, match="signature"):
        inbox.accept([hmac_one])


def test_only_the_ticket_s_sender_may_poll_and_a_ticket_is_checked():
    a, b, inbox, outbox, ticket = _issued()
    with pytest.raises(ValueError, match="no such reply ticket"):
        outbox.poll(ticket, 0, "nodeC")
    reply = new_reply("nodeA")
    for bad, match in [
        (dict(reply, to="nodeC"), "addressed to another node"),
        (dict(reply, modes=["push"]), "include pull"),
        (dict(reply, ticket="xyz"), "lowercase hex"),
        (dict(reply, accept_until=time.time() - 1), "past or too far"),
        (dict(reply, accept_until=time.time() + 31 * 86400), "past or too far"),
        (dict(reply, extra=1), "unknown fields"),
    ]:
        with pytest.raises(ValueError, match=match):
            outbox.register(bad, "h" * 64, "nodeA")
    with pytest.raises(ValueError, match="already in use"):
        outbox.register(dict(reply, ticket=ticket), "h" * 64, "nodeA")


# -- a worker checks the ticket against the proof ----------------------------------------------


def _wire(receiver, sender, *, reply=None, tip=None):
    sk = asyncio.run(sender.negotiate_session_key(receiver.node_id, "jwt"))
    receiver.auth_manager.session_keys[sender.node_id] = sk
    task = {"task_id": "t", "type": "storage"}
    proof = sender.create_forwarding_proof(_jwt(), task, receiver.node_id,
                                           reply_tip=reply_tip(reply) if tip is None and reply else (tip or ""))
    payload = {"task": task, "auth_proof": sender.sign_forwarding_proof(proof),
               "forwarding_metadata": {"task_id": "t"}}
    if reply is not None:
        payload["reply"] = reply
    return sender.encrypt_with_session_key(payload, sk)


def test_the_ticket_is_bound_to_the_proof():
    node = FederatedSCPNode(_config(), "nodeB")
    node.auth_manager.trust_forwarder("nodeA")
    sender = FederatedAuthManager(_config(), "nodeA")
    reply = new_reply("nodeA")
    swapped = dict(reply, ticket="cd" * 32)
    cases = [
        (_wire(node, sender, reply=swapped, tip=reply_tip(reply)), "does not match the proof"),
        (_wire(node, sender, tip=reply_tip(reply)), "no reply ticket was sent"),
        (_wire(node, sender, reply=dict(reply, to="nodeZ")), "addressed to another node"),
    ]
    for wire, match in cases:
        r = asyncio.run(node.handle_forwarded_request(wire, "nodeA"))
        assert r["status"] == "error" and match in r["error"], r
    ok = asyncio.run(node.handle_forwarded_request(_wire(node, sender, reply=reply), "nodeA"))
    assert ok["status"] == "success" and ok["reply"]["ticket"] == reply["ticket"]


def test_hmac_signatures_use_the_federation_secret_not_the_token_key():
    cfg = _config()
    mgr = FederatedAuthManager(cfg, "nodeA")
    assert mgr.jwt_secret == SECRET != cfg.jwt_secret
    proof = mgr.sign_forwarding_proof(mgr.create_forwarding_proof(_jwt(), {"type": "x"}, "nodeB"))
    import hashlib
    import hmac

    expected = hmac.new(SECRET.encode(), FederatedAuthManager._proof_message(proof["proof"]),
                        hashlib.sha256).hexdigest()
    assert proof["signature"] == expected


# -- over the real transport --------------------------------------------------------------------


def test_poll_and_push_over_real_sockets(tmp_path):
    from tests.test_federated_auth import _proof_keypair

    api = "cfg_" + secrets.token_urlsafe(24)
    shared = dict(api_key=api, jwt_secret=secrets.token_urlsafe(32),
                  secret_key=secrets.token_urlsafe(32), kdf_salt=secrets.token_urlsafe(16))
    a_priv, a_pub = _proof_keypair(tmp_path, "nodeA")
    b_priv, b_pub = _proof_keypair(tmp_path, "nodeB")

    def cfg(proof_key):
        c = SMCPConfig(node_id="n", **shared)
        c.security.allow_insecure_transit = True
        c.security.proof_signing_key_path = str(proof_key)
        c.security.federation_hmac_secret = SECRET
        c.crypto.perfect_forward_secrecy = True
        return c

    async def main():
        A = FederatedSCPNode(cfg(a_priv), "nodeA")
        B = _SlowNode(cfg(b_priv), "nodeB")
        server_b, server_a = B.make_forward_server(cfg(b_priv)), A.make_forward_server(cfg(a_priv))
        await server_b.start(host="localhost", port=8851)
        await server_a.start(host="localhost", port=8852)
        A.enable_real_transport(cfg(a_priv))
        B.enable_real_transport(cfg(b_priv))
        A.add_peer("nodeB", "ws://localhost:8851", proof_public_key_path=str(b_pub))
        B.add_peer("nodeA", "ws://localhost:8852", proof_public_key_path=str(a_pub))
        tok = create_test_jwt("alice@corp", ["task:*"], ["node*"], secret=SECRET)
        try:
            r = await A.forward_request({"task_id": "t", "type": "storage"}, "nodeB", tok,
                                        reply=True, reply_modes=("pull", "push"))
            ticket = r["reply"]["ticket"]
            loop = asyncio.get_running_loop()
            loop.call_later(0.3, B.post_result, B.pending, "running")
            pulled = await A.poll_results("nodeB", ticket, wait=10)        # waits, over the wire
            B.post_result(B.pending, "done", result={"ok": True})
            pushed = await B.push_results(ticket)                         # B dials A
            return pulled, pushed, A.results.tickets[ticket]
        finally:
            await server_b.stop()
            await server_a.stop()
            await A.peer_pool.close_all()
            await B.peer_pool.close_all()

    pulled, pushed, record = asyncio.run(main())
    assert [m["status"] for m in pulled] == ["running"]
    assert pushed == 2 and record["final"] and record["results"][-1]["result"] == {"ok": True}
    assert all(m["from"] == "nodeB" for m in record["results"])
