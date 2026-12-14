"""Write the `result` section of federation_conformance_vectors.json (A2A spec §9).

Deterministic: HS256 signatures and fixed times, so another implementation can recompute
every value from the spec text. Run from the repo root:  python tests/make_result_vectors.py
"""
import hashlib
import hmac
import json
from pathlib import Path

PATH = Path(__file__).parent / "federation_conformance_vectors.json"
SECRET = "federation_shared_secret_example"
SENDER, WORKER = "nodeA", "nodeB"
NOW = 1700000100.0


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def sign(obj) -> dict:
    sig = hmac.new(SECRET.encode(), canonical(obj).encode(), hashlib.sha256).hexdigest()
    return sig


def signed_result(**fields) -> dict:
    msg = {"typ": "smcp-result", "v": 1, "ticket": TICKET, "task_hash": TASK_HASH,
           "from": WORKER, "to": SENDER, "seq": 1, "status": "running", "final": False,
           "result": None, "note": None, "issued_at": NOW}
    msg.update(fields)
    return {"result": msg, "signature": sign(msg), "sig_alg": "HS256"}


TASK = {"task_id": "t-1", "type": "agent", "to": "researcher", "task": "summarise the outage"}
TASK_HASH = hashlib.sha256(json.dumps(TASK, sort_keys=True).encode()).hexdigest()
TICKET = "7c" * 32
REPLY = {"typ": "smcp-reply", "v": 1, "ticket": TICKET, "to": SENDER,
         "accept_until": 1700086400.0, "modes": ["pull", "push"]}
REPLY_TIP = hashlib.sha256(canonical(REPLY).encode()).hexdigest()
PROOF = {"client_jwt": "CJWT", "expires_at": 1700000300.0, "forwarded_at": 1700000000.0,
         "forwarded_by": SENDER, "forwarded_to": WORKER, "nonce": "nonce-r1",
         "task_hash": TASK_HASH, "reply_tip": REPLY_TIP}

ONE = signed_result(seq=1, status="running", note="reading the logs", issued_at=1700000050.0)
TWO = signed_result(seq=2, status="done", final=True, result={"summary": "disk full on db-2"},
                    issued_at=1700000090.0)

section = {
    "hmac_secret": SECRET,
    "sender": SENDER,
    "worker": WORKER,
    "now": NOW,
    "task": TASK,
    "task_hash": TASK_HASH,
    "reply": REPLY,
    "reply_canonical": canonical(REPLY),
    "reply_tip": REPLY_TIP,
    "proof": PROOF,
    "proof_canonical": canonical(PROOF),
    "proof_signature": sign(PROOF),
    "results": [{"canonical": canonical(s["result"]), "signed": s} for s in (ONE, TWO)],
    # each is checked after `accepted` (seqs of `results`) were accepted; "refuse" must raise,
    # "drop" must be ignored without error
    "cases": [
        {"why": "addressed to another node", "accepted": [], "expect": "refuse",
         "signed": signed_result(to="nodeX")},
        {"why": "not from the node the task went to", "accepted": [], "expect": "refuse",
         "signed": signed_result(**{"from": "nodeC"})},
        {"why": "for another task", "accepted": [], "expect": "refuse",
         "signed": signed_result(task_hash="0" * 64)},
        {"why": "a ticket the sender did not issue", "accepted": [], "expect": "refuse",
         "signed": signed_result(ticket="ab" * 32)},
        {"why": "a gap: seq 2 before 1", "accepted": [], "expect": "refuse",
         "signed": signed_result(seq=2)},
        {"why": "issued after accept_until", "accepted": [], "expect": "refuse",
         "signed": signed_result(issued_at=1700086401.0)},
        {"why": "issued more than 60 s in the future", "accepted": [], "expect": "refuse",
         "signed": signed_result(issued_at=NOW + 61)},
        {"why": "a wrong signature", "accepted": [], "expect": "refuse",
         "signed": dict(ONE, signature="00" * 32)},
        {"why": "after the final one", "accepted": [1, 2], "expect": "refuse",
         "signed": signed_result(seq=3)},
        {"why": "a duplicate", "accepted": [1], "expect": "drop", "signed": ONE},
    ],
}

data = json.loads(PATH.read_text())
data["result"] = section
PATH.write_text(json.dumps(data, indent=2) + "\n")
print(f"wrote the result section ({len(section['cases'])} cases) to {PATH}")
