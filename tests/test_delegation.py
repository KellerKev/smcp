"""Delegation chains: a narrowed security context carried through a chain of agents.

Each hop signs a link that can only narrow the scope, spend the hop budget, and
shorten the lifetime of the link before it; the receiver authorizes with the
chain's effective scope, never with the raw client token.
"""
import asyncio
import copy
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from smcp_config import SMCPConfig
import smcp_federated_auth as fa
from smcp_federated_auth import (
    DelegationContext,
    FederatedAuthManager,
    FederatedSCPNode,
    create_test_jwt,
    link_hash,
    narrow_scope,
    permission_covers,
)

SECRET = "federation_shared_secret_for_delegation_01"


def _config(**security):
    cfg = SMCPConfig(node_id="node", jwt_secret=SECRET,
                     secret_key="delegation_test_secret_key_value_000",
                     kdf_salt="delegation_test_salt")
    for k, v in security.items():
        setattr(cfg.security, k, v)
    return cfg


def _mgr(node_id, **security):
    return FederatedAuthManager(_config(**security), node_id)


def _jwt(**over):
    kw = dict(user="alice@corp", permissions=["task:*", "data:read"],
              forwarding_allowed=["node*"], secret=SECRET)
    kw.update(over)
    return create_test_jwt(**kw)


def _two_hops(token, scope_ab=None, scope_bc=None):
    """A delegates to B, B delegates to C. Returns (C, chain, context at C)."""
    A, B, C = _mgr("nodeA"), _mgr("nodeB"), _mgr("nodeC")
    l1 = A.delegate(A.root_context(token), "nodeB", scope=scope_ab)
    ctx_b = B.verify_delegation_chain(token, [l1], "nodeA")
    l2 = B.delegate(ctx_b, "nodeC", scope=scope_bc)
    chain = [l1, l2]
    return C, chain, C.verify_delegation_chain(token, chain, "nodeB")


def _resign(mgr, signed):
    """Re-sign a (tampered) link with `mgr`'s key, as a dishonest delegator would."""
    sig, alg = mgr._sign_message(fa._canonical_json(signed["link"]))
    return {"link": signed["link"], "signature": sig, "sig_alg": alg}


# --------------------------------------------------------------------------- #
# Scope algebra
# --------------------------------------------------------------------------- #

def test_permission_covers_prefix_wildcards():
    assert permission_covers("task:*", "task:storage")
    assert permission_covers("task:*", "task:*")
    assert permission_covers("*", "task:storage")
    assert permission_covers("task:storage", "task:storage")
    assert not permission_covers("task:storage", "task:*")
    assert not permission_covers("task:storage", "task:ai")
    assert not permission_covers("task:*", "*")
    assert not permission_covers("data:*", "task:storage")


def test_narrow_scope_only_narrows():
    parent = {"permissions": ["task:*"], "tools": ["search", "read_*"]}
    assert narrow_scope(parent, None) == parent
    assert narrow_scope(parent, {"permissions": ["task:storage"]}) == \
        {"permissions": ["task:storage"], "tools": ["search", "read_*"]}
    assert narrow_scope(parent, {"permissions": [], "tools": ["read_file"]}) == \
        {"permissions": [], "tools": ["read_file"]}
    with pytest.raises(PermissionError):
        narrow_scope(parent, {"permissions": ["data:read"]})
    with pytest.raises(PermissionError):
        narrow_scope(parent, {"permissions": ["task:*"], "tools": ["write_file"]})
    with pytest.raises(ValueError):
        narrow_scope(parent, {"permissions": ["task:*"], "purpose": ["x"]})  # unknown key: fail closed


# --------------------------------------------------------------------------- #
# Chain verification
# --------------------------------------------------------------------------- #

def test_two_hop_chain_narrows_scope_and_records_path():
    token = _jwt()
    _, _, ctx = _two_hops(token, scope_ab={"permissions": ["task:*"]},
                          scope_bc={"permissions": ["task:storage"]})
    assert ctx.scope == {"permissions": ["task:storage"]}
    assert ctx.path == ["nodeA", "nodeB", "nodeC"]
    assert ctx.holder == "nodeC"
    assert ctx.remaining_depth == fa.DEFAULT_DELEGATION_DEPTH - 2
    assert ctx.allows("task:storage") and not ctx.allows("task:ai") and not ctx.allows("data:read")


def test_delegate_refuses_to_widen():
    token = _jwt()
    A, B = _mgr("nodeA"), _mgr("nodeB")
    l1 = A.delegate(A.root_context(token), "nodeB", scope={"permissions": ["task:storage"]})
    ctx_b = B.verify_delegation_chain(token, [l1], "nodeA")
    with pytest.raises(PermissionError):
        B.delegate(ctx_b, "nodeC", scope={"permissions": ["task:*"]})


def test_tampered_link_scope_breaks_signature():
    token = _jwt()
    C, chain, _ = _two_hops(token, scope_ab={"permissions": ["task:storage"]})
    forged = copy.deepcopy(chain)
    forged[0]["link"]["scope"] = {"permissions": ["*"]}
    with pytest.raises(ValueError, match="signature"):
        C.verify_delegation_chain(token, forged, "nodeB")


def test_dishonest_delegator_cannot_widen_its_own_link():
    # B received task:storage but signs a link to C granting task:* — a valid
    # signature over a widened scope is still refused.
    token = _jwt()
    A, B, C = _mgr("nodeA"), _mgr("nodeB"), _mgr("nodeC")
    l1 = A.delegate(A.root_context(token), "nodeB", scope={"permissions": ["task:storage"]})
    ctx_b = B.verify_delegation_chain(token, [l1], "nodeA")
    l2 = B.delegate(ctx_b, "nodeC")
    l2["link"]["scope"] = {"permissions": ["task:*"]}
    with pytest.raises(ValueError, match="widen"):
        C.verify_delegation_chain(token, [l1, _resign(B, l2)], "nodeB")


def test_hop_budget_is_enforced():
    token = _jwt(max_delegation_depth=1)
    A, B, C = _mgr("nodeA"), _mgr("nodeB"), _mgr("nodeC")
    l1 = A.delegate(A.root_context(token), "nodeB")
    ctx_b = B.verify_delegation_chain(token, [l1], "nodeA")
    assert ctx_b.remaining_depth == 0
    with pytest.raises(PermissionError, match="budget"):
        B.delegate(ctx_b, "nodeC")
    # A forged link that does not spend the budget is refused too.
    forged = copy.deepcopy(ctx_b)
    forged.remaining_depth = 1
    l2 = B.delegate(forged, "nodeC")
    with pytest.raises(ValueError, match="hop budget"):
        C.verify_delegation_chain(token, [l1, l2], "nodeB")


def test_depth_is_capped_by_protocol():
    token = _jwt(max_delegation_depth=1000)
    assert _mgr("nodeA").root_context(token).remaining_depth == fa.MAX_DELEGATION_DEPTH


def test_lifetime_only_shortens():
    token = _jwt()
    A, B, C = _mgr("nodeA"), _mgr("nodeB"), _mgr("nodeC")
    l1 = A.delegate(A.root_context(token), "nodeB", ttl=60)
    ctx_b = B.verify_delegation_chain(token, [l1], "nodeA")
    assert ctx_b.expires_at <= time.time() + 61
    l2 = B.delegate(ctx_b, "nodeC", ttl=3600)  # cannot lengthen past the parent
    assert l2["link"]["expires_at"] == l1["link"]["expires_at"]
    l2["link"]["expires_at"] = l1["link"]["expires_at"] + 600
    with pytest.raises(ValueError, match="outlives"):
        C.verify_delegation_chain(token, [l1, _resign(B, l2)], "nodeB")


def test_expired_link_rejected():
    token = _jwt()
    A, B = _mgr("nodeA"), _mgr("nodeB")
    l1 = A.delegate(A.root_context(token), "nodeB", ttl=30)
    with pytest.raises(ValueError, match="expired"):
        B.verify_delegation_chain(token, [l1], "nodeA", now=time.time() + 60)


def test_chain_is_bound_to_its_client_token():
    token, other = _jwt(), _jwt(user="mallory@corp")
    A, B = _mgr("nodeA"), _mgr("nodeB")
    l1 = A.delegate(A.root_context(token), "nodeB")
    with pytest.raises(ValueError, match="parent"):
        B.verify_delegation_chain(other, [l1], "nodeA")


def test_links_must_be_contiguous_and_end_here():
    token = _jwt()
    C, chain, _ = _two_hops(token)
    with pytest.raises(ValueError, match="sender"):
        C.verify_delegation_chain(token, chain, "nodeA")      # last delegator is B
    with pytest.raises(ValueError, match="not this node"):
        _mgr("nodeD").verify_delegation_chain(token, chain, "nodeB")
    with pytest.raises(ValueError, match="parent"):
        C.verify_delegation_chain(token, [chain[1]], "nodeB")  # dropped first link


def test_delegator_must_be_allowed_by_the_client_token():
    token = _jwt(forwarding_allowed=["nodeA"])
    A, B = _mgr("nodeA"), _mgr("nodeB")
    l1 = A.delegate(A.root_context(token), "nodeB")
    ctx_b = B.verify_delegation_chain(token, [l1], "nodeA")
    with pytest.raises(PermissionError, match="forward"):
        B.delegate(ctx_b, "nodeC")


def test_loops_rejected():
    token = _jwt()
    A, B = _mgr("nodeA"), _mgr("nodeB")
    l1 = A.delegate(A.root_context(token), "nodeB")
    ctx_b = B.verify_delegation_chain(token, [l1], "nodeA")
    with pytest.raises(PermissionError, match="loop"):
        B.delegate(ctx_b, "nodeA")


def test_only_the_holder_can_extend_a_context():
    token = _jwt()
    A, B, C = _mgr("nodeA"), _mgr("nodeB"), _mgr("nodeC")
    l1 = A.delegate(A.root_context(token), "nodeB")
    ctx_b = B.verify_delegation_chain(token, [l1], "nodeA")
    with pytest.raises(PermissionError, match="does not hold"):
        C.delegate(ctx_b, "nodeD")


def test_tool_restriction_flows_down_the_chain():
    token = _jwt(tools=["search", "read_*"])
    _, _, ctx = _two_hops(token, scope_bc={"permissions": ["task:*"], "tools": ["read_file"]})
    assert ctx.allows_tool("read_file")
    assert not ctx.allows_tool("search")
    assert not ctx.allows_tool("write_file")


# --------------------------------------------------------------------------- #
# Per-node keys (PS256): every delegator's key must be known, no HMAC downgrade
# --------------------------------------------------------------------------- #

def _keypair(tmp_path, name):
    from tools.generate_jwt_keys import generate_rsa_keypair
    priv, pub = generate_rsa_keypair(2048)
    d = tmp_path / name
    d.mkdir()
    (d / "priv.pem").write_bytes(priv)
    (d / "pub.pem").write_bytes(pub)
    return d / "priv.pem", d / "pub.pem"


def test_ps256_chain_requires_every_delegators_key(tmp_path):
    a_priv, a_pub = _keypair(tmp_path, "A")
    b_priv, b_pub = _keypair(tmp_path, "B")
    token = _jwt()
    A = _mgr("nodeA", proof_signing_key_path=str(a_priv))
    B = _mgr("nodeB", proof_signing_key_path=str(b_priv))
    C = _mgr("nodeC")
    B.register_peer_public_key("nodeA", str(a_pub))
    l1 = A.delegate(A.root_context(token), "nodeB")
    assert l1["sig_alg"] == "PS256"
    l2 = B.delegate(B.verify_delegation_chain(token, [l1], "nodeA"), "nodeC")
    C.register_peer_public_key("nodeB", str(b_pub))
    with pytest.raises(ValueError, match="link 0 signature"):
        C.verify_delegation_chain(token, [l1, l2], "nodeB")   # A's key unknown at C
    C.register_peer_public_key("nodeA", str(a_pub))
    assert C.verify_delegation_chain(token, [l1, l2], "nodeB").path == ["nodeA", "nodeB", "nodeC"]


def test_hmac_link_from_a_keyed_signer_is_a_downgrade(tmp_path):
    a_priv, a_pub = _keypair(tmp_path, "A")
    token = _jwt()
    B = _mgr("nodeB")
    B.register_peer_public_key("nodeA", str(a_pub))
    forged = _mgr("nodeA").delegate(_mgr("nodeA").root_context(token), "nodeB")  # HS256
    assert forged["sig_alg"] == "HS256"
    with pytest.raises(ValueError, match="signature"):
        B.verify_delegation_chain(token, [forged], "nodeA")


# --------------------------------------------------------------------------- #
# End to end through forward_request / handle_forwarded_request
# --------------------------------------------------------------------------- #

class _RelayNode(FederatedSCPNode):
    """A node that, for a `relay` task, delegates the inner task onward with a
    narrower scope — the multi-agent case a delegation chain exists for."""

    async def _process_task_with_client_auth(self, task, client_payload, metadata, context=None):
        if task.get("type") == "relay":
            inner = task["inner"]
            return await self.forward_request(inner, task["next"], context=context,
                                              scope=task.get("scope"))
        result = await super()._process_task_with_client_auth(task, client_payload, metadata, context)
        result = dict(result) if isinstance(result, dict) else {"result": result}
        result["seen_scope"] = context.scope if context else None
        result["seen_path"] = context.path if context else None
        return result


@pytest.fixture
def federation():
    fa.DEMO_FEDERATION_NODES.clear()
    nodes = {n: _RelayNode(_config(), n) for n in ("nodeA", "nodeB", "nodeC")}
    fa.DEMO_FEDERATION_NODES.update(nodes)
    yield nodes
    fa.DEMO_FEDERATION_NODES.clear()


def test_end_to_end_relay_narrows_at_each_hop(federation):
    token = _jwt(permissions=["task:*"])
    relay = {"type": "relay", "next": "nodeC", "scope": {"permissions": ["task:storage"]},
             "inner": {"type": "storage", "task_id": "t1"}}
    out = asyncio.run(federation["nodeA"].forward_request(relay, "nodeB", token))
    assert out["status"] == "success", out
    inner = out["result"]
    assert inner["status"] == "success", inner
    assert inner["result"]["seen_scope"] == {"permissions": ["task:storage"]}
    assert inner["result"]["seen_path"] == ["nodeA", "nodeB", "nodeC"]
    assert inner["forwarding_chain"] == ["nodeA", "nodeB", "nodeC"]


def test_end_to_end_narrowed_scope_is_enforced_downstream(federation):
    token = _jwt(permissions=["task:*"])
    relay = {"type": "relay", "next": "nodeC", "scope": {"permissions": ["task:storage"]},
             "inner": {"type": "ai_reasoning", "task_id": "t2"}}
    out = asyncio.run(federation["nodeA"].forward_request(relay, "nodeB", token))
    inner = out["result"]
    assert inner["status"] == "error"
    assert "lacks permission" in inner["error"]


def test_tool_outside_scope_refused(federation):
    token = _jwt(permissions=["task:*"])
    task = {"type": "storage", "tool": "write_file", "task_id": "t3"}
    out = asyncio.run(federation["nodeA"].forward_request(
        task, "nodeB", token, scope={"permissions": ["task:*"], "tools": ["read_file"]}))
    assert out["status"] == "error" and "tool" in out["error"]


def test_swapped_chain_rejected_by_chain_tip(federation):
    token = _jwt(permissions=["task:*"])
    A, B = federation["nodeA"], federation["nodeB"]
    root = A.auth_manager.root_context(token)
    narrow = A.auth_manager.delegate(root, "nodeB", scope={"permissions": ["task:storage"]})
    wide = A.auth_manager.delegate(root, "nodeB")
    task = {"type": "ai_reasoning", "task_id": "t4"}
    proof = A.auth_manager.sign_forwarding_proof(A.auth_manager.create_forwarding_proof(
        token, task, "nodeB", chain_tip=link_hash(narrow)))
    payload = {"task": task, "auth_proof": proof, "delegation_chain": [wide],
               "forwarding_metadata": {"forwarding_path": ["nodeA"], "task_id": "t4"}}

    async def run():
        key = await A.auth_manager.negotiate_session_key("nodeB", token)
        B.auth_manager.session_keys["nodeA"] = key
        B.auth_manager.trust_forwarder("nodeA")
        return await B.handle_forwarded_request(
            A.auth_manager.encrypt_with_session_key(payload, key), "nodeA")

    out = asyncio.run(run())
    assert out["status"] == "error" and "chain_tip" in out["error"]


def _send_without_chain(A, B, token, task):
    proof = A.auth_manager.sign_forwarding_proof(
        A.auth_manager.create_forwarding_proof(token, task, "nodeB"))
    payload = {"task": task, "auth_proof": proof,
               "forwarding_metadata": {"forwarding_path": ["nodeA"], "task_id": "t"}}

    async def run():
        key = await A.auth_manager.negotiate_session_key("nodeB", token)
        B.auth_manager.session_keys["nodeA"] = key
        B.auth_manager.trust_forwarder("nodeA")
        return await B.handle_forwarded_request(
            A.auth_manager.encrypt_with_session_key(payload, key), "nodeA")

    return asyncio.run(run())


def test_legacy_request_without_chain_still_accepted(federation):
    token = _jwt(permissions=["task:*"])
    out = _send_without_chain(federation["nodeA"], federation["nodeB"], token,
                              {"type": "storage", "task_id": "t"})
    assert out["status"] == "success", out


def test_require_delegation_chain_refuses_legacy_requests():
    fa.DEMO_FEDERATION_NODES.clear()
    A = FederatedSCPNode(_config(), "nodeA")
    B = FederatedSCPNode(_config(require_delegation_chain=True), "nodeB")
    token = _jwt(permissions=["task:*"])
    out = _send_without_chain(A, B, token, {"type": "storage", "task_id": "t"})
    assert out["status"] == "error" and "requires a delegation chain" in out["error"]


# --------------------------------------------------------------------------- #
# Anchoring: every hop holds the client token, so the chain must be anchored to
# the node the token was handed to — or an intermediate could restart from it.
# --------------------------------------------------------------------------- #

def test_without_origin_an_intermediate_can_restart_from_the_token():
    # Documents the weaker posture: no origin_node claim, so B (handed only
    # task:storage) can start its own chain from the client token's full scope.
    token = _jwt()
    A, B, C = _mgr("nodeA"), _mgr("nodeB"), _mgr("nodeC")
    A.delegate(A.root_context(token), "nodeB", scope={"permissions": ["task:storage"]})
    rerooted = B.delegate(B.root_context(token), "nodeC")
    assert C.verify_delegation_chain(token, [rerooted], "nodeB").allows("task:ai")


def test_origin_node_stops_an_intermediate_restarting_the_chain():
    token = _jwt(origin_node="nodeA")
    A, B, C = _mgr("nodeA"), _mgr("nodeB"), _mgr("nodeC")
    l1 = A.delegate(A.root_context(token), "nodeB", scope={"permissions": ["task:storage"]})
    ctx_b = B.verify_delegation_chain(token, [l1], "nodeA")
    with pytest.raises(PermissionError, match="origin"):
        B.delegate(B.root_context(token), "nodeC")
    # A link B forges from the root anyway is refused at C.
    forged = A.delegate(A.root_context(token), "nodeC")
    forged["link"]["delegator"] = "nodeB"
    with pytest.raises(ValueError, match="origin"):
        C.verify_delegation_chain(token, [_resign(B, forged)], "nodeB")
    # Extending A's chain still works, narrowed.
    l2 = B.delegate(ctx_b, "nodeC")
    assert C.verify_delegation_chain(token, [l1, l2], "nodeB").scope == {"permissions": ["task:storage"]}


def test_origin_node_refuses_chainless_requests_from_other_nodes(federation):
    token = _jwt(permissions=["task:*"], origin_node="nodeA")
    # From the origin itself a chain-less request is its own authority: accepted.
    ok = _send_without_chain(federation["nodeA"], federation["nodeB"], token,
                             {"type": "storage", "task_id": "t"})
    assert ok["status"] == "success", ok
    # From anyone else it would strip the narrowing: refused.
    fa.DEMO_FEDERATION_NODES["nodeX"] = _RelayNode(_config(), "nodeX")
    bad = _send_without_chain_from("nodeX", federation["nodeB"], token)
    assert bad["status"] == "error" and "origin" in bad["error"]


def _send_without_chain_from(sender_id, B, token):
    S = FederatedSCPNode(_config(), sender_id)
    task = {"type": "storage", "task_id": "t"}
    proof = S.auth_manager.sign_forwarding_proof(
        S.auth_manager.create_forwarding_proof(token, task, B.node_id))
    payload = {"task": task, "auth_proof": proof,
               "forwarding_metadata": {"forwarding_path": [sender_id], "task_id": "t"}}

    async def run():
        key = await S.auth_manager.negotiate_session_key(B.node_id, token)
        B.auth_manager.session_keys[sender_id] = key
        B.auth_manager.trust_forwarder(sender_id)
        return await B.handle_forwarded_request(
            S.auth_manager.encrypt_with_session_key(payload, key), sender_id)

    return asyncio.run(run())


def test_end_to_end_relay_with_origin_node(federation):
    token = _jwt(permissions=["task:*"], origin_node="nodeA")
    relay = {"type": "relay", "next": "nodeC", "scope": {"permissions": ["task:storage"]},
             "inner": {"type": "storage", "task_id": "t5"}}
    out = asyncio.run(federation["nodeA"].forward_request(relay, "nodeB", token))
    assert out["result"]["status"] == "success", out
