#!/usr/bin/env python3
"""
Federated Authentication System for SMCP-SA2A
Implements token forwarding pattern for simplified cross-node authentication
"""

import asyncio
import json
import uuid
import time
import hashlib
import hmac
import logging
import threading
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Tuple
from dataclasses import dataclass, field
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding
from cryptography.exceptions import InvalidSignature
import secrets
import jwt

# Canonical module names are smcp_config/smcp_core (the scp_* aliases never existed).
from smcp_config import SCPConfig
from smcp_core import SMCPMessage as SCPMessage, MessageType

# Federation-wide issuer/audience binding. Client JWTs must carry these claims
# so a token minted by the same signer for a *different* service cannot be
# replayed into the federation, and audit logs reflect a real, bound identity.
FEDERATION_ISSUER = "smcp-federation"
FEDERATION_AUDIENCE = "smcp-federation"


MAX_PROOF_LIFETIME = 900.0      # seconds from now a forwarding proof may still be valid (default 300)


def task_hashes(task) -> set:
    """The hashes a proof may carry for `task`: SHA-256 over its JSON with sorted keys, in the
    spaced form Python writes and the compact form other implementations write."""
    return {hashlib.sha256(json.dumps(task, sort_keys=True).encode()).hexdigest(),
            hashlib.sha256(json.dumps(task, sort_keys=True,
                                      separators=(",", ":")).encode()).hexdigest()}


# --------------------------------------------------------------------------- #
# Delegation chains: a narrowed security context carried through a chain of
# agents. Each hop appends a link signed with the delegator's proof key; a link
# can only narrow the scope, spend the hop budget, and shorten the lifetime of
# the link before it. The receiver authorizes with the chain's effective scope,
# never with the raw client token.
# --------------------------------------------------------------------------- #

DELEGATION_LINK_TYPE = "smcp-delegation"   # domain separation from forwarding proofs
DELEGATION_LINK_VERSION = 1
DEFAULT_DELEGATION_DEPTH = 3     # hop budget when the client token sets no max_delegation_depth
MAX_DELEGATION_DEPTH = 8         # hard ceiling, whatever the token asks for
DELEGATION_CLOCK_SKEW = 60.0     # seconds a link's issued_at may lie in the future
SCOPE_KEYS = frozenset({"permissions", "tools"})


def _canonical_json(obj) -> bytes:
    """Sorted keys, compact separators — the signing form used across SMCP."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def root_parent_hash(client_jwt: str) -> str:
    """The `parent` of a chain's first link: it binds the chain to one client token."""
    return hashlib.sha256(client_jwt.encode()).hexdigest()


def link_hash(signed_link: Dict[str, Any]) -> str:
    """Hash of a signed link (`{link, signature, sig_alg}`), used as the next link's
    `parent` and as a proof's `chain_tip`. Covers the signature, so a link cannot be
    re-signed under another key and keep its place in the chain."""
    return hashlib.sha256(_canonical_json(signed_link)).hexdigest()


def permission_covers(granted: str, requested: str) -> bool:
    """True when `granted` includes everything `requested` names.

    A trailing ``*`` is a prefix wildcard: ``task:*`` covers ``task:storage`` and
    ``task:*``, ``*`` covers everything. A wildcard is never covered by a narrower
    grant (``task:storage`` does not cover ``task:*``)."""
    if granted == requested:
        return True
    if not granted.endswith("*"):
        return False
    prefix = granted[:-1]
    req = requested[:-1] if requested.endswith("*") else requested
    return req.startswith(prefix)


def _covered_by(requested: List[str], granted: List[str]) -> List[str]:
    """The entries of `requested` not covered by any entry of `granted`."""
    return [r for r in requested if not any(permission_covers(g, r) for g in granted)]


def _validate_scope(scope: Any) -> Dict[str, Any]:
    if not isinstance(scope, dict):
        raise ValueError("delegation scope must be an object")
    unknown = set(scope) - SCOPE_KEYS
    if unknown:
        # Fail closed: a dimension this node does not understand cannot be enforced.
        raise ValueError(f"unknown delegation scope keys: {sorted(unknown)}")
    if "permissions" not in scope:
        raise ValueError("delegation scope must list permissions")
    for key in SCOPE_KEYS & set(scope):
        value = scope[key]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"delegation scope {key!r} must be a list of strings")
    return scope


def narrow_scope(parent: Dict[str, Any], requested: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The scope a link may carry under `parent`: `requested` if it is no wider,
    `parent` itself when nothing is requested. Raises PermissionError on widening.

    `tools` absent means "no restriction at this level": a child may then name
    any tools, but once a parent lists tools a child may only list a subset (and
    omitting the key inherits the parent's list)."""
    if requested is None:
        return {k: list(v) for k, v in parent.items()}
    _validate_scope(requested)
    wider = _covered_by(requested["permissions"], parent.get("permissions", []))
    if wider:
        raise PermissionError(f"delegation would widen permissions: {wider}")
    narrowed: Dict[str, Any] = {"permissions": list(requested["permissions"])}
    parent_tools = parent.get("tools")
    if "tools" in requested:
        if parent_tools is not None:
            extra = _covered_by(requested["tools"], parent_tools)
            if extra:
                raise PermissionError(f"delegation would widen tools: {extra}")
        narrowed["tools"] = list(requested["tools"])
    elif parent_tools is not None:
        narrowed["tools"] = list(parent_tools)
    return narrowed


def node_allowed(patterns: List[str], node_id: str) -> bool:
    """`forwarding_allowed` matching: exact ids or a trailing-``*`` prefix."""
    for pattern in patterns or []:
        if pattern.endswith("*"):
            if node_id.startswith(pattern[:-1]):
                return True
        elif pattern == node_id:
            return True
    return False


@dataclass
class DelegationContext:
    """The security context a node holds for a forwarded request: who the client
    is, the effective (narrowed) scope, the verified chain that produced it, and
    what is left of the hop budget and lifetime. Pass it to ``forward_request`` to
    delegate further — it can only get narrower."""
    client_jwt: str
    user: str
    scope: Dict[str, Any]
    chain: List[Dict[str, Any]]
    remaining_depth: int
    expires_at: float
    forwarding_allowed: List[str] = field(default_factory=list)
    # The node the client token was handed to (`origin_node` claim). When set,
    # only it may start a chain — every other node can only extend one.
    origin: Optional[str] = None

    @property
    def holder(self) -> Optional[str]:
        """The node this context was delegated to (None for a root context)."""
        return self.chain[-1]["link"]["delegatee"] if self.chain else None

    @property
    def path(self) -> List[str]:
        """The verified delegation path, client-side first."""
        if not self.chain:
            return []
        return [l["link"]["delegator"] for l in self.chain] + [self.chain[-1]["link"]["delegatee"]]

    def allows(self, permission: str) -> bool:
        return any(permission_covers(g, permission) for g in self.scope.get("permissions", []))

    def allows_tool(self, tool: str) -> bool:
        tools = self.scope.get("tools")
        return tools is None or any(permission_covers(t, tool) for t in tools)


@dataclass
class ForwardingProof:
    """Proof that a server is forwarding a client's request"""
    client_jwt: str
    forwarded_by: str
    forwarded_at: float
    task_hash: str
    # The node this proof is intended for. Verified at the receiver so a proof
    # captured in transit cannot be replayed against a *different* node.
    forwarded_to: str = ""
    nonce: str = field(default_factory=lambda: str(uuid.uuid4()))
    expires_at: float = field(default_factory=lambda: time.time() + 300)  # 5 minutes
    # Hash of the last delegation link sent with the request (empty: no chain).
    # Signed into the proof so a chain cannot be swapped under a valid proof.
    chain_tip: str = ""
    # Hash of the reply ticket sent with the request (§9; empty: none).
    reply_tip: str = ""


@dataclass
class SessionKey:
    """Ephemeral session key for encrypted communication between nodes"""
    key: bytes
    node_a: str
    node_b: str
    created_at: float
    expires_at: float
    nonce_counter: int = 0


class FederatedAuthManager:
    """Manages federated authentication using token forwarding pattern"""
    
    def __init__(self, config: SCPConfig, node_id: str):
        self.config = config
        self.node_id = node_id
        self.logger = logging.getLogger(f'federated_auth_{node_id}')
        # The shared secret of HS256 proofs, links and results (and HS256 client tokens): the
        # federation's, never this node's session-token key (§5). Every peer that checks an HMAC
        # proof holds it, and could mint session tokens with it if the two were one key.
        federation_secret = getattr(config.security, "federation_hmac_secret", None)
        if federation_secret:
            self.jwt_secret = federation_secret
        else:
            self.jwt_secret = config.jwt_secret
            self.logger.warning(
                "no security.federation_hmac_secret: HS256 federation signatures use the "
                "transport jwt_secret, which every peer would then hold (set a separate one)")

        # Federation client-token verification posture. This is SEPARATE from the
        # transport JWT: it only chooses how *forwarded client tokens* are
        # verified, and never mints anything, so it doesn't affect the transport
        # server's ability to mint its own session tokens. Prefer the dedicated
        # federation_jwt_* settings; fall back to the transport jwt_* fields for
        # backward compatibility. With HS256 (default) every node shares one
        # secret; RS256 with the issuer's public key lets nodes *verify* client
        # tokens but not *forge* them.
        sec = config.security
        self.jwt_algorithm = (getattr(sec, "federation_jwt_algorithm", None)
                              or getattr(sec, "jwt_algorithm", "HS256"))
        self._jwt_verify_key = None
        if self.jwt_algorithm == "RS256":
            key_path = (getattr(sec, "federation_jwt_public_key_path", None)
                        or getattr(sec, "jwt_public_key_path", None))
            if not key_path:
                raise ValueError(
                    "RS256 federation verification requires "
                    "security.federation_jwt_public_key_path (or the legacy "
                    "security.jwt_public_key_path) so nodes can verify (but not "
                    "forge) client tokens."
                )
            with open(key_path, "rb") as f:
                self._jwt_verify_key = f.read()
            self.logger.info("Federated JWT verification: RS256 (verify-only, cannot forge)")
        else:
            self._jwt_verify_key = self.jwt_secret
            self.logger.warning(
                "Federated JWT verification: HS256 shared secret (demo-grade — "
                "any node holding the secret can forge identities). Use RS256 in "
                "multi-party deployments."
            )
        
        # Session key management
        self.session_keys: Dict[str, SessionKey] = {}  # peer_node_id -> SessionKey
        self.forwarding_nonces: Dict[str, float] = {}  # nonce -> when its proof expires (replay prevention)
        # Replay-cache concurrency + growth bounds (handlers run in a thread pool).
        self._nonce_lock = threading.Lock()
        self._max_nonces = 100_000
        self._max_session_keys = 10_000

        # Trust relationships
        self.trusted_forwarders: Dict[str, bool] = {}  # node_id -> trusted

        # Per-node forwarding-proof signing (asymmetric). When this node has its
        # own private key, it signs proofs with RSA-PSS so no shared-secret holder
        # can forge them; peers verify against the signer's registered public key.
        # Without a private key, proofs fall back to the shared-secret HMAC scheme.
        self.proof_private_key = None
        self.peer_public_keys: Dict[str, Any] = {}  # node_id -> RSA public key object
        proof_key_path = getattr(config.security, "proof_signing_key_path", None)
        if proof_key_path:
            with open(proof_key_path, "rb") as f:
                self.proof_private_key = serialization.load_pem_private_key(f.read(), password=None)
            # A node trusts its own proofs; register its own public key.
            self.peer_public_keys[node_id] = self.proof_private_key.public_key()
            self.logger.info("Forwarding proofs: per-node RSA-PSS signing (asymmetric)")

        # Initialize cryptographic components
        self._init_crypto()

    def _store_session_key(self, peer_node_id: str, session_key: 'SessionKey'):
        """Store a session key, evicting the oldest when over the cap so a flood
        of distinct peer ids can't grow the table without bound."""
        self.session_keys[peer_node_id] = session_key
        if len(self.session_keys) > self._max_session_keys:
            oldest = sorted(self.session_keys, key=lambda k: self.session_keys[k].created_at)
            for k in oldest[:len(self.session_keys) - self._max_session_keys]:
                del self.session_keys[k]

    def register_peer_public_key(self, node_id: str, public_key_path: str = None,
                                 public_key_pem: bytes = None):
        """Register a peer's forwarding-proof public key so this node can verify
        proofs the peer signs. Provide a PEM path or PEM bytes."""
        if public_key_pem is None:
            if not public_key_path:
                raise ValueError("register_peer_public_key needs a path or PEM bytes")
            with open(public_key_path, "rb") as f:
                public_key_pem = f.read()
        self.peer_public_keys[node_id] = serialization.load_pem_public_key(public_key_pem)
    
    def _init_crypto(self):
        """Initialize cryptographic components"""
        # Generate ephemeral ECDH key pair for this session
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        self.public_key = self.private_key.public_key()
        
        # Serialize public key for sharing
        self.public_key_bytes = self.public_key.public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint
        )
    
    def validate_client_jwt(self, jwt_token: str) -> Dict[str, Any]:
        """Validate a client JWT: signature (algorithm-pinned), expiry, and the
        federation issuer/audience binding. PyJWT enforces exp/iat/aud/iss via
        the decode options, so a token minted for another audience — or one that
        is expired — is rejected before we look at any claim."""
        try:
            payload = jwt.decode(
                jwt_token,
                self._jwt_verify_key,
                algorithms=[self.jwt_algorithm],
                audience=FEDERATION_AUDIENCE,
                issuer=FEDERATION_ISSUER,
                options={"require": ["exp", "iat", "aud", "iss"]},
            )

            # Application-level required claims (beyond the registered ones).
            required_fields = ['user', 'permissions']
            for field in required_fields:
                if field not in payload:
                    raise jwt.InvalidTokenError(f"Missing required field: {field}")

            self.logger.debug(f"Valid client JWT for user: {payload['user']}")
            return payload

        except jwt.InvalidTokenError as e:
            self.logger.warning(f"Invalid JWT token: {e}")
            raise
    
    def can_forward_for_client(self, client_jwt: str) -> bool:
        """Check if we can forward requests for this client"""
        try:
            payload = self.validate_client_jwt(client_jwt)
            
            # Check if client allows forwarding
            forwarding_allowed = payload.get('forwarding_allowed', [])
            if not forwarding_allowed:
                return False
            
            # Check if this node is in the allowed list
            for pattern in forwarding_allowed:
                if pattern.endswith('*'):
                    if self.node_id.startswith(pattern[:-1]):
                        return True
                elif pattern == self.node_id:
                    return True
            
            return False
            
        except jwt.InvalidTokenError:
            return False
    
    def create_forwarding_proof(self, client_jwt: str, task: Dict[str, Any],
                                target_node: str, chain_tip: str = "",
                                reply_tip: str = "") -> ForwardingProof:
        """Create signed proof that we're forwarding a client request to
        target_node. The target is bound into the (signed) proof so it is only
        valid at that node."""
        if not self.can_forward_for_client(client_jwt):
            raise PermissionError(f"Node {self.node_id} cannot forward for this client")

        task_hash = hashlib.sha256(json.dumps(task, sort_keys=True).encode()).hexdigest()

        proof = ForwardingProof(
            client_jwt=client_jwt,
            forwarded_by=self.node_id,
            forwarded_at=time.time(),
            task_hash=task_hash,
            forwarded_to=target_node,
            chain_tip=chain_tip,
            reply_tip=reply_tip,
        )

        return proof

    @staticmethod
    def _proof_message(proof_data: Dict[str, Any]) -> bytes:
        # Canonical form: sorted keys + compact separators (matches the v3 message
        # signature style and serde_json's compact output), so proofs are
        # signable/verifiable byte-identically across languages (Python ⇄ Rust).
        return json.dumps(proof_data, sort_keys=True, separators=(",", ":")).encode()

    def sign_forwarding_proof(self, proof: ForwardingProof) -> Dict[str, Any]:
        """Sign the forwarding proof to prevent tampering.

        When this node has its own private key, the proof is signed with RSA-PSS
        (``sig_alg="PS256"``) so no shared-secret holder can forge it — verifiers
        check it against this node's registered public key. Otherwise it falls
        back to the shared-secret HMAC scheme.
        """
        proof_data = {
            'client_jwt': proof.client_jwt,
            'forwarded_by': proof.forwarded_by,
            'forwarded_at': proof.forwarded_at,
            'task_hash': proof.task_hash,
            'forwarded_to': proof.forwarded_to,
            'nonce': proof.nonce,
            'expires_at': proof.expires_at
        }
        if proof.chain_tip:
            # Only present when a delegation chain travels with the request, so
            # chain-less proofs keep their canonical form (and the vectors hold).
            proof_data['chain_tip'] = proof.chain_tip
        if proof.reply_tip:
            # Likewise only when a reply ticket travels with the request (§9).
            proof_data['reply_tip'] = proof.reply_tip
        signature, sig_alg = self._sign_message(self._proof_message(proof_data))
        return {'proof': proof_data, 'signature': signature, 'sig_alg': sig_alg}

    def _sign_message(self, message: bytes) -> Tuple[str, str]:
        """Sign with this node's proof key: RSA-PSS (PS256) when it has one, the
        shared-secret HMAC (HS256) otherwise. Used for proofs and delegation links."""
        if self.proof_private_key is not None:
            signature = self.proof_private_key.sign(
                message,
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                            salt_length=hashes.SHA256.digest_size),  # 32; standard PS256 (RFC 7518), cross-language interoperable
                hashes.SHA256(),
            ).hex()
            return signature, 'PS256'
        # Shared-secret HMAC fallback.
        return hmac.new(self.jwt_secret.encode(), message, hashlib.sha256).hexdigest(), 'HS256'

    def _verify_message(self, message: bytes, signature: str, sig_alg: str,
                        signer: str, what: str = "proof") -> bool:
        """Verify a signature by `signer`, with algorithm pinning: a node holding its
        own proof key accepts only PS256, and a signer with a registered public key
        must use PS256 (no downgrade to the shared-secret HMAC)."""
        if self.proof_private_key is not None and sig_alg != 'PS256':
            self.logger.warning(
                f"Rejecting non-PS256 {what}: this node runs per-node asymmetric "
                f"proofs and does not accept shared-secret (HMAC) signatures."
            )
            return False
        if signer in self.peer_public_keys and sig_alg != 'PS256':
            self.logger.warning(
                f"Rejecting non-PS256 {what} for signer {signer!r} with a "
                f"registered public key (downgrade attempt)"
            )
            return False
        if sig_alg == 'PS256':
            pub = self.peer_public_keys.get(signer)
            if pub is None:
                self.logger.warning(f"No registered proof public key for signer {signer!r}")
                return False
            try:
                pub.verify(
                    bytes.fromhex(signature),
                    message,
                    padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                salt_length=padding.PSS.MAX_LENGTH),
                    hashes.SHA256(),
                )
                return True
            except (InvalidSignature, ValueError):
                self.logger.warning(f"Invalid {what} signature (PS256)")
                return False
        if sig_alg != 'HS256':
            self.logger.warning(f"Unsupported {what} signature algorithm {sig_alg!r}")
            return False
        expected = hmac.new(self.jwt_secret.encode(), message, hashlib.sha256).hexdigest()
        if not isinstance(signature, str) or not hmac.compare_digest(signature, expected):
            self.logger.warning(f"Invalid {what} signature")
            return False
        return True

    def verify_forwarding_proof(self, signed_proof: Dict[str, Any]) -> Tuple[bool, Optional[ForwardingProof]]:
        """Verify a signed forwarding proof"""
        try:
            proof_data = signed_proof['proof']
            provided_signature = signed_proof['signature']
            sig_alg = signed_proof.get('sig_alg', 'HS256')
            message = self._proof_message(proof_data)
            signer = proof_data.get('forwarded_by')

            if not self._verify_message(message, provided_signature, sig_alg, signer):
                return False, None

            # Verify the proof was intended for THIS node — a proof captured on
            # the wire cannot be replayed against a different target. Require a
            # non-empty target: an empty forwarded_to must not opt out of binding
            # (which would let one proof be accepted at every node until expiry).
            intended_target = proof_data.get('forwarded_to', '')
            if not intended_target or intended_target != self.node_id:
                self.logger.warning(
                    f"Forwarding proof target mismatch: intended {intended_target!r}, "
                    f"received at {self.node_id}"
                )
                return False, None

            # Check expiration — and that it is not further off than a proof has reason to
            # be: the signer picks it, and the nonce has to be remembered until then.
            if proof_data['expires_at'] < time.time():
                self.logger.warning("Forwarding proof expired")
                return False, None
            if proof_data['expires_at'] - time.time() > MAX_PROOF_LIFETIME:
                self.logger.warning("Forwarding proof expires too far in the future")
                return False, None
            
            # Replay check + record, done atomically under a lock. Handlers run in
            # a thread pool (and via asyncio.run in worker threads), so a naive
            # check-then-store races: two concurrent submissions of the same proof
            # could both pass the membership test. The lock closes that TOCTOU.
            nonce = proof_data['nonce']
            current_time = time.time()
            with self._nonce_lock:
                if nonce in self.forwarding_nonces:
                    self.logger.warning("Forwarding proof nonce already used (replay attack?)")
                    return False, None
                # A nonce is remembered until its proof has expired — never dropped while
                # the proof could still be presented again. The cache is bounded by
                # refusing new proofs when it is full of live ones, not by forgetting.
                expired = [n for n, until in self.forwarding_nonces.items() if until < current_time]
                for n in expired:
                    del self.forwarding_nonces[n]
                if len(self.forwarding_nonces) >= self._max_nonces:
                    self.logger.warning("Too many forwarding proofs in flight")
                    return False, None
                self.forwarding_nonces[nonce] = float(proof_data['expires_at'])
            
            # Create ForwardingProof object
            proof = ForwardingProof(
                client_jwt=proof_data['client_jwt'],
                forwarded_by=proof_data['forwarded_by'],
                forwarded_at=proof_data['forwarded_at'],
                task_hash=proof_data['task_hash'],
                forwarded_to=proof_data.get('forwarded_to', ''),
                nonce=proof_data['nonce'],
                expires_at=proof_data['expires_at'],
                chain_tip=proof_data.get('chain_tip', ''),
                reply_tip=proof_data.get('reply_tip', ''),
            )
            
            return True, proof
            
        except (KeyError, json.JSONDecodeError) as e:
            self.logger.warning(f"Invalid forwarding proof format: {e}")
            return False, None
    
    # ------------------------------------------------------------------ #
    # Delegation chains
    # ------------------------------------------------------------------ #

    @staticmethod
    def _token_depth(client_payload: Dict[str, Any]) -> int:
        depth = client_payload.get('max_delegation_depth', DEFAULT_DELEGATION_DEPTH)
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
            raise ValueError("client token max_delegation_depth must be a non-negative integer")
        return min(depth, MAX_DELEGATION_DEPTH)

    def root_context(self, client_jwt: str) -> DelegationContext:
        """The full security context a client token grants, before any delegation.
        The originating node starts here; every hop can only narrow it."""
        payload = self.validate_client_jwt(client_jwt)
        scope: Dict[str, Any] = {'permissions': list(payload.get('permissions', []))}
        if 'tools' in payload:
            scope['tools'] = list(payload['tools'])
        _validate_scope(scope)
        return DelegationContext(
            client_jwt=client_jwt,
            user=payload.get('user', 'unknown'),
            scope=scope,
            chain=[],
            remaining_depth=self._token_depth(payload),
            expires_at=float(payload['exp']),
            forwarding_allowed=list(payload.get('forwarding_allowed', [])),
            origin=payload.get('origin_node') or None,
        )

    def delegate(self, context: DelegationContext, target_node: str,
                 scope: Optional[Dict[str, Any]] = None,
                 ttl: Optional[float] = None) -> Dict[str, Any]:
        """Sign one delegation link from this node to `target_node`.

        `scope` must be no wider than the context's (None keeps it); `ttl` can only
        shorten the lifetime. The link spends one hop of the budget. Raises
        PermissionError when this node does not hold the context or would widen it."""
        holder = context.holder
        if holder is not None and holder != self.node_id:
            raise PermissionError(
                f"node {self.node_id!r} does not hold this context (delegated to {holder!r})")
        if not node_allowed(context.forwarding_allowed, self.node_id):
            raise PermissionError(f"client token does not allow {self.node_id!r} to forward")
        if not context.chain and context.origin and context.origin != self.node_id:
            # Every hop holds the client token; without this, any allowed forwarder
            # could restart from its full scope and undo the narrowing upstream.
            raise PermissionError(
                f"only the token's origin node {context.origin!r} can start a delegation chain")
        if target_node == self.node_id or target_node in context.path:
            raise PermissionError(f"delegation to {target_node!r} would form a loop")
        if context.remaining_depth < 1:
            raise PermissionError("delegation budget exhausted (max_delegation_depth reached)")
        now = time.time()
        if context.expires_at <= now:
            raise PermissionError("delegation context has expired")

        expires_at = context.expires_at if ttl is None else min(context.expires_at, now + ttl)
        parent = (link_hash(context.chain[-1]) if context.chain
                  else root_parent_hash(context.client_jwt))
        link = {
            'typ': DELEGATION_LINK_TYPE,
            'v': DELEGATION_LINK_VERSION,
            'parent': parent,
            'delegator': self.node_id,
            'delegatee': target_node,
            'scope': narrow_scope(context.scope, scope),
            'depth': context.remaining_depth - 1,
            'issued_at': now,
            'expires_at': expires_at,
        }
        signature, sig_alg = self._sign_message(_canonical_json(link))
        return {'link': link, 'signature': signature, 'sig_alg': sig_alg}

    def extend_context(self, context: DelegationContext,
                       signed_link: Dict[str, Any]) -> DelegationContext:
        """The context `signed_link` hands to its delegatee (sender-side bookkeeping)."""
        link = signed_link['link']
        return DelegationContext(
            client_jwt=context.client_jwt, user=context.user, scope=link['scope'],
            chain=context.chain + [signed_link], remaining_depth=link['depth'],
            expires_at=float(link['expires_at']),
            forwarding_allowed=context.forwarding_allowed, origin=context.origin,
        )

    def verify_delegation_chain(self, client_jwt: str, chain: List[Dict[str, Any]],
                                from_node: str, now: Optional[float] = None) -> DelegationContext:
        """Verify a delegation chain presented to this node and return the narrowed
        context it grants. Raises ValueError on any break.

        Checked, link by link: the signature (with algorithm pinning), the hash
        link to the parent (the first link's parent is the client token), that the
        delegator is the previous delegatee and is allowed to forward by the client
        token, that scope only narrows, that the hop budget strictly decreases and
        stays non-negative, that the lifetime only shortens and has not run out,
        and that no node appears twice. The last link must be from `from_node`
        (the authenticated sender) to this node."""
        now = time.time() if now is None else now
        context = self.root_context(client_jwt)
        if not isinstance(chain, list) or not chain:
            raise ValueError("delegation chain must be a non-empty list")
        if len(chain) > MAX_DELEGATION_DEPTH:
            raise ValueError("delegation chain is longer than the protocol allows")
        first = chain[0].get('link') if isinstance(chain[0], dict) else None
        if context.origin and (not isinstance(first, dict) or first.get('delegator') != context.origin):
            raise ValueError(
                f"delegation chain must start at the token's origin node {context.origin!r}")

        seen = set()
        for i, signed in enumerate(chain):
            try:
                link = signed['link']
                signature = signed['signature']
                sig_alg = signed.get('sig_alg', 'HS256')
            except (KeyError, TypeError):
                raise ValueError(f"delegation link {i} is malformed")
            if not isinstance(link, dict):
                raise ValueError(f"delegation link {i} is malformed")
            if link.get('typ') != DELEGATION_LINK_TYPE or link.get('v') != DELEGATION_LINK_VERSION:
                raise ValueError(f"delegation link {i} has an unknown type or version")
            delegator, delegatee = link.get('delegator'), link.get('delegatee')
            if not isinstance(delegator, str) or not isinstance(delegatee, str) or not delegator or not delegatee:
                raise ValueError(f"delegation link {i} must name delegator and delegatee")

            if not self._verify_message(_canonical_json(link), signature, sig_alg,
                                        delegator, what="delegation link"):
                raise ValueError(f"delegation link {i} signature is invalid")

            expected_parent = (link_hash(chain[i - 1]) if i else root_parent_hash(client_jwt))
            if link.get('parent') != expected_parent:
                raise ValueError(f"delegation link {i} is not chained to its parent")
            if i and delegator != chain[i - 1]['link']['delegatee']:
                raise ValueError(f"delegation link {i} is not from the previous delegatee")
            if not node_allowed(context.forwarding_allowed, delegator):
                raise ValueError(f"client token does not allow {delegator!r} to forward")
            # The path is delegator(0), delegatee(0)=delegator(1), ...: each new
            # delegatee must be a node the chain has not visited yet.
            if i == 0:
                seen.add(delegator)
            if delegatee in seen:
                raise ValueError(f"delegation chain loops at link {i}")
            seen.add(delegatee)

            depth = link.get('depth')
            if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0 \
                    or depth > context.remaining_depth - 1:
                raise ValueError(f"delegation link {i} does not spend the hop budget")

            if not isinstance(link.get('scope'), dict):
                raise ValueError(f"delegation link {i} must carry a scope")
            try:
                scope = narrow_scope(context.scope, link['scope'])
            except (PermissionError, ValueError) as e:
                raise ValueError(f"delegation link {i} scope: {e}")
            if scope != link['scope']:
                # A link that omits `tools` under a parent that lists them inherits
                # them; the signed scope must say what it grants.
                raise ValueError(f"delegation link {i} scope must state inherited restrictions")

            expires_at, issued_at = link.get('expires_at'), link.get('issued_at')
            if not isinstance(expires_at, (int, float)) or not isinstance(issued_at, (int, float)):
                raise ValueError(f"delegation link {i} must carry issued_at and expires_at")
            if expires_at > context.expires_at:
                raise ValueError(f"delegation link {i} outlives its parent")
            if expires_at <= now:
                raise ValueError(f"delegation link {i} has expired")
            if issued_at > now + DELEGATION_CLOCK_SKEW:
                raise ValueError(f"delegation link {i} is issued in the future")

            context = self.extend_context(context, signed)

        last = chain[-1]['link']
        if last['delegatee'] != self.node_id:
            raise ValueError(f"delegation chain ends at {last['delegatee']!r}, not this node")
        if last['delegator'] != from_node:
            raise ValueError(
                f"delegation chain's last delegator {last['delegator']!r} is not the sender {from_node!r}")
        return context

    def _pfs_enabled(self) -> bool:
        return bool(getattr(getattr(self.config, "crypto", None), "perfect_forward_secrecy", False))

    def _derive_ecdh_session(self, peer_node_id: str, ephemeral_private, peer_pub_bytes: bytes) -> SessionKey:
        """Derive a session key from an ECDH shared secret.

        The HKDF salt is bound to the exchange transcript (both ephemeral public
        keys, order-independent) so both peers derive the same 256-bit key from a
        single round-trip without needing any pre-shared salt, and the key is
        tied to this specific exchange. ``info`` binds the sorted node pair.
        """
        peer_pub = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), peer_pub_bytes)
        shared = ephemeral_private.exchange(ec.ECDH(), peer_pub)
        my_pub_bytes = ephemeral_private.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint)
        transcript = b"".join(sorted([my_pub_bytes, peer_pub_bytes]))
        salt = hashlib.sha256(transcript).digest()
        node_a = min(self.node_id, peer_node_id)
        node_b = max(self.node_id, peer_node_id)
        info = f"smcp-ecdh-session:{node_a}:{node_b}".encode()
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(shared)
        return SessionKey(key=key, node_a=node_a, node_b=node_b,
                          created_at=time.time(), expires_at=time.time() + 900)

    def perform_ecdh_exchange(self, peer_node_id: str, peer_pub_hex: str) -> str:
        """Receiver side of the ECDH handshake: given the peer's ephemeral public
        key, generate our own ephemeral keypair, derive+store the session key, and
        return our ephemeral public key. The ephemeral private key is discarded
        after derivation (forward secrecy)."""
        ephemeral = ec.generate_private_key(ec.SECP256R1())
        my_pub_bytes = ephemeral.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint)
        session_key = self._derive_ecdh_session(
            peer_node_id, ephemeral, bytes.fromhex(peer_pub_hex))
        self._store_session_key(peer_node_id, session_key)
        return my_pub_bytes.hex()

    async def initiate_ecdh(self, peer_node_id: str, exchange_fn) -> SessionKey:
        """Sender side of the ECDH handshake. ``exchange_fn(my_pub_hex)`` delivers
        our ephemeral public key to the peer and returns the peer's ephemeral
        public key (as hex). Works over any transport (real WS capability, or an
        in-process call)."""
        ephemeral = ec.generate_private_key(ec.SECP256R1())
        my_pub_bytes = ephemeral.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint)
        peer_pub_hex = await exchange_fn(my_pub_bytes.hex())
        session_key = self._derive_ecdh_session(
            peer_node_id, ephemeral, bytes.fromhex(peer_pub_hex))
        self._store_session_key(peer_node_id, session_key)
        return session_key

    async def negotiate_session_key(self, peer_node_id: str, client_jwt: str,
                                    exchange_fn=None) -> SessionKey:
        """Negotiate an ephemeral session key with another node.

        With ``crypto.perfect_forward_secrecy`` enabled, performs a real ECDH
        handshake (per-session ephemeral keys, discarded after use) so a later
        compromise of long-term secrets can't decrypt past sessions. ``exchange_fn``
        carries our ephemeral public key to the peer and returns theirs; the
        caller supplies it (over the WS transport, or in-process for the demo).

        Without forward secrecy (default), derives a per-node-pair key from the
        shared deployment secret via HKDF — unrecoverable without that secret,
        but not forward-secret.
        """
        existing_key = self.session_keys.get(peer_node_id)
        if existing_key and existing_key.expires_at > time.time():
            return existing_key

        if self._pfs_enabled() and exchange_fn is not None:
            self.logger.debug(f"ECDH forward-secret negotiation with {peer_node_id}")
            return await self.initiate_ecdh(peer_node_id, exchange_fn)

        # Shared-secret HKDF fallback.
        node_a = min(self.node_id, peer_node_id)
        node_b = max(self.node_id, peer_node_id)
        secret = (getattr(self.config, "secret_key", "") or "").encode()
        if not secret:
            raise ValueError("secret_key must be set to negotiate a session key")
        salt = (getattr(self.config, "kdf_salt", "") or "malgra-tunnel-v3").encode()
        info = f"smcp-federated-session:{node_a}:{node_b}".encode()
        session_secret = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=salt, info=info
        ).derive(secret)

        session_key = SessionKey(
            key=session_secret, node_a=node_a, node_b=node_b,
            created_at=time.time(), expires_at=time.time() + 900,
        )
        self._store_session_key(peer_node_id, session_key)
        self.logger.debug(f"Negotiated session key with {peer_node_id}")
        return session_key
    
    def encrypt_with_session_key(self, data: Dict[str, Any], session_key: SessionKey) -> Dict[str, Any]:
        """Encrypt data using session key.

        Uses a fresh random 96-bit nonce per message. The previous shared,
        per-writer counter (both peers starting at 0 under the same key) caused
        catastrophic AES-GCM nonce reuse; a random nonce removes that entirely.
        """
        nonce = secrets.token_bytes(12)

        # Serialize data
        plaintext = json.dumps(data).encode()

        # Bind the session identity into the GCM tag as AAD, so ciphertext can't
        # be lifted onto a different session (the session_id is authenticated, not
        # just carried alongside).
        session_id = f"{session_key.node_a}:{session_key.node_b}"
        aad = session_id.encode()

        cipher = Cipher(algorithms.AES(session_key.key), modes.GCM(nonce))
        encryptor = cipher.encryptor()
        encryptor.authenticate_additional_data(aad)
        ciphertext = encryptor.update(plaintext) + encryptor.finalize()

        return {
            'encrypted_data': ciphertext.hex(),
            'nonce': nonce.hex(),
            'tag': encryptor.tag.hex(),
            'session_id': session_id,
            'encrypted_at': time.time()
        }
    
    def decrypt_with_session_key(self, encrypted_data: Dict[str, Any], peer_node_id: str) -> Dict[str, Any]:
        """Decrypt data using session key"""
        
        session_key = self.session_keys.get(peer_node_id)
        if not session_key:
            raise ValueError(f"No session key found for {peer_node_id}")
        
        if session_key.expires_at < time.time():
            raise ValueError(f"Session key expired for {peer_node_id}")
        
        # Extract encrypted components
        ciphertext = bytes.fromhex(encrypted_data['encrypted_data'])
        nonce = bytes.fromhex(encrypted_data['nonce'])
        tag = bytes.fromhex(encrypted_data['tag'])

        # Re-derive and verify the session-id AAD. The claimed session_id must
        # match this session key's pair, so ciphertext bound to a different
        # session fails authentication rather than decrypting.
        expected_session_id = f"{session_key.node_a}:{session_key.node_b}"
        claimed = encrypted_data.get('session_id', expected_session_id)
        if claimed != expected_session_id:
            raise ValueError("session_id mismatch")

        cipher = Cipher(algorithms.AES(session_key.key), modes.GCM(nonce, tag))
        decryptor = cipher.decryptor()
        decryptor.authenticate_additional_data(expected_session_id.encode())
        plaintext = decryptor.update(ciphertext) + decryptor.finalize()

        return json.loads(plaintext.decode())
    
    def trust_forwarder(self, node_id: str):
        """Mark a node as trusted for forwarding"""
        self.trusted_forwarders[node_id] = True
        self.logger.info(f"Trusting forwarder: {node_id}")
    
    def is_trusted_forwarder(self, node_id: str) -> bool:
        """Check if a node is trusted for forwarding"""
        return self.trusted_forwarders.get(node_id, False)


# --------------------------------------------------------------------------- #
# Results back to the sender (A2A spec §9). A forwarded task may carry a reply
# ticket; the worker answers with numbered result messages signed by its proof
# key, which the sender fetches (federated_result_poll) or the worker pushes
# (federated_result). A result is data: it carries no client token, grants
# nothing and runs nothing, so delivering one is not a chain loop (§6).
# --------------------------------------------------------------------------- #

REPLY_TYPE = "smcp-reply"
RESULT_TYPE = "smcp-result"
RESULT_VERSION = 1
MAX_REPLY_LIFETIME = 30 * 86400.0   # how far ahead a ticket's accept_until may lie
RESULT_CLOCK_SKEW = 60.0            # seconds a result's issued_at may lie in the future
MAX_RESULT_WAIT = 25.0              # seconds a poll may wait for a result
MAX_RESULTS_KEPT = 100              # unacknowledged results a worker keeps per ticket
MAX_RESULT_BYTES = 65536            # canonical size of one result message
RESULT_STATUSES = frozenset({"accepted", "running", "done", "failed", "rejected",
                             "cancelled", "expired"})
FINAL_STATUSES = frozenset({"done", "failed", "rejected", "cancelled", "expired"})
DELIVERY_MODES = frozenset({"pull", "push"})


def reply_tip(reply: Dict[str, Any]) -> str:
    """SHA-256 of a reply ticket's canonical JSON: what the forwarding proof carries."""
    return hashlib.sha256(_canonical_json(reply)).hexdigest()


def new_reply(to_node: str, *, accept_until: Optional[float] = None,
              modes=("pull",), ticket: Optional[str] = None) -> Dict[str, Any]:
    """A reply ticket for a request this node forwards (§9.2)."""
    now = time.time()
    accept_until = float(accept_until if accept_until is not None else now + 86400.0)
    if accept_until <= now or accept_until - now > MAX_REPLY_LIFETIME:
        raise ValueError("accept_until must be in the future and at most 30 days ahead")
    modes = sorted(set(modes) | {"pull"})
    if set(modes) - DELIVERY_MODES:
        raise ValueError(f"modes are {sorted(DELIVERY_MODES)}")
    return {"typ": REPLY_TYPE, "v": RESULT_VERSION, "ticket": ticket or secrets.token_hex(32),
            "to": to_node, "accept_until": accept_until, "modes": modes}


def check_reply(reply: Any, from_node: str, now: Optional[float] = None) -> Dict[str, Any]:
    """What a worker checks of a reply ticket that arrived with a forwarded request
    (the proof's reply_tip has been checked already). Raises ValueError."""
    now = time.time() if now is None else now
    if not isinstance(reply, dict) or reply.get("typ") != REPLY_TYPE or reply.get("v") != RESULT_VERSION:
        raise ValueError("reply has an unknown type or version")
    if set(reply) - {"typ", "v", "ticket", "to", "accept_until", "modes"}:
        raise ValueError("reply has unknown fields")
    ticket = reply.get("ticket")
    if not isinstance(ticket, str) or len(ticket) != 64 or any(c not in "0123456789abcdef" for c in ticket):
        raise ValueError("reply ticket must be 32 bytes of lowercase hex")
    if reply.get("to") != from_node:
        raise ValueError("reply is addressed to another node than the sender")
    until = reply.get("accept_until")
    if not isinstance(until, (int, float)) or until <= now or until - now > MAX_REPLY_LIFETIME + RESULT_CLOCK_SKEW:
        raise ValueError("reply accept_until is past or too far ahead")
    modes = reply.get("modes")
    if not isinstance(modes, list) or "pull" not in modes or set(modes) - DELIVERY_MODES:
        raise ValueError("reply modes must include pull, and only pull and push")
    return reply


def result_message(ticket: str, task_hash: str, from_node: str, to_node: str, seq: int,
                   status: str, *, result: Any = None, note: Optional[str] = None,
                   final: Optional[bool] = None, issued_at: Optional[float] = None) -> Dict[str, Any]:
    """An unsigned result message (§9.3)."""
    if status not in RESULT_STATUSES:
        raise ValueError(f"status is one of {sorted(RESULT_STATUSES)}")
    if not isinstance(seq, int) or seq < 1:
        raise ValueError("seq starts at 1")
    msg = {"typ": RESULT_TYPE, "v": RESULT_VERSION, "ticket": ticket, "task_hash": task_hash,
           "from": from_node, "to": to_node, "seq": seq, "status": status,
           "final": bool(status in FINAL_STATUSES if final is None else final),
           "result": result, "note": note,
           "issued_at": float(time.time() if issued_at is None else issued_at)}
    if len(_canonical_json(msg)) > MAX_RESULT_BYTES:
        raise ValueError(f"a result message is at most {MAX_RESULT_BYTES} bytes")
    return msg


class ResultInbox:
    """Sender side of §9: the tickets this node issued, and the results it accepted."""

    def __init__(self, auth: "FederatedAuthManager", max_tickets: int = 10_000):
        self.auth = auth
        self.max_tickets = max_tickets
        self.tickets: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def issue(self, worker: str, task_hash: str, reply: Dict[str, Any]) -> None:
        with self._lock:
            now = time.time()
            for t in [t for t, r in self.tickets.items() if r["accept_until"] < now]:
                del self.tickets[t]
            if len(self.tickets) >= self.max_tickets:
                raise ValueError("too many open reply tickets")
            self.tickets[reply["ticket"]] = {"worker": worker, "task_hash": task_hash,
                                             "accept_until": reply["accept_until"],
                                             "last": 0, "final": False, "results": []}

    def after(self, ticket: str) -> int:
        record = self.tickets.get(ticket)
        return record["last"] if record else 0

    def accept(self, signed_results: List[Dict[str, Any]], from_node: Optional[str] = None,
               now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Check results (§9.4) and keep the new ones; returns those accepted. A duplicate
        is dropped; anything else wrong raises ValueError, and what came before it in
        the batch stays accepted."""
        now = time.time() if now is None else now
        accepted: List[Dict[str, Any]] = []
        with self._lock:
            for signed in signed_results:
                msg = self.check(signed, from_node, now)
                if msg is None:
                    continue
                record = self.tickets[msg["ticket"]]
                record["last"], record["final"] = msg["seq"], bool(msg["final"])
                record["results"].append(msg)
                accepted.append(msg)
        return accepted

    def check(self, signed: Dict[str, Any], from_node: Optional[str], now: float):
        """One result message: the message, None for a duplicate, else ValueError."""
        if not isinstance(signed, dict) or not isinstance(signed.get("result"), dict):
            raise ValueError("a result is {result, signature, sig_alg}")
        msg = signed["result"]
        if msg.get("typ") != RESULT_TYPE or msg.get("v") != RESULT_VERSION:
            raise ValueError("result has an unknown type or version")
        record = self.tickets.get(msg.get("ticket"))
        if record is None:
            raise ValueError("result for a ticket this node did not issue (or has forgotten)")
        if msg.get("to") != self.auth.node_id:
            raise ValueError("result is addressed to another node")
        if msg.get("from") != record["worker"] or (from_node is not None and from_node != record["worker"]):
            raise ValueError("result is not from the node the task was forwarded to")
        if msg.get("task_hash") != record["task_hash"]:
            raise ValueError("result is for another task")
        issued = msg.get("issued_at")
        if not isinstance(issued, (int, float)) or issued > record["accept_until"]:
            raise ValueError("result issued after the ticket's accept_until")
        if issued > now + RESULT_CLOCK_SKEW:
            raise ValueError("result is issued in the future")
        if not self.auth._verify_message(_canonical_json(msg), signed.get("signature"),
                                         signed.get("sig_alg", "HS256"), msg["from"], what="result"):
            raise ValueError("invalid result signature")
        seq = msg.get("seq")
        if not isinstance(seq, int) or seq < 1:
            raise ValueError("result seq must be a positive integer")
        if seq <= record["last"]:
            return None                                   # a duplicate
        if record["final"]:
            raise ValueError("result after the final one")
        if seq != record["last"] + 1:
            raise ValueError(f"result {seq} where {record['last'] + 1} belongs (ask again from there)")
        return msg


class ResultOutbox:
    """Worker side of §9: the tickets of forwarded requests, and the results made for them."""

    def __init__(self, auth: "FederatedAuthManager", keep: int = MAX_RESULTS_KEPT,
                 max_tickets: int = 10_000):
        self.auth = auth
        self.keep = keep
        self.max_tickets = max_tickets
        self.tickets: Dict[str, Dict[str, Any]] = {}
        self._cond = threading.Condition()

    def register(self, reply: Dict[str, Any], task_hash: str, from_node: str) -> str:
        check_reply(reply, from_node)
        with self._cond:
            self._expire()
            if reply["ticket"] in self.tickets:
                raise ValueError("reply ticket already in use")
            if len(self.tickets) >= self.max_tickets:
                raise ValueError("too many open reply tickets")
            self.tickets[reply["ticket"]] = {"to": from_node, "task_hash": task_hash,
                                             "accept_until": float(reply["accept_until"]),
                                             "modes": list(reply["modes"]), "seq": 0,
                                             "acked": 0, "final": False, "out": []}
        return reply["ticket"]

    def _expire(self) -> None:
        now = time.time()
        for t in [t for t, r in self.tickets.items()
                  if r["accept_until"] < now or (r["final"] and r["acked"] >= r["seq"])]:
            del self.tickets[t]

    def post(self, ticket: str, status: str, *, result: Any = None,
             note: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Make and sign the next result for `ticket` (None once it is final or forgotten)."""
        with self._cond:
            record = self.tickets.get(ticket)
            if record is None or record["final"]:
                return None
            msg = result_message(ticket, record["task_hash"], self.auth.node_id, record["to"],
                                 record["seq"] + 1, status, result=result, note=note)
            signature, sig_alg = self.auth._sign_message(_canonical_json(msg))
            signed = {"result": msg, "signature": signature, "sig_alg": sig_alg}
            record["seq"], record["final"] = msg["seq"], msg["final"]
            record["out"].append(signed)
            if len(record["out"]) > self.keep:    # keep the latest; a final one is never dropped
                record["out"] = record["out"][-self.keep:]
            self._cond.notify_all()
            return signed

    def poll(self, ticket: str, after: int, poller: str, wait: float = 0.0) -> Dict[str, Any]:
        """The results after `after` (acknowledging 1..after), waiting up to `wait` seconds
        for one. Only the node the ticket is addressed to may poll it."""
        wait = max(0.0, min(float(wait or 0), MAX_RESULT_WAIT))
        deadline = time.time() + wait
        with self._cond:
            record = self.tickets.get(ticket)
            if record is None or record["to"] != poller:
                raise ValueError("no such reply ticket for this node")
            record["acked"] = max(record["acked"], int(after))
            record["out"] = [s for s in record["out"] if s["result"]["seq"] > record["acked"]]
            while not record["out"] and not record["final"]:
                left = deadline - time.time()
                if left <= 0:
                    break
                self._cond.wait(left)
            results = [s for s in record["out"] if s["result"]["seq"] > int(after)]
            self._expire()
            return {"results": results, "more": False}


class FederatedSCPNode:
    """SCP Node with federated authentication capabilities"""
    
    def __init__(self, config: SCPConfig, node_id: str):
        self.config = config
        self.node_id = node_id
        self.auth_manager = FederatedAuthManager(config, node_id)
        self.logger = logging.getLogger(f'federated_node_{node_id}')
        # §9: tickets this node issued (and the results it got), and tickets of requests
        # forwarded to it (and the results it made for them)
        self.results = ResultInbox(self.auth_manager)
        self.outbox = ResultOutbox(self.auth_manager)

        # Known peers in the federation
        self.peers: Dict[str, str] = {}  # node_id -> endpoint

        # Real cross-node transport (opt-in). When enabled, forward_request goes
        # over the authenticated SMCP WebSocket RPC instead of the in-process
        # DEMO_FEDERATION_NODES mock used by the demo/tests.
        self.peer_pool = None

    def enable_real_transport(self, transport_config: 'SCPConfig' = None):
        """Route forwarded requests over the real SMCP WebSocket transport.

        Reuses the same PeerConnectionPool as the distributed layer. Peers must
        run a forward server (see :meth:`make_forward_server`)."""
        from smcp_distributed_transport import PeerConnectionPool
        self.peer_pool = PeerConnectionPool(transport_config or self.config)

    def make_forward_server(self, config: 'SCPConfig' = None):
        """Build a server exposing the ``federated_forward`` capability so peers
        can deliver forwarded requests over the real transport."""
        from smcp_distributed_transport import DistributedTaskServer

        def _dispatch(encrypted_request, from_node):
            # handle_forwarded_request is async; run it to completion in this
            # worker thread (handlers are dispatched off the event loop).
            return asyncio.run(self.handle_forwarded_request(encrypted_request, from_node))

        def _key_exchange(peer_node, peer_pub_hex):
            # ECDH handshake (forward secrecy): derive+store a session key with the
            # peer and return our ephemeral public key.
            my_pub_hex = self.auth_manager.perform_ecdh_exchange(peer_node, peer_pub_hex)
            return {"peer_pub_hex": my_pub_hex}

        server = DistributedTaskServer(config or self.config, dispatch=None)
        server.register(
            "federated_forward",
            {"encrypted_request": {"type": "object"}, "from_node": {"type": "string"}},
            _dispatch,
            description="Receive a forwarded, token-authenticated request from a peer",
        )
        server.register(
            "federated_key_exchange",
            {"peer_node": {"type": "string"}, "peer_pub_hex": {"type": "string"}},
            _key_exchange,
            description="ECDH ephemeral key exchange for forward-secret sessions",
        )

        def _result_poll(encrypted_request, from_node):
            asyncio.run(self._ensure_session(from_node))
            req = self.auth_manager.decrypt_with_session_key(encrypted_request, from_node)
            out = self.outbox.poll(str(req.get("ticket", "")), int(req.get("after", 0) or 0),
                                   from_node, float(req.get("wait", 0) or 0))
            return self.auth_manager.encrypt_with_session_key(
                out, self.auth_manager.session_keys[from_node])

        def _result_push(encrypted_request, from_node):
            asyncio.run(self._ensure_session(from_node))
            req = self.auth_manager.decrypt_with_session_key(encrypted_request, from_node)
            accepted = self.results.accept(list(req.get("results") or []), from_node)
            out = {"accepted": accepted[-1]["seq"] if accepted else None}
            return self.auth_manager.encrypt_with_session_key(
                out, self.auth_manager.session_keys[from_node])

        server.register(
            "federated_result_poll",
            {"encrypted_request": {"type": "object"}, "from_node": {"type": "string"}},
            _result_poll,
            description="Results of a task forwarded to this node, for the node that sent it (§9)",
        )
        server.register(
            "federated_result",
            {"encrypted_request": {"type": "object"}, "from_node": {"type": "string"}},
            _result_push,
            description="Results pushed back by a node this one forwarded a task to (§9)",
        )
        return server

    async def _ensure_session(self, peer: str) -> None:
        """A session key for answering `peer` (PFS: it must have run the key exchange)."""
        if peer in self.auth_manager.session_keys:
            return
        if self.auth_manager._pfs_enabled():
            raise ValueError("No forward-secret session established; run federated_key_exchange first")
        await self.auth_manager.negotiate_session_key(peer, "")

    def add_peer(self, node_id: str, endpoint: str, proof_public_key_path: str = None):
        """Add a peer node to the federation.

        Pass ``proof_public_key_path`` to register the peer's forwarding-proof
        public key so this node can verify proofs the peer signs with its own
        private key (asymmetric mode). Without it, verification uses the shared
        secret."""
        self.peers[node_id] = endpoint
        self.auth_manager.trust_forwarder(node_id)
        if proof_public_key_path:
            self.auth_manager.register_peer_public_key(node_id, proof_public_key_path)
        self.logger.info(f"Added federated peer: {node_id} at {endpoint}")
    
    async def forward_request(self, task: Dict[str, Any], target_node: str,
                              client_jwt: Optional[str] = None, *,
                              context: Optional[DelegationContext] = None,
                              scope: Optional[Dict[str, Any]] = None,
                              ttl: Optional[float] = None,
                              reply: bool = False,
                              reply_until: Optional[float] = None,
                              reply_modes=("pull",)) -> Dict[str, Any]:
        """Forward a client request to another node with token forwarding auth.

        `reply=True` sends a reply ticket (§9): the target then reports every change of the
        task as signed results, fetched with :meth:`poll_results` (or pushed, with "push" in
        `reply_modes`). The answer names the ticket under ``reply``.

        The request carries a delegation chain: this node signs a link handing
        `target_node` a context no wider than its own. Start from a client token
        (`client_jwt`) at the originating node, or pass the `context` a forwarded
        request arrived with to delegate further. `scope` narrows what the target
        may do (None keeps the current scope); `ttl` shortens how long it may."""
        if context is None:
            if client_jwt is None:
                raise ValueError("forward_request needs a client_jwt or a delegation context")
            context = self.auth_manager.root_context(client_jwt)
        client_jwt = context.client_jwt
        link = self.auth_manager.delegate(context, target_node, scope=scope, ttl=ttl)
        chain = context.chain + [link]

        ticket = new_reply(self.node_id, accept_until=reply_until, modes=reply_modes) if reply else None

        # Create and sign forwarding proof (bound to the target node, the chain tip and the
        # reply ticket)
        proof = self.auth_manager.create_forwarding_proof(
            client_jwt, task, target_node, chain_tip=link_hash(link),
            reply_tip=reply_tip(ticket) if ticket else "")
        signed_proof = self.auth_manager.sign_forwarding_proof(proof)
        if ticket:
            self.results.issue(target_node, proof.task_hash, ticket)

        # Decide transport up front so the ECDH key exchange (if forward secrecy
        # is enabled) uses the same channel as the request.
        use_real = self.peer_pool is not None and target_node in self.peers
        host = port = None
        if use_real:
            from urllib.parse import urlparse
            parsed = urlparse(self.peers[target_node])
            host = parsed.hostname or "localhost"
            port = parsed.port

        # Exchange function for forward-secret ECDH: carries our ephemeral public
        # key to the peer and returns theirs. No-op unless PFS is enabled.
        if use_real:
            async def exchange_fn(my_pub_hex):
                res = await self.peer_pool.call(
                    target_node, host, port, "federated_key_exchange",
                    peer_node=self.node_id, peer_pub_hex=my_pub_hex)
                return res["peer_pub_hex"]
        else:
            async def exchange_fn(my_pub_hex):
                mock = DEMO_FEDERATION_NODES.get(target_node)
                if not mock:
                    raise ValueError(f"Target node {target_node} not found")
                return mock.auth_manager.perform_ecdh_exchange(self.node_id, my_pub_hex)

        # Negotiate session key with target node (ECDH when PFS is enabled).
        session_key = await self.auth_manager.negotiate_session_key(
            target_node, client_jwt, exchange_fn=exchange_fn)

        # Create request payload
        request_payload = {
            'task': task,
            'auth_proof': signed_proof,
            'delegation_chain': chain,
            'forwarding_metadata': {
                'original_client': self._extract_user_from_jwt(client_jwt),
                'forwarding_path': [l['link']['delegator'] for l in chain],
                'task_id': task.get('task_id', str(uuid.uuid4())),
                'timestamp': time.time()
            }
        }
        if ticket:
            request_payload['reply'] = ticket

        # Encrypt the request
        encrypted_request = self.auth_manager.encrypt_with_session_key(request_payload, session_key)

        self.logger.info(f"Forwarding request to {target_node} with client token auth")

        # Real transport when enabled and the peer endpoint is known; otherwise
        # fall back to the in-process DEMO_FEDERATION_NODES simulation.
        if use_real:
            return await self.peer_pool.call(
                target_node, host, port,
                "federated_forward",
                encrypted_request=encrypted_request, from_node=self.node_id,
            )

        return await self._simulate_forwarded_request(encrypted_request, target_node)
    
    async def handle_forwarded_request(self, encrypted_request: Dict[str, Any], from_node: str) -> Dict[str, Any]:
        """Handle a request forwarded from another node"""
        
        try:
            # Ensure a session key exists for the sender.
            if from_node not in self.auth_manager.session_keys:
                if self.auth_manager._pfs_enabled():
                    # Forward secrecy is required: the sender must have completed
                    # the ECDH key exchange (federated_key_exchange) first. Refuse
                    # to silently fall back to the deterministic long-term-secret
                    # key, which would strip forward secrecy.
                    raise ValueError(
                        "No forward-secret session established; ECDH key exchange "
                        "is required before forwarding when perfect_forward_secrecy "
                        "is enabled."
                    )
                # PFS off: derive the deterministic shared-secret key on demand
                # (both sides compute the same key, so no exchange is needed).
                await self.auth_manager.negotiate_session_key(from_node, "")

            # Decrypt the request
            request_payload = self.auth_manager.decrypt_with_session_key(encrypted_request, from_node)
            
            # Extract and verify forwarding proof
            auth_proof = request_payload['auth_proof']
            is_valid, proof = self.auth_manager.verify_forwarding_proof(auth_proof)
            
            if not is_valid:
                raise ValueError("Invalid forwarding proof")

            # The transport-level sender (from_node, which selected the session key)
            # must match the signature-verified proof signer. Otherwise an insider
            # could decouple transport identity from proof identity (arbitrary
            # session-key derivation, muddied audit attribution).
            if from_node != proof.forwarded_by:
                raise ValueError(
                    f"from_node {from_node!r} does not match proof.forwarded_by "
                    f"{proof.forwarded_by!r}"
                )

            # Validate the original client JWT
            client_payload = self.auth_manager.validate_client_jwt(proof.client_jwt)

            # Check if forwarding node is trusted
            if not self.auth_manager.is_trusted_forwarder(proof.forwarded_by):
                raise ValueError(f"Untrusted forwarder: {proof.forwarded_by}")
            
            # Extract task and process it
            task = request_payload['task']
            forwarding_metadata = request_payload['forwarding_metadata']

            # The proof is for one task: the one whose hash it carries. Without this, a proof
            # signed for a harmless task would carry any other.
            if proof.task_hash not in task_hashes(task):
                raise ValueError("Forwarding proof is not for this task (task_hash mismatch)")

            # The security context: the narrowed scope the delegation chain grants,
            # never the raw client token. The proof binds the chain tip, so a chain
            # cannot be swapped under a valid proof.
            chain = request_payload.get('delegation_chain')
            if chain is not None:
                if not proof.chain_tip:
                    raise ValueError("delegation chain sent without a chain_tip in the proof")
                if not isinstance(chain, list) or not chain or link_hash(chain[-1]) != proof.chain_tip:
                    raise ValueError("delegation chain does not match the proof's chain_tip")
                context = self.auth_manager.verify_delegation_chain(
                    proof.client_jwt, chain, from_node)
            else:
                if proof.chain_tip:
                    raise ValueError("proof names a chain_tip but no delegation chain was sent")
                if getattr(self.config.security, 'require_delegation_chain', False):
                    raise ValueError("this node requires a delegation chain")
                # Legacy single-hop request: the client token's own scope applies —
                # but only from the node the token was handed to, if it names one.
                context = self.auth_manager.root_context(proof.client_jwt)
                if context.origin and context.origin != from_node:
                    raise ValueError(
                        f"a request without a delegation chain must come from the token's "
                        f"origin node {context.origin!r}")
            
            # §9: a reply ticket, bound to the proof like the chain
            reply = request_payload.get('reply')
            ticket = None
            if reply is not None:
                if not proof.reply_tip or reply_tip(reply) != proof.reply_tip:
                    raise ValueError("reply ticket does not match the proof's reply_tip")
                ticket = self.outbox.register(reply, proof.task_hash, from_node)
            elif proof.reply_tip:
                raise ValueError("proof names a reply_tip but no reply ticket was sent")

            self.logger.info(f"Processing forwarded request for client: {context.user}")
            
            # Process the task within the delegated (narrowed) context
            forwarding_metadata = dict(forwarding_metadata or {})
            forwarding_metadata['reply_ticket'] = ticket
            try:
                result = await self._process_task_with_client_auth(
                    task, client_payload, forwarding_metadata, context=context)
            except Exception as e:
                if ticket:
                    self.outbox.post(ticket, "failed", note=str(e))
                raise
            if ticket and not forwarding_metadata.get('reply_pending'):
                # finished right here; a handler that works on sets reply_pending and
                # calls post_result itself as the task goes on
                self.outbox.post(ticket, "done", result=result)

            out = {
                'status': 'success',
                'result': result,
                'processed_by': self.node_id,
                'processed_at': time.time(),
                'forwarding_chain': (context.path if context.chain
                                     else [from_node, self.node_id]),
            }
            if ticket:
                out['reply'] = {'ticket': ticket, 'accepted': True}
            return out
            
        except Exception as e:
            self.logger.error(f"Failed to process forwarded request: {e}")
            return {
                'status': 'error',
                'error': str(e),
                'processed_by': self.node_id,
                'processed_at': time.time()
            }
    
    def post_result(self, ticket: str, status: str, *, result: Any = None,
                    note: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Report on a forwarded task that carried a reply ticket (§9)."""
        return self.outbox.post(ticket, status, result=result, note=note)

    async def poll_results(self, target_node: str, ticket: str, *, wait: float = 0.0
                           ) -> List[Dict[str, Any]]:
        """Fetch and check the results of a task forwarded with a reply ticket (§9); returns
        the new ones (the ticket's results so far are in ``self.results.tickets``)."""
        after = self.results.after(ticket)
        use_real = self.peer_pool is not None and target_node in self.peers
        if use_real:
            from urllib.parse import urlparse
            parsed = urlparse(self.peers[target_node])
            host, port = parsed.hostname or "localhost", parsed.port

            async def exchange_fn(my_pub_hex):
                res = await self.peer_pool.call(target_node, host, port, "federated_key_exchange",
                                                peer_node=self.node_id, peer_pub_hex=my_pub_hex)
                return res["peer_pub_hex"]
            session_key = await self.auth_manager.negotiate_session_key(
                target_node, "", exchange_fn=exchange_fn)
            enc = self.auth_manager.encrypt_with_session_key(
                {"ticket": ticket, "after": after, "wait": wait}, session_key)
            answer = await self.peer_pool.call(target_node, host, port, "federated_result_poll",
                                               encrypted_request=enc, from_node=self.node_id)
            out = self.auth_manager.decrypt_with_session_key(answer, target_node)
        else:
            mock = DEMO_FEDERATION_NODES.get(target_node)
            if not mock:
                raise ValueError(f"Target node {target_node} not found")
            out = await asyncio.get_running_loop().run_in_executor(
                None, mock.outbox.poll, ticket, after, self.node_id, wait)
        return self.results.accept(list(out.get("results") or []), target_node)

    async def push_results(self, ticket: str) -> Optional[int]:
        """Push a ticket's unacknowledged results to the node that sent the task, when it
        accepts push and is a known peer (§9). Returns the highest seq it accepted."""
        record = self.outbox.tickets.get(ticket)
        if record is None or "push" not in record["modes"] or not record["out"]:
            return None
        sender = record["to"]
        if self.peer_pool is None or sender not in self.peers:
            return None
        from urllib.parse import urlparse
        parsed = urlparse(self.peers[sender])
        host, port = parsed.hostname or "localhost", parsed.port

        async def exchange_fn(my_pub_hex):
            res = await self.peer_pool.call(sender, host, port, "federated_key_exchange",
                                            peer_node=self.node_id, peer_pub_hex=my_pub_hex)
            return res["peer_pub_hex"]
        session_key = await self.auth_manager.negotiate_session_key(sender, "", exchange_fn=exchange_fn)
        enc = self.auth_manager.encrypt_with_session_key({"results": list(record["out"])}, session_key)
        answer = await self.peer_pool.call(sender, host, port, "federated_result",
                                           encrypted_request=enc, from_node=self.node_id)
        accepted = self.auth_manager.decrypt_with_session_key(answer, sender).get("accepted")
        if isinstance(accepted, int):
            with self.outbox._cond:
                record["acked"] = max(record["acked"], accepted)
                record["out"] = [r for r in record["out"] if r["result"]["seq"] > accepted]
        return accepted

    def _extract_user_from_jwt(self, jwt_token: str) -> str:
        """Extract the user id from a client JWT, verifying its signature first.

        Only authenticated identities are surfaced (e.g. into forwarding
        metadata and audit logs). An unsigned, forged, or expired token yields
        'unknown' rather than trusting attacker-controlled claims — decoding
        with verify_signature disabled would let anyone spoof the logged
        client identity.
        """
        try:
            payload = self.auth_manager.validate_client_jwt(jwt_token)
            return payload.get('user', 'unknown')
        except Exception:
            return 'unknown'
    
    async def _simulate_forwarded_request(self, encrypted_request: Dict[str, Any], target_node: str) -> Dict[str, Any]:
        """Simulate forwarded request for prototype (replace with real network call)"""
        # Simulate network delay
        await asyncio.sleep(0.1)
        
        # Get the actual target node from global registry
        mock_target = DEMO_FEDERATION_NODES.get(target_node)
        if not mock_target:
            return {'status': 'error', 'error': f'Target node {target_node} not found'}
        
        mock_target.auth_manager.trust_forwarder(self.node_id)
        
        # Share session key with target node (simulate key exchange)
        if target_node in self.auth_manager.session_keys:
            session_key = self.auth_manager.session_keys[target_node]
            mock_target.auth_manager.session_keys[self.node_id] = session_key
        
        return await mock_target.handle_forwarded_request(encrypted_request, self.node_id)
    
    async def _process_task_with_client_auth(self, task: Dict[str, Any], client_payload: Dict[str, Any],
                                             metadata: Dict[str, Any],
                                             context: Optional[DelegationContext] = None) -> Dict[str, Any]:
        """Process a task within the delegated security context.

        Authorization uses the context's narrowed scope (falling back to the client
        token's permissions when called without one). A task that names a `tool`
        must also be inside the context's tool restriction. Override to run real
        work; pass `context` to ``forward_request`` to delegate a sub-task."""
        if context is None:
            context = DelegationContext(
                client_jwt="", user=client_payload.get('user', 'unknown'),
                scope={'permissions': list(client_payload.get('permissions', []))},
                chain=[], remaining_depth=0, expires_at=float(client_payload.get('exp', 0)))
        task_type = task.get('type', 'unknown')
        
        required_permission = f"task:{task_type}"
        if not context.allows(required_permission):
            raise PermissionError(f"Delegated context lacks permission: {required_permission}")
        tool = task.get('tool')
        if tool is not None and not context.allows_tool(str(tool)):
            raise PermissionError(f"Delegated context does not allow tool: {tool}")
        
        # Process the task (simulate different task types)
        if task_type == 'ai_reasoning':
            return await self._process_ai_task(task, client_payload)
        elif task_type == 'storage':
            return await self._process_storage_task(task, client_payload)
        else:
            return {
                'task_type': task_type,
                'processed_by': self.node_id,
                'client': client_payload['user'],
                'result': f"Task {task_type} completed successfully",
                'timestamp': time.time()
            }
    
    async def _process_ai_task(self, task: Dict[str, Any], client_payload: Dict[str, Any]) -> Dict[str, Any]:
        """Process AI reasoning task"""
        return {
            'ai_result': f"AI processing completed for {client_payload['user']}",
            'model_used': 'federated_ai_model',
            'confidence': 0.95,
            'processing_node': self.node_id
        }
    
    async def _process_storage_task(self, task: Dict[str, Any], client_payload: Dict[str, Any]) -> Dict[str, Any]:
        """Process storage task"""
        return {
            'storage_result': f"Data stored for {client_payload['user']}",
            'storage_id': str(uuid.uuid4()),
            'storage_node': self.node_id,
            'encrypted': True
        }


def create_test_jwt(user: str, permissions: List[str], forwarding_allowed: List[str] = None,
                    secret: str = "test_jwt_secret_for_federated_auth_demo",
                    max_delegation_depth: Optional[int] = None,
                    tools: Optional[List[str]] = None,
                    origin_node: Optional[str] = None) -> str:
    """Create a test JWT token for demonstration.

    Emits the federation issuer/audience binding so the token validates against
    validate_client_jwt. `secret` must match the verifying node's HS256 secret
    (config.jwt_secret); pass it explicitly rather than relying on a coincidence.
    """
    if forwarding_allowed is None:
        forwarding_allowed = ["*"]  # Allow forwarding to any node by default

    payload = {
        'user': user,
        'permissions': permissions,
        'forwarding_allowed': forwarding_allowed,
        'iss': FEDERATION_ISSUER,
        'aud': FEDERATION_AUDIENCE,
        'iat': time.time(),
        'exp': time.time() + 3600  # 1 hour expiration
    }
    _add_delegation_claims(payload, max_delegation_depth, tools, origin_node)

    return jwt.encode(payload, secret, algorithm='HS256')


def _add_delegation_claims(payload: Dict[str, Any], max_delegation_depth: Optional[int],
                           tools: Optional[List[str]], origin_node: Optional[str] = None) -> None:
    """Optional claims that bound delegation: the hop budget, a tool allow-list, and
    the node the token is handed to (the only node that may start a chain)."""
    if max_delegation_depth is not None:
        payload['max_delegation_depth'] = int(max_delegation_depth)
    if tools is not None:
        payload['tools'] = list(tools)
    if origin_node is not None:
        payload['origin_node'] = str(origin_node)


def mint_client_jwt(user: str, permissions: List[str],
                    forwarding_allowed: List[str] = None,
                    private_key_path: str = None, private_key_pem: bytes = None,
                    ttl_seconds: int = 3600,
                    max_delegation_depth: Optional[int] = None,
                    tools: Optional[List[str]] = None,
                    origin_node: Optional[str] = None) -> str:
    """Mint a real RS256 federation client token from an issuer's private key.

    This is the production issuer counterpart to ``create_test_jwt`` (HS256,
    test-only). Only the holder of the RSA private key can mint; every node
    verifies with the corresponding public key (``jwt_public_key_path`` +
    ``jwt_algorithm="RS256"``) and *cannot forge* tokens. The token carries the
    federation issuer/audience binding so it validates against
    ``FederatedAuthManager.validate_client_jwt``.

    Provide the signing key as ``private_key_path`` (PEM file) or
    ``private_key_pem`` (PEM bytes/str).
    """
    if forwarding_allowed is None:
        forwarding_allowed = ["*"]

    if private_key_pem is None:
        if not private_key_path:
            raise ValueError("mint_client_jwt requires private_key_path or private_key_pem")
        with open(private_key_path, "rb") as f:
            private_key_pem = f.read()

    now = time.time()
    payload = {
        'user': user,
        'permissions': permissions,
        'forwarding_allowed': forwarding_allowed,
        'iss': FEDERATION_ISSUER,
        'aud': FEDERATION_AUDIENCE,
        'iat': now,
        'exp': now + ttl_seconds,
    }
    _add_delegation_claims(payload, max_delegation_depth, tools, origin_node)
    return jwt.encode(payload, private_key_pem, algorithm='RS256')


# Global federation registry for demo
DEMO_FEDERATION_NODES = {}

async def demo_federated_authentication():
    """Demonstrate the federated authentication pattern"""
    
    print("🔐 SMCP-SA2A Federated Authentication Demo")
    print("==========================================")
    
    # Create test configuration
    config = SCPConfig(
        node_id="demo_client",
        jwt_secret="test_jwt_secret_for_federated_auth_demo",
        secret_key="demo_secret_key_for_session_key_negotiation_0001",
        kdf_salt="demo_federation_kdf_salt_0001",
    )
    
    # Create federated nodes
    gpu_server_1 = FederatedSCPNode(config, "gpu_server_1")
    gpu_server_2 = FederatedSCPNode(config, "gpu_server_2")
    storage_server = FederatedSCPNode(config, "storage_server")
    
    # Register nodes in global registry for demo
    DEMO_FEDERATION_NODES["gpu_server_1"] = gpu_server_1
    DEMO_FEDERATION_NODES["gpu_server_2"] = gpu_server_2
    DEMO_FEDERATION_NODES["storage_server"] = storage_server
    
    # Set up federation relationships
    gpu_server_1.add_peer("gpu_server_2", "ws://localhost:8767")
    gpu_server_1.add_peer("storage_server", "ws://localhost:8768")
    gpu_server_2.add_peer("storage_server", "ws://localhost:8768")
    
    # Create test client JWT
    client_jwt = create_test_jwt(
        user="alice@company.com",
        permissions=["task:ai_reasoning", "task:storage", "task:*"],
        forwarding_allowed=["gpu_server_*", "storage_server"]
    )
    
    print(f"✅ Created client JWT for: alice@company.com")
    print(f"✅ Set up federation: gpu_server_1 → gpu_server_2 → storage_server")
    
    # Test 1: Direct forwarding
    print("\n🔄 Test 1: Direct Token Forwarding")
    print("-" * 40)
    
    task1 = {
        'task_id': 'test_ai_001',
        'type': 'ai_reasoning',
        'prompt': 'Analyze federated authentication benefits',
        'model': 'qwen3-coder'
    }
    
    result1 = await gpu_server_1.forward_request(task1, "gpu_server_2", client_jwt)
    print(f"✅ Direct forwarding result: {result1['status']}")
    print(f"   Processed by: {result1['processed_by']}")
    print(f"   Forwarding chain: {result1.get('forwarding_chain', [])}")
    
    # Test 2: Chain forwarding (gpu_server_1 → gpu_server_2 → storage_server)
    print("\n🔗 Test 2: Chain Token Forwarding")
    print("-" * 40)
    
    # First, gpu_server_1 forwards to gpu_server_2
    task2 = {
        'task_id': 'test_chain_001',
        'type': 'storage',
        'data': 'Federated authentication test data',
        'encryption': True
    }
    
    # Simulate gpu_server_2 then forwarding to storage_server
    result2 = await gpu_server_2.forward_request(task2, "storage_server", client_jwt)
    print(f"✅ Chain forwarding result: {result2['status']}")
    print(f"   Final processor: {result2['processed_by']}")
    print(f"   Forwarding chain: {result2.get('forwarding_chain', [])}")
    
    # Test 3: Demonstrate security features
    print("\n🛡️  Test 3: Security Validation")
    print("-" * 40)
    
    # Test with expired JWT
    try:
        expired_jwt = create_test_jwt(
            user="eve@malicious.com",
            permissions=["task:*"],
            forwarding_allowed=["*"]
        )
        # Manually set expiration in the past
        payload = jwt.decode(expired_jwt, options={"verify_signature": False})
        payload['exp'] = time.time() - 3600  # Expired 1 hour ago
        expired_jwt = jwt.encode(payload, config.jwt_secret, algorithm='HS256')
        
        result3 = await gpu_server_1.forward_request(task1, "gpu_server_2", expired_jwt)
        print(f"❌ Should have failed with expired token!")
    except jwt.ExpiredSignatureError:
        print(f"✅ Correctly rejected expired JWT")
    except Exception as e:
        print(f"✅ Correctly rejected invalid request: {type(e).__name__}")
    
    # Test 4: Permission validation
    print("\n🔒 Test 4: Permission Validation")
    print("-" * 40)
    
    # Test with limited permissions
    limited_jwt = create_test_jwt(
        user="bob@company.com",
        permissions=["task:ai_reasoning"],  # No storage permission
        forwarding_allowed=["gpu_server_*"]
    )
    
    result4 = await gpu_server_1.forward_request(task2, "gpu_server_2", limited_jwt)  # storage task
    if result4['status'] == 'error':
        print(f"✅ Correctly rejected unauthorized task: {result4['error']}")
    else:
        print(f"❌ Should have rejected unauthorized task!")
    
    print("\n🎉 Federated Authentication Demo Complete!")
    print("\nKey Benefits Demonstrated:")
    print("✅ Client identity preserved across federation")
    print("✅ Ephemeral session keys for encrypted communication")
    print("✅ Signed forwarding proofs prevent tampering")
    print("✅ Permission validation at each node")
    print("✅ Replay attack prevention with nonces")
    print("✅ Token expiration handling")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )
    
    asyncio.run(demo_federated_authentication())