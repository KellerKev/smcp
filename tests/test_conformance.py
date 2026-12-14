"""Validate the implementation against the published conformance vectors.

The vectors in conformance_vectors.json are the language-agnostic contract an
external implementer tests against (see docs/SMCP_PROTOCOL.md). This test proves
the Python reference reproduces them; a Rust/other implementation runs the same
checks against the same file.
"""
import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from smcp_core import SMCPSecurity, PROTOCOL_VERSION

VECTORS = json.loads((Path(__file__).parent / "conformance_vectors.json").read_text())


def _sec():
    ks = VECTORS["key_schedule"]
    return SMCPSecurity(ks["secret_key"], "jwt", ks["kdf_salt"])


def test_protocol_version_matches():
    assert VECTORS["protocol_version"] == PROTOCOL_VERSION


def test_key_schedule_mac_key():
    assert _sec().mac_key.hex() == VECTORS["key_schedule"]["mac_key_hex"]


def test_signature_vectors():
    sec = _sec()
    for case in VECTORS["signatures"]:
        msg = types.SimpleNamespace(
            id=case["id"],
            type=types.SimpleNamespace(value=case["type"]),
            timestamp=case["timestamp"],
            payload=case["payload"],
        )
        assert sec.sign_message(msg) == case["signature"], case["id"]


# --------------------------------------------------------------------------- #
# Federation vectors — the same file the Rust (malgra) side verifies against.
# --------------------------------------------------------------------------- #
FED = json.loads((Path(__file__).parent / "federation_conformance_vectors.json").read_text())


def test_federation_proof_hmac_vector():
    import hmac as _hmac, hashlib
    canonical = FED["proof_canonical_message"]
    secret = FED["proof_hmac"]["secret"]
    sig = _hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    assert sig == FED["proof_hmac"]["signature"]


def test_federation_ecdh_vector():
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    import hashlib
    e = FED["ecdh"]
    a = ec.derive_private_key(int(e["priv_a_scalar_hex"], 16), ec.SECP256R1())
    b = ec.derive_private_key(int(e["priv_b_scalar_hex"], 16), ec.SECP256R1())
    pa = bytes.fromhex(e["pub_a_x962_hex"])
    pb = bytes.fromhex(e["pub_b_x962_hex"])
    shared = a.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pb))
    salt = hashlib.sha256(b"".join(sorted([pa, pb]))).digest()
    na, nb = sorted([e["node_a"], e["node_b"]])
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=salt,
               info=f"smcp-ecdh-session:{na}:{nb}".encode()).derive(shared)
    assert key.hex() == e["session_key_hex"]


def test_federation_ps256_verify_vector():
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.exceptions import InvalidSignature
    p = FED["ps256"]
    pub = serialization.load_pem_public_key(p["public_key_pem"].encode())
    try:
        pub.verify(bytes.fromhex(p["signature_hex"]), p["canonical"].encode(),
                   padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                               salt_length=hashes.SHA256.digest_size),
                   hashes.SHA256())
    except InvalidSignature:
        assert False, "PS256 conformance signature failed to verify"


def test_federation_delegation_chain_vector():
    """Delegation links: canonical form, HMAC signature, hash chaining (the first
    link's parent is SHA-256 of the client token), and scope narrowing."""
    import hashlib
    import hmac as _hmac
    from smcp_federated_auth import (_canonical_json, link_hash, narrow_scope,
                                     permission_covers, root_parent_hash)
    d = FED["delegation"]
    assert hashlib.sha256(d["client_jwt"].encode()).hexdigest() == d["root_parent"]
    assert root_parent_hash(d["client_jwt"]) == d["root_parent"]
    parent, scope = d["root_parent"], None
    for entry in d["chain"]:
        signed, link = entry["signed"], entry["signed"]["link"]
        assert _canonical_json(link).decode() == entry["canonical"]
        sig = _hmac.new(d["hmac_secret"].encode(), entry["canonical"].encode(),
                        hashlib.sha256).hexdigest()
        assert sig == signed["signature"]
        # link hash = SHA-256 over the canonical signed object {link, signature, sig_alg}
        raw = json.dumps(signed, sort_keys=True, separators=(",", ":")).encode()
        assert hashlib.sha256(raw).hexdigest() == entry["link_hash"] == link_hash(signed)
        assert link["parent"] == parent
        if scope is not None:
            assert narrow_scope(scope, link["scope"]) == link["scope"]
        parent, scope = entry["link_hash"], link["scope"]
    assert scope == d["effective_scope"]
    for granted, requested, expected in d["permission_covers"]:
        assert permission_covers(granted, requested) is expected, (granted, requested)


def test_federation_result_vectors_from_the_spec_text():
    """§9: the reply tip, a proof carrying it, and result messages, recomputed with bare
    primitives (sorted keys, compact separators, SHA-256, HMAC-SHA256)."""
    import hashlib
    import hmac

    r = FED["result"]

    def canonical(obj):
        return json.dumps(obj, sort_keys=True, separators=(",", ":"))

    def mac(text):
        return hmac.new(r["hmac_secret"].encode(), text.encode(), hashlib.sha256).hexdigest()

    assert hashlib.sha256(json.dumps(r["task"], sort_keys=True).encode()).hexdigest() == r["task_hash"]
    assert canonical(r["reply"]) == r["reply_canonical"]
    assert hashlib.sha256(r["reply_canonical"].encode()).hexdigest() == r["reply_tip"]
    assert r["proof"]["reply_tip"] == r["reply_tip"]
    assert canonical(r["proof"]) == r["proof_canonical"] and mac(r["proof_canonical"]) == r["proof_signature"]
    for item in r["results"]:
        assert canonical(item["signed"]["result"]) == item["canonical"]
        assert mac(item["canonical"]) == item["signed"]["signature"]


def test_federation_result_cases_with_the_reference():
    import pytest

    from smcp_config import SMCPConfig
    from smcp_federated_auth import FederatedAuthManager, ResultInbox

    r = FED["result"]
    by_seq = {i["signed"]["result"]["seq"]: i["signed"] for i in r["results"]}

    def inbox():
        cfg = SMCPConfig(node_id=r["sender"], jwt_secret="unrelated-session-token-key-000000000")
        cfg.security.federation_hmac_secret = r["hmac_secret"]
        box = ResultInbox(FederatedAuthManager(cfg, r["sender"]))
        box.issue(r["worker"], r["task_hash"], r["reply"])
        return box

    assert [m["seq"] for m in inbox().accept(list(by_seq.values()), now=r["now"])] == [1, 2]
    for case in r["cases"]:
        box = inbox()
        box.accept([by_seq[s] for s in case["accepted"]], now=r["now"])
        if case["expect"] == "drop":
            assert box.accept([case["signed"]], now=r["now"]) == [], case["why"]
        else:
            with pytest.raises(ValueError):
                box.accept([case["signed"]], now=r["now"])
