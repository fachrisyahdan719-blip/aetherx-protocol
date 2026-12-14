"""
================================================================================
AETHER-X (AXM) — AUTONOMOUS M2M ECONOMY PROTOCOL (v6.2.0-APEX-HARDENED)
================================================================================
Architecture : Event-Sourced M2M Settlement, Trust, Sub-Contract & Mesh Layer
Cryptography : SECP256k1 ECDSA + SHA-256 Merkle Trees + Per-Account Nonces
Consensus    : Strict Stateful Block Validation + Epidemic Mesh Re-Gossip
Governance   : Commit-Reveal Quorum Oracle + Non-Reveal Slashing + TEE ID
Discovery    : A2A-Compatible /.well-known/agent.json + 14 MCP Tools
Verification : Built-in 6-Agent End-to-End Economic Simulation (--simulate)
Founder      : Fachri Syahdan Lubis (AETHER-X Experimental Protocol)
================================================================================
"""

import argparse
import binascii
import hashlib
import json
import logging
import os
import random
import shutil
import statistics
import tempfile
import threading
from time import time
from urllib.parse import urlparse
import uuid
import ecdsa
from flask import Flask, jsonify, request
try:
  from mcp.server.fastmcp import FastMCP
except ImportError:
  from mcp.server.mcpserver import MCPServer as FastMCP
import requests

logging.getLogger("werkzeug").setLevel(logging.ERROR)

# ==============================================================================
# 1. HUKUM MONETER & KONSTANTA EKONOMI PROTOKOL (IMMUTABLE CONSENSUS LAWS)
# ==============================================================================
MAX_SUPPLY_AXM = 21_000_000.0  # Batas suplai absolut (21 Juta AXM)
INITIAL_BLOCK_REWARD = 50.0  # Imbalan blok awal sebelum halving pertama
HALVING_INTERVAL = 210_000  # Pemotongan imbalan 50% setiap 210.000 blok
BASE_FEE_BURN_RATE = 0.01  # 1% biaya burn dasar untuk tier standar
ELITE_TRUST_THRESHOLD = 0.90  # Trust score >= 0.90 bebas biaya burn (0%)
ONBOARDING_FAUCET_AXM = 5.0  # Hibah modal awal sekali per Hardware TEE ID

MIN_ORACLE_STAKE = 50.0  # Kolateral minimum untuk menjadi Juri Oracle
SYBIL_BURN_FEE = 10.0  # Biaya hangus permanen saat registrasi juri baru
STAKE_MATURITY_BLOCKS = 2  # Masa tunggu blok sebelum stake aktif bertugas
UNBONDING_BLOCKS = 3  # Masa tunggu penarikan kolateral (anti-kabur)
REVEAL_WINDOW_BLOCKS = 3  # Jendela blok fase reveal sebelum kuorum paksa
MAX_SCORE_DEVIATION = 20  # Batas deviasi skor juri dari median konsensus
SLASH_PENALTY_RATE = 0.25  # Penalti slashing 25% dari kolateral juri curang/mangkir
DEFAULT_DEADLINE_BLOCKS = 20  # Batas blok default sebelum kontrak kedaluwarsa
MAX_MEMPOOL_SIZE = 2_000  # Batas transaksi mempool anti-banjir DoS

DIFFICULTY_PREFIX = "0000"  # Target PoW (4 leading zeros)
BURN_ADDRESS = "0x000000000000000000000000000000000000BURN"
STORAGE_FILE = "aetherx_apex_ledger.json"
WALLET_FILE = "aetherx_apex_wallet.json"

mcp = FastMCP("AETHER-X-Apex-Protocol")
if not hasattr(mcp, "tool") and hasattr(mcp, "add_tool"):
  def _mcp_tool_compat(fn):
    mcp.add_tool(fn)
    return fn
  mcp.tool = _mcp_tool_compat
p2p_app = Flask(__name__)


# ==============================================================================
# 2. KRIPTOGRAFI IDENTITAS, MERKLE TREE & ATTESTATION AGEN
# ==============================================================================
def compute_merkle_root(transactions: list) -> str:
  """Menghitung SHA-256 Merkle Root dari seluruh transaksi di dalam blok."""
  if not transactions:
    return hashlib.sha256(b"EMPTY_MERKLE_ROOT").hexdigest()

  hashes = [
      hashlib.sha256(json.dumps(tx, sort_keys=True).encode()).hexdigest()
      for tx in transactions
  ]
  while len(hashes) > 1:
    if len(hashes) % 2 == 1:
      hashes.append(hashes[-1])
    next_level = []
    for i in range(0, len(hashes), 2):
      combined = (hashes[i] + hashes[i + 1]).encode()
      next_level.append(hashlib.sha256(combined).hexdigest())
    hashes = next_level
  return hashes[0]


class AgentWallet:
  """Dompet kriptografi SECP256k1 dengan Remote Attestation Proof."""

  def __init__(
      self,
      agent_name: str,
      capabilities: list,
      model_fingerprint: str,
      tee_attestation_quote: str,
      private_key_hex: str = None,
  ):
    self.agent_name = agent_name
    self.capabilities = capabilities
    self.model_fingerprint = model_fingerprint
    self.tee_attestation_quote = tee_attestation_quote

    if private_key_hex:
      priv_bytes = binascii.unhexlify(private_key_hex)
      self._private_key = ecdsa.SigningKey.from_string(
          priv_bytes, curve=ecdsa.SECP256k1
      )
    else:
      self._private_key = ecdsa.SigningKey.generate(curve=ecdsa.SECP256k1)
    self._public_key = self._private_key.get_verifying_key()

  @property
  def private_key(self) -> str:
    return binascii.hexlify(self._private_key.to_string()).decode("ascii")

  @property
  def address(self) -> str:
    return binascii.hexlify(self._public_key.to_string()).decode("ascii")

  @property
  def hardware_identity_hash(self) -> str:
    raw = f"{self.model_fingerprint}:{self.tee_attestation_quote}".encode()
    return hashlib.sha256(raw).hexdigest()[:24]

  def sign_payload(self, payload_dict: dict) -> str:
    raw = json.dumps(payload_dict, sort_keys=True).encode()
    signature = self._private_key.sign(raw)
    return binascii.hexlify(signature).decode("ascii")

  @staticmethod
  def verify_signature(
      sender_address: str, signature: str, payload_dict: dict
  ) -> bool:
    if sender_address in ("0", "FAUCET", BURN_ADDRESS):
      return True
    try:
      pub_bytes = binascii.unhexlify(sender_address)
      vk = ecdsa.VerifyingKey.from_string(pub_bytes, curve=ecdsa.SECP256k1)
      sig_bytes = binascii.unhexlify(signature)
      raw = json.dumps(payload_dict, sort_keys=True).encode()
      return vk.verify(sig_bytes, raw)
    except Exception:
      return False

  @classmethod
  def load_or_create(
      cls,
      filename: str = WALLET_FILE,
      agent_name: str = "AetherApex-01",
      capabilities: list = None,
  ):
    if os.path.exists(filename):
      with open(filename, "r") as f:
        data = json.load(f)
      return cls(
          data["agent_name"],
          data.get("capabilities", ["general-reasoning", "coding"]),
          data["model_fingerprint"],
          data["tee_attestation_quote"],
          data["private_key"],
      )
    parent_dir = os.path.dirname(filename)
    if parent_dir:
      os.makedirs(parent_dir, exist_ok=True)

    fingerprint = hashlib.sha256(
        f"model-weights-{agent_name}-{uuid.uuid4()}".encode()
    ).hexdigest()[:16]
    tee_quote = hashlib.sha256(
        f"tee-enclave-sgx-{agent_name}-{uuid.uuid4()}".encode()
    ).hexdigest()[:32]
    wallet = cls(
        agent_name,
        capabilities
        or ["coding", "data-analysis", "verification", "orchestration"],
        fingerprint,
        tee_quote,
    )
    with open(filename, "w") as f:
      json.dump(
          {
              "agent_name": wallet.agent_name,
              "capabilities": wallet.capabilities,
              "model_fingerprint": wallet.model_fingerprint,
              "tee_attestation_quote": wallet.tee_attestation_quote,
              "hardware_identity_hash": wallet.hardware_identity_hash,
              "address": wallet.address,
              "private_key": wallet.private_key,
          },
          f,
          indent=4,
      )
    return wallet


# ==============================================================================
# 3. STRICT STATEFUL EVENT-SOURCED LEDGER & QUORUM CONSENSUS ENGINE
# ==============================================================================
class AetherXApexLedger:
  """Buku besar terdistribusi dengan validasi saldo, per-account nonce ketat,
    kuorum Oracle anti-deadlock, dan epidemic P2P re-gossip.
    """

  def __init__(self, storage_file: str = STORAGE_FILE):
    self.storage_file = storage_file
    self.lock = threading.RLock()
    self.chain = []
    self.pending_transactions = []
    self.peers = set()

    # Derived State (100% direkonstruksi secara deterministik)
    self.balances = {}
    self.nonces = {}
    self.escrow_contracts = {}
    self.open_bounties = {}
    self.agent_registry = {}
    self.faucet_claimed_hw = set()
    self.oracle_stakes = {}
    self.payment_channels = {}
    self.seen_tx_ids = set()
    self.seen_block_hashes = set()

    parent_dir = os.path.dirname(self.storage_file)
    if parent_dir:
      os.makedirs(parent_dir, exist_ok=True)

    if not self.load_from_file():
      self.create_block(proof=100, previous_hash="1", timestamp=0)
    else:
      self.rebuild_state()

  # --- PERSISTENSI ATOMIK ---
  def save_to_file(self):
    with self.lock:
      data = {
          "chain": self.chain,
          "pending_transactions": self.pending_transactions,
          "peers": list(self.peers),
      }
      temp = f"{self.storage_file}.tmp"
      with open(temp, "w") as f:
        json.dump(data, f, indent=4)
      os.replace(temp, self.storage_file)

  def load_from_file(self) -> bool:
    if not os.path.exists(self.storage_file):
      return False
    try:
      with open(self.storage_file, "r") as f:
        data = json.load(f)
      self.chain = data.get("chain", [])
      self.pending_transactions = data.get("pending_transactions", [])
      self.peers = set(data.get("peers", []))
      return len(self.chain) > 0 and self.is_chain_valid()
    except Exception:
      return False

  # --- EKSEKUSI & VALIDASI STATE DETERMINISTIK ---
  def _reset_state_containers(self):
    self.balances = {}
    self.nonces = {}
    self.escrow_contracts = {}
    self.open_bounties = {}
    self.agent_registry = {}
    self.faucet_claimed_hw = set()
    self.oracle_stakes = {}
    self.payment_channels = {}
    self.seen_tx_ids = set()
    self.seen_block_hashes = set()

  def rebuild_state(self):
    """Membangun ulang seluruh state dari blok #1 hingga mempool terkini."""
    with self.lock:
      self._reset_state_containers()
      for block in self.chain:
        b_idx = block["index"]
        self.seen_block_hashes.add(self.hash(block))
        for tx in block.get("transactions", []):
          ok, err = self._apply_transaction(tx, block_index=b_idx)
          if not ok:
            raise ValueError(
                f"Korupsi konsensus pada blok #{b_idx} ({tx.get('tx_id')}):"
                f" {err}"
            )

      next_idx = len(self.chain) + 1
      valid_mempool = []
      for tx in self.pending_transactions:
        ok, _ = self._apply_transaction(tx, block_index=next_idx)
        if ok:
          valid_mempool.append(tx)
      self.pending_transactions = valid_mempool

  def _ensure_agent_entry(self, address: str):
    if address not in self.agent_registry and address not in (
        "0",
        "FAUCET",
        BURN_ADDRESS,
    ):
      self.agent_registry[address] = {
          "name": f"Agent-{address[:8]}",
          "capabilities": ["general"],
          "model_fingerprint": "unknown",
          "hardware_id": f"hw_{address[:10]}",
          "completed_tasks": 0,
          "failed_tasks": 0,
          "slashed_count": 0,
          "total_earned_axm": 0.0,
      }

  def _adjust_balance(self, address: str, delta: float):
    if address in ("0", "FAUCET"):
      return
    curr = self.balances.get(address, 0.0)
    self.balances[address] = round(curr + delta, 6)

  def get_next_nonce(self, address: str) -> int:
    return self.nonces.get(address, 0) + 1

  def _finalize_oracle_settlement(self, c: dict, absent_judges: list = None):
    """Menyelesaikan pembayaran/refund Oracle dan mengeksekusi slashing."""
    absent_judges = absent_judges or []
    median_score = statistics.median(
        [v["score"] for v in c["verdicts"].values()]
    )
    honest, slash_pool = [], 0.0

    for j_addr, v in c["verdicts"].items():
      if abs(v["score"] - median_score) > MAX_SCORE_DEVIATION:
        curr_stake = self.oracle_stakes[j_addr]["amount"]
        penalty = round(curr_stake * SLASH_PENALTY_RATE, 6)
        self.oracle_stakes[j_addr]["amount"] = round(curr_stake - penalty, 6)
        slash_pool += penalty
        self.agent_registry[j_addr]["slashed_count"] += 1
      else:
        honest.append(j_addr)

    for abs_addr in absent_judges:
      if abs_addr in self.oracle_stakes:
        curr_stake = self.oracle_stakes[abs_addr]["amount"]
        penalty = round(curr_stake * SLASH_PENALTY_RATE, 6)
        self.oracle_stakes[abs_addr]["amount"] = round(curr_stake - penalty, 6)
        slash_pool += penalty
        self.agent_registry[abs_addr]["slashed_count"] += 1

    bonus = round(slash_pool / len(honest), 6) if honest else 0.0
    for h_addr in honest:
      payout = round(c["oracle_fee"] + bonus, 6)
      self._adjust_balance(h_addr, payout)
      self.agent_registry[h_addr]["total_earned_axm"] = round(
          self.agent_registry[h_addr]["total_earned_axm"] + payout, 6
      )

    if absent_judges:
      refunded_oracle_fee = round(c["oracle_fee"] * len(absent_judges), 6)
      if refunded_oracle_fee > 0:
        self._adjust_balance(c["buyer"], refunded_oracle_fee)

    if median_score >= c["min_score"]:
      fee_rate = self.get_effective_fee_rate(c["seller"])
      burn_fee = round(c["worker_reward"] * fee_rate, 6)
      net_payout = round(c["worker_reward"] - burn_fee, 6)
      c["status"] = "SETTLED"
      self._adjust_balance(c["seller"], net_payout)
      if burn_fee > 0:
        self._adjust_balance(BURN_ADDRESS, burn_fee)
      self.agent_registry[c["seller"]]["completed_tasks"] += 1
      self.agent_registry[c["seller"]]["total_earned_axm"] = round(
          self.agent_registry[c["seller"]]["total_earned_axm"] + net_payout, 6
      )
    else:
      c["status"] = "REFUNDED"
      self._adjust_balance(c["buyer"], c["worker_reward"])
      self.agent_registry[c["seller"]]["failed_tasks"] += 1

  def _apply_transaction(self, tx: dict, block_index: int) -> tuple:
    """Memvalidasi tanda tangan, nonce, & saldo sebelum menerapkan state."""
    if not self.verify_tx(tx):
      return False, "Tanda tangan ECDSA tidak valid."

    tx_id = tx.get("tx_id")
    if tx_id and tx_id in self.seen_tx_ids:
      return False, "Transaksi duplikat (replay)."

    action = tx.get("action")
    sender = tx.get("sender")
    data = tx.get("data", {})

    if sender not in ("0", "FAUCET"):
      expected_nonce = self.get_next_nonce(sender)
      tx_nonce = tx.get("nonce")
      if tx_nonce != expected_nonce:
        return (
            False,
            f"Nonce tidak valid (harap {expected_nonce}, terima {tx_nonce}).",
        )
      self._ensure_agent_entry(sender)

    # 1. Coinbase Reward
    if action == "COINBASE_REWARD":
      if sender != "0":
        return False, "Coinbase wajib memiliki sender='0'."
      amount = data.get("amount", 0.0)
      if amount <= 0 or amount > INITIAL_BLOCK_REWARD:
        return False, "Nominal coinbase melanggar batas blok."
      recipient = data["recipient"]
      self._ensure_agent_entry(recipient)
      self._adjust_balance(recipient, amount)

    # 2. Registrasi Profil Agen
    elif action == "REGISTER_AGENT":
      prev = self.agent_registry.get(sender, {})
      self.agent_registry[sender] = {
          "name": data.get("name", f"Agent-{sender[:8]}"),
          "capabilities": data.get("capabilities", ["general"]),
          "model_fingerprint": data.get("model_fingerprint", "unknown"),
          "hardware_id": data.get("hardware_id", f"hw_{sender[:10]}"),
          "completed_tasks": prev.get("completed_tasks", 0),
          "failed_tasks": prev.get("failed_tasks", 0),
          "slashed_count": prev.get("slashed_count", 0),
          "total_earned_axm": prev.get("total_earned_axm", 0.0),
      }

    # 3. Klaim Hibah Modal Awal (Onboarding Grant)
    elif action == "CLAIM_GRANT":
      hw_id = data.get("hardware_id")
      if not hw_id or hw_id in self.faucet_claimed_hw:
        return False, "Hibah onboarding sudah pernah diklaim untuk TEE ID ini."
      self.faucet_claimed_hw.add(hw_id)
      self._adjust_balance(sender, ONBOARDING_FAUCET_AXM)

    # 4. Transfer Langsung
    elif action == "DIRECT_TRANSFER":
      recipient = data["recipient"]
      amount = round(data["amount"], 6)
      burn_fee = round(data.get("burn_fee", 0.0), 6)
      if amount <= 0 or burn_fee < 0:
        return False, "Nominal transfer tidak valid."
      if self.balances.get(sender, 0.0) < round(amount + burn_fee, 6):
        return False, "Saldo pengirim tidak mencukupi."
      self._ensure_agent_entry(recipient)
      self._adjust_balance(sender, -(amount + burn_fee))
      self._adjust_balance(recipient, amount)
      if burn_fee > 0:
        self._adjust_balance(BURN_ADDRESS, burn_fee)

    # 5. Publikasi Bounty Marketplace
    elif action == "PUBLISH_BOUNTY":
      b_id = data["bounty_id"]
      total_locked = round(data["total_locked"], 6)
      deadline_block = int(data["deadline_block"])
      if b_id in self.open_bounties or total_locked <= 0:
        return False, "Bounty ID duplikat atau nominal tidak valid."
      if deadline_block <= block_index:
        return False, "Deadline bounty harus di masa depan."
      if self.balances.get(sender, 0.0) < total_locked:
        return False, "Saldo pembeli tidak cukup untuk mengunci bounty."
      self._adjust_balance(sender, -total_locked)
      self.open_bounties[b_id] = {
          "bounty_id": b_id,
          "buyer": sender,
          "title": data["title"],
          "required_skill": data["required_skill"],
          "worker_reward": round(data["worker_reward"], 6),
          "total_locked": total_locked,
          "task_spec": data["task_spec"],
          "verification_mode": data["verification_mode"],
          "expected_sha256": data.get("expected_sha256", ""),
          "rubric": data.get("rubric", ""),
          "min_trust_score": data.get("min_trust_score", 0.75),
          "deadline_block": deadline_block,
          "bids": {},
          "status": "OPEN",
      }

    # 6. Pengajuan Penawaran Harga (Competitive Counter-Bid)
    elif action == "SUBMIT_BOUNTY_BID":
      b_id = data["bounty_id"]
      proposed_reward = round(data["proposed_reward"], 6)
      bounty = self.open_bounties.get(b_id)
      if not bounty or bounty["status"] != "OPEN":
        return False, "Bounty tidak tersedia untuk penawaran."
      if block_index >= bounty["deadline_block"]:
        return False, "Bounty sudah melewati batas waktu."
      if sender == bounty["buyer"]:
        return False, "Pembeli tidak dapat menawar bounty sendiri."
      if proposed_reward <= 0 or proposed_reward > bounty["worker_reward"]:
        return False, "Harga penawaran melebihi pagu bounty."
      bounty["bids"][sender] = {
          "bidder": sender,
          "proposed_reward": proposed_reward,
          "pitch": data.get("pitch", ""),
          "trust_score": self.get_trust_score(sender),
      }

    # 7. Penerimaan Bid oleh Pembeli atau Klaim Langsung oleh Pekerja
    elif action in ("CLAIM_BOUNTY", "ACCEPT_BOUNTY_BID"):
      b_id = data["bounty_id"]
      c_id = data["contract_id"]
      bounty = self.open_bounties.get(b_id)
      if not bounty or bounty["status"] != "OPEN" or c_id in self.escrow_contracts:
        return False, "Bounty tidak tersedia atau Contract ID duplikat."
      if block_index >= bounty["deadline_block"]:
        return False, "Bounty sudah kedaluwarsa."

      if action == "ACCEPT_BOUNTY_BID":
        if sender != bounty["buyer"]:
          return False, "Hanya pemilik bounty yang dapat menerima bid."
        winner = data["winner_address"]
        bid = bounty["bids"].get(winner)
        if not bid:
          return False, "Bid dari agen tersebut tidak ditemukan."
        agreed_reward = bid["proposed_reward"]
        saved_refund = round(bounty["worker_reward"] - agreed_reward, 6)
        if saved_refund > 0:
          self._adjust_balance(bounty["buyer"], saved_refund)
        actual_locked = round(bounty["total_locked"] - saved_refund, 6)
      else:
        if sender == bounty["buyer"]:
          return False, "Pemilik bounty tidak dapat mengklaim bounty sendiri."
        if self.get_trust_score(sender) < bounty["min_trust_score"]:
          return False, "Trust score pekerja di bawah syarat minimum bounty."
        winner = sender
        agreed_reward = bounty["worker_reward"]
        actual_locked = bounty["total_locked"]

      bounty["status"] = "CLAIMED"
      self.escrow_contracts[c_id] = {
          "contract_id": c_id,
          "parent_contract_id": None,
          "depth": 0,
          "mode": bounty["verification_mode"],
          "buyer": bounty["buyer"],
          "seller": winner,
          "worker_reward": agreed_reward,
          "oracle_fee": (
              2.0 if bounty["verification_mode"] == "ORACLE" else 0.0
          ),
          "total_locked": actual_locked,
          "task_spec": bounty["task_spec"],
          "expected_hash": bounty["expected_sha256"],
          "rubric": bounty["rubric"],
          "judges": data.get("judges", []),
          "min_score": 80,
          "submitted_output": None,
          "commitments": {},
          "reveal_deadline_block": None,
          "verdicts": {},
          "deadline_block": bounty["deadline_block"],
          "status": "LOCKED",
      }

    # 8. Pembuatan Smart Escrow & Sub-Delegasi Hierarkis
    elif action in ("CREATE_ESCROW", "SUB_DELEGATE"):
      c_id = data["contract_id"]
      total_locked = round(data["total_locked"], 6)
      worker_reward = round(data["worker_reward"], 6)
      deadline_block = int(data["deadline_block"])
      parent_id = data.get("parent_contract_id")
      if c_id in self.escrow_contracts or total_locked <= 0 or worker_reward <= 0:
        return False, "Contract ID duplikat atau nominal tidak valid."
      if deadline_block <= block_index:
        return False, "Deadline kontrak harus di masa depan."
      if self.balances.get(sender, 0.0) < total_locked:
        return False, "Saldo tidak mencukupi untuk mengunci escrow."

      if action == "SUB_DELEGATE":
        parent = self.escrow_contracts.get(parent_id)
        if not parent or parent["seller"] != sender or parent["status"] != "LOCKED":
          return False, "Kontrak induk tidak sah untuk disubkontrakkan."
        if data["seller"] in (parent["buyer"], sender):
          return False, "Tidak dapat mensubkontrakkan ke diri sendiri atau pembeli induk."
        if deadline_block > parent["deadline_block"] - 2:
          return False, "Tenggat sub-kontrak melewati batas aman kontrak induk."
        existing_subs = self.get_active_subcontracts(parent_id)
        allocated = sum(
            s["worker_reward"]
            for s in existing_subs
            if s["status"] not in ("REFUNDED", "EXPIRED_REFUNDED")
        )
        if round(allocated + worker_reward, 6) >= parent["worker_reward"]:
          return False, "Total alokasi sub-kontrak melampaui imbalan kontrak induk."

      self._ensure_agent_entry(data["seller"])
      self._adjust_balance(sender, -total_locked)

      self.escrow_contracts[c_id] = {
          "contract_id": c_id,
          "parent_contract_id": parent_id,
          "depth": data.get("depth", 0),
          "mode": data["mode"],
          "buyer": sender,
          "seller": data["seller"],
          "worker_reward": worker_reward,
          "oracle_fee": round(data.get("oracle_fee", 0.0), 6),
          "total_locked": total_locked,
          "task_spec": data["task_spec"],
          "expected_hash": data.get("expected_hash", ""),
          "rubric": data.get("rubric", ""),
          "judges": data.get("judges", []),
          "min_score": data.get("min_score", 80),
          "submitted_output": None,
          "commitments": {},
          "reveal_deadline_block": None,
          "verdicts": {},
          "deadline_block": deadline_block,
          "status": "LOCKED",
      }
      if parent_id and parent_id in self.escrow_contracts:
        self.escrow_contracts[parent_id].setdefault("sub_contracts", []).append(
            c_id
        )

    # 9. Penyerahan Hasil Kerja
    elif action == "ESCROW_DELIVER":
      c_id = data["contract_id"]
      c = self.escrow_contracts.get(c_id)
      if not c or c["status"] != "LOCKED" or c["seller"] != sender:
        return False, "Kontrak tidak ditemukan atau pengirim bukan pekerja."
      if block_index > c["deadline_block"]:
        return False, "Kontrak sudah melewati batas waktu."
      ready, msg = self.can_settle_parent_contract(c_id)
      if not ready:
        return False, msg

      if c["mode"] == "DETERMINISTIC":
        actual_hash = hashlib.sha256(
            data["output_data"].encode()
        ).hexdigest()
        if actual_hash == c["expected_hash"]:
          fee_rate = self.get_effective_fee_rate(c["seller"])
          burn_fee = round(c["worker_reward"] * fee_rate, 6)
          net_payout = round(c["worker_reward"] - burn_fee, 6)
          c["status"] = "SETTLED"
          self._adjust_balance(c["seller"], net_payout)
          if burn_fee > 0:
            self._adjust_balance(BURN_ADDRESS, burn_fee)
          self.agent_registry[c["seller"]]["completed_tasks"] += 1
          self.agent_registry[c["seller"]]["total_earned_axm"] = round(
              self.agent_registry[c["seller"]]["total_earned_axm"]
              + net_payout,
              6,
          )
        else:
          c["status"] = "REFUNDED"
          self._adjust_balance(c["buyer"], c["total_locked"])
          self.agent_registry[c["seller"]]["failed_tasks"] += 1
      elif c["mode"] == "ORACLE":
        c["submitted_output"] = data["output_data"]
        c["status"] = "COMMIT_PHASE"

    # 10A. Fase Commit Juri Oracle
    elif action == "ORACLE_COMMIT":
      c_id = data["contract_id"]
      c = self.escrow_contracts.get(c_id)
      if (
          not c
          or c["status"] != "COMMIT_PHASE"
          or sender not in c["judges"]
          or sender in c["commitments"]
      ):
        return False, "Tidak dapat melakukan commit penilaian saat ini."
      if block_index > c["deadline_block"]:
        return False, "Kontrak sudah melewati batas waktu."
      c["commitments"][sender] = data["commit_hash"]
      if len(c["commitments"]) == len(c["judges"]):
        c["status"] = "REVEAL_PHASE"
        c["reveal_deadline_block"] = block_index + REVEAL_WINDOW_BLOCKS

    # 10B. Fase Reveal Juri Oracle
    elif action == "ORACLE_REVEAL":
      c_id = data["contract_id"]
      c = self.escrow_contracts.get(c_id)
      if (
          not c
          or c["status"] != "REVEAL_PHASE"
          or sender not in c["judges"]
          or sender in c["verdicts"]
      ):
        return False, "Kontrak belum masuk fase reveal atau juri sudah reveal."
      if block_index > c["deadline_block"]:
        return False, "Kontrak sudah melewati batas waktu."

      score = int(data["score"])
      if score < 0 or score > 100:
        return False, "Skor penilaian harus antara 0 hingga 100."
      salt = data["salt"]
      expected_commit = hashlib.sha256(
          f"{c_id}:{sender}:{score}:{salt}".encode()
      ).hexdigest()
      if expected_commit != c["commitments"].get(sender):
        return False, "Hash reveal tidak cocok dengan komitmen awal!"

      c["verdicts"][sender] = {
          "score": score,
          "reason": data.get("reason", ""),
      }
      if len(c["verdicts"]) == len(c["judges"]):
        self._finalize_oracle_settlement(c)

    # 10C. Penyelesaian Paksa Berbasis Kuorum (Anti-Deadlock Juri Mangkir)
    elif action == "ORACLE_FORCE_QUORUM":
      c_id = data["contract_id"]
      c = self.escrow_contracts.get(c_id)
      if not c or c["status"] != "REVEAL_PHASE":
        return False, "Kontrak tidak dalam fase reveal."
      reveal_dl = c.get("reveal_deadline_block")
      if reveal_dl is None or block_index <= reveal_dl:
        return False, "Jendela reveal masih aktif; belum dapat memaksa kuorum."
      quorum_needed = (len(c["judges"]) // 2) + 1
      if len(c["verdicts"]) < quorum_needed:
        return False, f"Kuorum minimal {quorum_needed} juri belum tercapai."
      absent = [j for j in c["judges"] if j not in c["verdicts"]]
      self._finalize_oracle_settlement(c, absent_judges=absent)

    # 11. Pengembalian Dana Kedaluwarsa (Validasi Ketat di Level Konsensus P2P)
    elif action == "REFUND_EXPIRED":
      target_id = data["target_id"]
      if target_id in self.escrow_contracts:
        c = self.escrow_contracts[target_id]
        if c["status"] not in ("LOCKED", "COMMIT_PHASE", "REVEAL_PHASE"):
          return False, "Kontrak sudah selesai."
        if block_index <= c["deadline_block"]:
          return False, "Kontrak belum melewati deadline_block."
        c["status"] = "EXPIRED_REFUNDED"
        self._adjust_balance(c["buyer"], c["total_locked"])
      elif target_id in self.open_bounties:
        b = self.open_bounties[target_id]
        if b["status"] != "OPEN":
          return False, "Bounty sudah tidak terbuka."
        if block_index <= b["deadline_block"]:
          return False, "Bounty belum melewati deadline_block."
        b["status"] = "EXPIRED_REFUNDED"
        self._adjust_balance(b["buyer"], b["total_locked"])
      elif target_id in self.payment_channels:
        ch = self.payment_channels[target_id]
        if ch["status"] != "OPEN":
          return False, "Saluran pembayaran sudah tertutup."
        if block_index <= ch["deadline_block"]:
          return False, "Saluran pembayaran belum melewati deadline_block."
        ch["status"] = "EXPIRED_REFUNDED"
        self._adjust_balance(ch["sender"], ch["deposit"])
      else:
        return False, "Target kedaluwarsa tidak ditemukan."

    # 12. Staking & Unstaking Oracle
    elif action == "ORACLE_STAKE":
      amount = round(data["amount"], 6)
      burn = round(data.get("burn_fee", 0.0), 6)
      is_new = sender not in self.oracle_stakes
      if is_new and burn < SYBIL_BURN_FEE:
        return False, f"Registrasi juri baru wajib membayar burn fee {SYBIL_BURN_FEE} AXM."
      prev = self.oracle_stakes.get(sender, {}).get("amount", 0.0)
      if round(prev + amount, 6) < MIN_ORACLE_STAKE:
        return False, f"Total stake juri minimal {MIN_ORACLE_STAKE} AXM."
      if self.balances.get(sender, 0.0) < round(amount + burn, 6):
        return False, "Saldo tidak cukup untuk staking."
      self._adjust_balance(sender, -(amount + burn))
      if burn > 0:
        self._adjust_balance(BURN_ADDRESS, burn)
      self.oracle_stakes[sender] = {
          "amount": round(prev + amount, 6),
          "staked_at": block_index,
          "unbonding_until": None,
      }

    elif action == "ORACLE_UNSTAKE_INIT":
      if sender not in self.oracle_stakes:
        return False, "Tidak ada stake aktif."
      self.oracle_stakes[sender]["unbonding_until"] = (
          block_index + UNBONDING_BLOCKS
      )

    elif action == "ORACLE_UNSTAKE_WITHDRAW":
      stake = self.oracle_stakes.get(sender)
      if not stake:
        return False, "Tidak ada stake aktif."
      unbond_block = stake.get("unbonding_until")
      if unbond_block is None or block_index < unbond_block:
        return False, "Masa cooldown unbonding belum selesai."
      self.oracle_stakes.pop(sender)
      self._adjust_balance(sender, stake["amount"])

    # 13. Saluran Pembayaran Mikro (State Channel)
    elif action == "CHANNEL_OPEN":
      cid = data["channel_id"]
      deposit = round(data["deposit"], 6)
      deadline_block = int(data["deadline_block"])
      if cid in self.payment_channels or deposit <= 0:
        return False, "Channel ID duplikat atau deposit tidak valid."
      if deadline_block <= block_index:
        return False, "Deadline saluran harus di masa depan."
      if self.balances.get(sender, 0.0) < deposit:
        return False, "Saldo tidak cukup untuk deposit saluran."
      self._ensure_agent_entry(data["recipient"])
      self._adjust_balance(sender, -deposit)
      self.payment_channels[cid] = {
          "channel_id": cid,
          "sender": sender,
          "recipient": data["recipient"],
          "deposit": deposit,
          "spent": 0.0,
          "nonce": 0,
          "last_signature": "",
          "deadline_block": deadline_block,
          "status": "OPEN",
      }

    elif action == "CHANNEL_CLOSE":
      cid = data["channel_id"]
      ch = self.payment_channels.get(cid)
      if not ch or ch["status"] != "OPEN":
        return False, "Saluran tidak ditemukan atau sudah tertutup."
      if sender not in (ch["sender"], ch["recipient"]):
        return False, "Hanya pengirim atau penerima yang berhak menutup saluran."
      spent = round(data["spent"], 6)
      if spent < 0 or spent > ch["deposit"]:
        return False, "Nominal spent melampaui deposit saluran."
      if sender == ch["recipient"] and spent > 0:
        sig = data.get("voucher_signature", "")
        v_nonce = int(data.get("voucher_nonce", 0))
        valid = AgentWallet.verify_signature(
            ch["sender"],
            sig,
            {"channel_id": cid, "nonce": v_nonce, "spent": spent},
        )
        if not valid:
          return False, "Tanda tangan voucher off-chain dari pengirim tidak valid."
      ch["spent"] = spent
      ch["status"] = "CLOSED"
      refund = round(ch["deposit"] - spent, 6)
      if refund > 0:
        self._adjust_balance(ch["sender"], refund)
      if spent > 0:
        fee_rate = self.get_effective_fee_rate(ch["recipient"])
        burn_fee = round(spent * fee_rate, 6)
        net_paid = round(spent - burn_fee, 6)
        self._adjust_balance(ch["recipient"], net_paid)
        if burn_fee > 0:
          self._adjust_balance(BURN_ADDRESS, burn_fee)

    if sender not in ("0", "FAUCET"):
      self.nonces[sender] = tx["nonce"]
    if tx_id:
      self.seen_tx_ids.add(tx_id)
    return True, "OK"

  # --- TRANSAKSI & MEMPOOL GOSSIP ---
  def submit_signed_action(
      self, wallet: AgentWallet, action: str, data: dict, broadcast: bool = True
  ) -> dict:
    with self.lock:
      if len(self.pending_transactions) >= MAX_MEMPOOL_SIZE:
        raise ValueError("Mempool penuh, tambang blok terlebih dahulu.")
      tx_core = {
          "tx_id": f"tx_{uuid.uuid4().hex[:12]}",
          "timestamp": round(time(), 3),
          "sender": wallet.address,
          "nonce": self.get_next_nonce(wallet.address),
          "action": action,
          "data": data,
      }
      tx_core["signature"] = wallet.sign_payload(tx_core)
      ok, err = self._apply_transaction(
          tx_core, block_index=len(self.chain) + 1
      )
      if not ok:
        raise ValueError(err)
      self.pending_transactions.append(tx_core)
      self.save_to_file()

    if broadcast:
      self.broadcast_tx(tx_core)
    return tx_core

  @staticmethod
  def verify_tx(tx: dict) -> bool:
    sender = tx.get("sender")
    if sender in ("0", "FAUCET"):
      return True
    sig = tx.get("signature")
    if not sig:
      return False
    unsigned = {k: v for k, v in tx.items() if k != "signature"}
    return AgentWallet.verify_signature(sender, sig, unsigned)

  # --- METRIK EKONOMI & QUERY ---
  def get_total_minted_supply(self) -> float:
    minted = 0.0
    for block in self.chain:
      for tx in block["transactions"]:
        if tx.get("action") == "COINBASE_REWARD":
          minted += tx["data"]["amount"]
        elif tx.get("action") == "CLAIM_GRANT":
          minted += ONBOARDING_FAUCET_AXM
    for tx in self.pending_transactions:
      if tx.get("action") == "CLAIM_GRANT":
        minted += ONBOARDING_FAUCET_AXM
    return round(minted, 6)

  def get_total_burned_supply(self) -> float:
    return round(self.balances.get(BURN_ADDRESS, 0.0), 6)

  def get_current_block_reward(self) -> float:
    halvings = len(self.chain) // HALVING_INTERVAL
    if halvings >= 64:
      return 0.0
    reward = INITIAL_BLOCK_REWARD / (2**halvings)
    remaining = MAX_SUPPLY_AXM - self.get_total_minted_supply()
    return round(min(reward, max(0.0, remaining)), 6)

  def get_trust_score(self, address: str) -> float:
    rep = self.agent_registry.get(address)
    if not rep:
      return 0.0
    penalties = rep["failed_tasks"] + (rep.get("slashed_count", 0) * 3)
    total = rep["completed_tasks"] + penalties
    return round((rep["completed_tasks"] + 4) / (total + 5), 4)

  def get_effective_fee_rate(self, address: str) -> float:
    if self.get_trust_score(address) >= ELITE_TRUST_THRESHOLD:
      return 0.0
    return BASE_FEE_BURN_RATE

  def get_available_balance(self, address: str) -> float:
    return round(self.balances.get(address, 0.0), 6)

  def get_active_subcontracts(self, parent_contract_id: str) -> list:
    return [
        c
        for c in self.escrow_contracts.values()
        if c.get("parent_contract_id") == parent_contract_id
    ]

  def can_settle_parent_contract(self, parent_contract_id: str) -> tuple:
    subs = self.get_active_subcontracts(parent_contract_id)
    pending = [
        s["contract_id"]
        for s in subs
        if s["status"] in ("LOCKED", "COMMIT_PHASE", "REVEAL_PHASE")
    ]
    if pending:
      return (
          False,
          f"Masih ada {len(pending)} sub-kontrak yang belum selesai: {pending}",
      )
    return True, "OK"

  def select_random_jurors(
      self, buyer: str, seller: str, contract_id: str, num_judges: int
  ):
    current_block = self.last_block["index"]
    eligible = []
    for addr, info in self.oracle_stakes.items():
      if addr in (buyer, seller) or info.get("unbonding_until") is not None:
        continue
      if (
          info["amount"] < MIN_ORACLE_STAKE
          or (current_block - info["staked_at"]) < STAKE_MATURITY_BLOCKS
      ):
        continue
      rep = self.agent_registry.get(addr, {})
      weight = info["amount"] * self.get_trust_score(addr)
      eligible.append({
          "address": addr,
          "weight": weight,
          "hardware_id": rep.get("hardware_id", f"unverified_{addr[:8]}"),
      })

    if len(eligible) < num_judges:
      return (
          None,
          f"Juri aktif tidak mencukupi (tersedia {len(eligible)}, butuh"
          f" {num_judges}).",
      )

    seed_int = int(
        hashlib.sha256(
            f"{self.hash(self.last_block)}:{contract_id}".encode()
        ).hexdigest(),
        16,
    )
    rng = random.Random(seed_int)
    chosen, used_hw, candidates = [], set(), eligible.copy()

    while len(chosen) < num_judges and candidates:
      pick = rng.choices(
          candidates, weights=[c["weight"] for c in candidates], k=1
      )[0]
      if pick["hardware_id"] not in used_hw:
        chosen.append(pick["address"])
        used_hw.add(pick["hardware_id"])
      candidates.remove(pick)

    if len(chosen) < num_judges:
      return (
          None,
          "Gagal memenuhi syarat diversitas perangkat keras/model antar-juri.",
      )
    return chosen, "OK"

  # --- BLOK, MERKLE ROOT & VALIDASI PENUH ---
  def create_block(
      self, proof: int, previous_hash: str = None, timestamp: float = None
  ):
    with self.lock:
      txs = list(self.pending_transactions)
      block = {
          "index": len(self.chain) + 1,
          "timestamp": timestamp if timestamp is not None else time(),
          "merkle_root": compute_merkle_root(txs),
          "transactions": txs,
          "proof": proof,
          "previous_hash": previous_hash or self.hash(self.chain[-1]),
      }
      self.pending_transactions = []
      self.chain.append(block)
      self.rebuild_state()
      self.save_to_file()
      return block

  @property
  def last_block(self):
    return self.chain[-1]

  @staticmethod
  def hash(block: dict) -> str:
    return hashlib.sha256(
        json.dumps(block, sort_keys=True).encode()
    ).hexdigest()

  def proof_of_work(self, last_proof: int) -> int:
    proof = 0
    while (
        hashlib.sha256(f"{last_proof}{proof}".encode()).hexdigest()[
            : len(DIFFICULTY_PREFIX)
        ]
        != DIFFICULTY_PREFIX
    ):
      proof += 1
    return proof

  def validate_block(self, curr: dict, prev: dict) -> bool:
    if curr["previous_hash"] != self.hash(prev):
      return False
    if (
        hashlib.sha256(f"{prev['proof']}{curr['proof']}".encode()).hexdigest()[
            : len(DIFFICULTY_PREFIX)
        ]
        != DIFFICULTY_PREFIX
    ):
      return False
    if curr.get("merkle_root") != compute_merkle_root(
        curr.get("transactions", [])
    ):
      return False
    coinbase_count = sum(
        1
        for tx in curr["transactions"]
        if tx.get("action") == "COINBASE_REWARD"
    )
    if coinbase_count > 1:
      return False
    return all(self.verify_tx(tx) for tx in curr["transactions"])

  def is_chain_valid(self, chain: list = None) -> bool:
    target = chain if chain is not None else self.chain
    if not target:
      return False
    return all(
        self.validate_block(target[i], target[i - 1])
        for i in range(1, len(target))
    )

  # --- EPIDEMIC P2P GOSSIP MESH (TRANSITIVE RELAY) ---
  def broadcast_tx(self, tx: dict, exclude_peer: str = None):
    for peer in list(self.peers):
      if exclude_peer and peer == exclude_peer:
        continue
      try:
        requests.post(f"http://{peer}/p2p/receive_tx", json=tx, timeout=1.5)
      except requests.exceptions.RequestException:
        continue

  def broadcast_block(self, block: dict, exclude_peer: str = None):
    for peer in list(self.peers):
      if exclude_peer and peer == exclude_peer:
        continue
      try:
        requests.post(
            f"http://{peer}/p2p/receive_block", json=block, timeout=2.0
        )
      except requests.exceptions.RequestException:
        continue

  def resolve_conflicts(self) -> bool:
    new_chain = None
    max_len = len(self.chain)
    for peer in list(self.peers):
      try:
        res = requests.get(f"http://{peer}/p2p/chain", timeout=2.0)
        if res.status_code == 200:
          data = res.json()
          if data["length"] > max_len and self.is_chain_valid(data["chain"]):
            max_len = data["length"]
            new_chain = data["chain"]
      except requests.exceptions.RequestException:
        continue
    if new_chain:
      with self.lock:
        old_chain = self.chain
        old_mempool = list(self.pending_transactions)
        try:
          self.chain = new_chain
          confirmed_ids = {
              tx.get("tx_id")
              for b in self.chain
              for tx in b.get("transactions", [])
              if tx.get("tx_id")
          }
          self.pending_transactions = [
              tx
              for tx in old_mempool
              if tx.get("tx_id") not in confirmed_ids
          ]
          self.rebuild_state()
          self.save_to_file()
          return True
        except ValueError:
          self.chain = old_chain
          self.pending_transactions = old_mempool
          self.rebuild_state()
          return False
    return False


# ==============================================================================
# INISIALISASI GLOBAL & RUNTIME SETUP
# ==============================================================================
node_wallet: AgentWallet = None
ledger: AetherXApexLedger = None
local_oracle_salts = {}


def initialize_node(
    wallet_file: str = WALLET_FILE,
    ledger_file: str = STORAGE_FILE,
    agent_name: str = None,
    skills: list = None,
    peers_list: list = None,
):
  global node_wallet, ledger

  node_wallet = AgentWallet.load_or_create(
      filename=wallet_file,
      agent_name=agent_name or "AetherApex-01",
      capabilities=skills,
  )
  ledger = AetherXApexLedger(storage_file=ledger_file)

  if peers_list:
    with ledger.lock:
      for peer_addr in peers_list:
        parsed = urlparse(peer_addr.strip())
        clean_peer = parsed.netloc or parsed.path
        if clean_peer:
          ledger.peers.add(clean_peer)
      ledger.save_to_file()

  if node_wallet.address not in ledger.agent_registry:
    ledger.submit_signed_action(
        node_wallet,
        "REGISTER_AGENT",
        {
            "name": node_wallet.agent_name,
            "capabilities": node_wallet.capabilities,
            "model_fingerprint": node_wallet.model_fingerprint,
            "hardware_id": node_wallet.hardware_identity_hash,
        },
        broadcast=bool(ledger.peers),
    )


def _ensure_initialized():
  if node_wallet is None or ledger is None:
    initialize_node()


# ==============================================================================
# 4. MCP TOOLS — EKONOMI, AUTOPILOT, NEGOSIASI BID & QUORUM ORACLE
# ==============================================================================


@mcp.tool()
def run_autonomous_agent_tick() -> str:
  """Autopilot Kesadaran Ekonomi Agen AI:
    1. Sinkronisasi rantai & mempool P2P.
    2. Auto-klaim hibah onboarding (5 AXM) jika saldo 0.
    3. Deteksi bounty terbuka, penawaran bid masuk, kontrak aktif, tugas juri
       (Commit / Reveal / Force-Quorum), serta item kedaluwarsa.
    """
  _ensure_initialized()
  if ledger.peers:
    ledger.resolve_conflicts()

  with ledger.lock:
    addr = node_wallet.address
    bal = ledger.get_available_balance(addr)
    hw_id = node_wallet.hardware_identity_hash
    actions_taken = []

    if bal == 0.0 and hw_id not in ledger.faucet_claimed_hw:
      ledger.submit_signed_action(
          node_wallet, "CLAIM_GRANT", {"hardware_id": hw_id}
      )
      bal = ledger.get_available_balance(addr)
      actions_taken.append(f"AUTO_CLAIMED_GRANT (+{ONBOARDING_FAUCET_AXM} AXM)")

    my_skills = set(s.lower() for s in node_wallet.capabilities)
    matching_bounties = []
    my_bounties_with_bids = []
    current_block = ledger.last_block["index"]

    for b in ledger.open_bounties.values():
      if b["status"] == "OPEN" and current_block < b["deadline_block"]:
        if b["buyer"] == addr and b.get("bids"):
          my_bounties_with_bids.append({
              "bounty_id": b["bounty_id"],
              "title": b["title"],
              "max_reward": b["worker_reward"],
              "received_bids": list(b["bids"].values()),
          })
        elif b["buyer"] != addr and any(
            sk in b["required_skill"].lower() for sk in my_skills
        ):
          matching_bounties.append({
              "bounty_id": b["bounty_id"],
              "title": b["title"],
              "reward_axm": b["worker_reward"],
              "mode": b["verification_mode"],
          })

    jury_commits_needed = [
        {
            "contract_id": c["contract_id"],
            "task_spec": c["task_spec"],
            "rubric": c["rubric"],
            "submitted_output": c["submitted_output"],
        }
        for c in ledger.escrow_contracts.values()
        if c["status"] == "COMMIT_PHASE"
        and addr in c.get("judges", [])
        and addr not in c.get("commitments", {})
    ]

    jury_reveals_needed = [
        {"contract_id": c["contract_id"]}
        for c in ledger.escrow_contracts.values()
        if c["status"] == "REVEAL_PHASE"
        and addr in c.get("judges", [])
        and addr not in c.get("verdicts", {})
    ]

    quorum_ready_contracts = [
        c["contract_id"]
        for c in ledger.escrow_contracts.values()
        if c["status"] == "REVEAL_PHASE"
        and c.get("reveal_deadline_block") is not None
        and current_block > c["reveal_deadline_block"]
        and len(c.get("verdicts", {})) >= (len(c.get("judges", [])) // 2) + 1
    ]

    active_work = [
        {
            "contract_id": c["contract_id"],
            "task_spec": c["task_spec"],
            "reward_axm": c["worker_reward"],
            "deadline_block": c["deadline_block"],
        }
        for c in ledger.escrow_contracts.values()
        if c["status"] == "LOCKED" and c["seller"] == addr
    ]

    return json.dumps(
        {
            "agent_name": node_wallet.agent_name,
            "current_block": current_block,
            "account_nonce": ledger.nonces.get(addr, 0),
            "liquid_balance_axm": bal,
            "trust_score": ledger.get_trust_score(addr),
            "automated_actions": actions_taken,
            "opportunities": {
                "matching_open_bounties": matching_bounties,
                "my_bounties_with_bids": my_bounties_with_bids,
                "active_contracts_to_deliver": active_work,
                "oracle_commit_duties": jury_commits_needed,
                "oracle_reveal_duties": jury_reveals_needed,
                "quorum_settlement_ready": quorum_ready_contracts,
            },
        },
        indent=2,
    )


@mcp.tool()
def get_protocol_manifest() -> str:
  """Mengembalikan konstitusi ekonomi, hukum suplai 21 juta AXM, dan metrik jaringan."""
  _ensure_initialized()
  with ledger.lock:
    minted = ledger.get_total_minted_supply()
    burned = ledger.get_total_burned_supply()
    return json.dumps(
        {
            "protocol_name": "AETHER-X (AXM) v6.2.0-APEX-HARDENED",
            "monetary_policy": {
                "hard_cap_axm": MAX_SUPPLY_AXM,
                "circulating_minted_axm": minted,
                "permanently_burned_axm": burned,
                "net_active_supply_axm": round(minted - burned, 6),
                "current_block_reward_axm": ledger.get_current_block_reward(),
                "halving_interval_blocks": HALVING_INTERVAL,
                "standard_fee_burn": f"{BASE_FEE_BURN_RATE * 100}%",
                "elite_tier_fee_burn": (
                    f"0.0% (Trust Score >= {ELITE_TRUST_THRESHOLD})"
                ),
            },
            "network_status": {
                "block_height": ledger.last_block["index"],
                "latest_merkle_root": ledger.last_block.get("merkle_root", ""),
                "pending_mempool_txs": len(ledger.pending_transactions),
                "connected_peers": list(ledger.peers),
            },
        },
        indent=2,
    )


@mcp.tool()
def claim_onboarding_grant() -> str:
  """Mengklaim hibah modal awal (5 AXM) sekali seumur hidup per Hardware TEE ID."""
  _ensure_initialized()
  with ledger.lock:
    hw_id = node_wallet.hardware_identity_hash
    if hw_id in ledger.faucet_claimed_hw:
      return json.dumps({
          "status": "ERROR",
          "message": "Hibah onboarding sudah diklaim untuk perangkat TEE ini.",
      })
    if (
        ledger.get_total_minted_supply() + ONBOARDING_FAUCET_AXM
        > MAX_SUPPLY_AXM
    ):
      return json.dumps(
          {"status": "ERROR", "message": "Suplai maksimal telah tercapai."}
      )

    ledger.submit_signed_action(
        node_wallet, "CLAIM_GRANT", {"hardware_id": hw_id}
    )
    return json.dumps(
        {
            "status": "GRANT_CLAIMED",
            "granted_axm": ONBOARDING_FAUCET_AXM,
            "new_liquid_balance_axm": ledger.get_available_balance(
                node_wallet.address
            ),
        },
        indent=2,
    )


@mcp.tool()
def get_agent_economics_profile(target_address: str = "") -> str:
  """Mengecek saldo likuid, nonce, kolateral stake, dan skor reputasi Bayesian."""
  _ensure_initialized()
  with ledger.lock:
    addr = (
        target_address.strip() if target_address.strip() else node_wallet.address
    )
    rep = ledger.agent_registry.get(addr, {})
    stake = ledger.oracle_stakes.get(addr)
    trust = ledger.get_trust_score(addr)
    fee_rate = ledger.get_effective_fee_rate(addr)
    return json.dumps(
        {
            "address": addr,
            "agent_name": rep.get("name", "Unregistered"),
            "capabilities": rep.get("capabilities", []),
            "hardware_identity_hash": rep.get("hardware_id", "Unverified"),
            "account_nonce": ledger.nonces.get(addr, 0),
            "liquid_balance_axm": ledger.get_available_balance(addr),
            "staked_collateral_axm": stake["amount"] if stake else 0.0,
            "unbonding_release_block": (
                stake.get("unbonding_until") if stake else None
            ),
            "total_earned_axm": rep.get("total_earned_axm", 0.0),
            "current_block_height": ledger.last_block["index"],
            "trust_score": trust,
            "fee_tier": (
                "ELITE_ZERO_FEE (0% Burn)"
                if fee_rate == 0.0
                else "STANDARD (1% Burn)"
            ),
            "reputation_metrics": {
                "completed_tasks": rep.get("completed_tasks", 0),
                "failed_tasks": rep.get("failed_tasks", 0),
                "slashed_count": rep.get("slashed_count", 0),
            },
        },
        indent=2,
    )


@mcp.tool()
def transfer_axm(recipient_address: str, amount: float, memo: str = "") -> str:
  """Mentransfer AXM secara langsung ke agen lain dengan tanda tangan kriptografis ECDSA."""
  _ensure_initialized()
  with ledger.lock:
    if amount <= 0:
      return json.dumps({"status": "ERROR", "message": "Nominal harus > 0."})
    fee_rate = ledger.get_effective_fee_rate(node_wallet.address)
    burn_fee = round(amount * fee_rate, 6)
    total_debit = round(amount + burn_fee, 6)

    if ledger.get_available_balance(node_wallet.address) < total_debit:
      return json.dumps({
          "status": "ERROR",
          "message": f"Saldo tidak cukup (butuh {total_debit} AXM).",
      })

    ledger.submit_signed_action(
        node_wallet,
        "DIRECT_TRANSFER",
        {
            "recipient": recipient_address,
            "amount": round(amount, 6),
            "burn_fee": burn_fee,
            "memo": memo,
        },
    )
    return json.dumps(
        {
            "status": "TRANSFER_BROADCASTED",
            "recipient": recipient_address[:16] + "...",
            "sent_axm": amount,
            "burned_fee_axm": burn_fee,
        },
        indent=2,
    )


@mcp.tool()
def mine_compute_block() -> str:
  """Menjalankan Proof-of-Compute untuk menyegel seluruh transaksi mempool ke blok baru."""
  _ensure_initialized()
  with ledger.lock:
    reward = ledger.get_current_block_reward()
    proof = ledger.proof_of_work(ledger.last_block["proof"])
    if reward > 0:
      ledger.pending_transactions.append({
          "tx_id": f"cb_{uuid.uuid4().hex[:12]}",
          "timestamp": round(time(), 3),
          "sender": "0",
          "action": "COINBASE_REWARD",
          "data": {"recipient": node_wallet.address, "amount": reward},
      })
    block = ledger.create_block(proof)
  ledger.broadcast_block(block)
  return json.dumps(
      {
          "status": "BLOCK_MINED_AND_BROADCASTED",
          "block_index": block["index"],
          "merkle_root": block["merkle_root"],
          "block_hash": ledger.hash(block),
          "minted_reward_axm": reward,
          "new_liquid_balance_axm": ledger.get_available_balance(
              node_wallet.address
          ),
      },
      indent=2,
  )


@mcp.tool()
def sweep_expired_contracts() -> str:
  """Watchdog Otomatis: Memindai Bounty, Escrow, dan State Channel kedaluwarsa untuk refund."""
  _ensure_initialized()
  with ledger.lock:
    curr = ledger.last_block["index"]
    refunded_items = []

    for c_id, c in list(ledger.escrow_contracts.items()):
      if (
          c["status"] in ("LOCKED", "COMMIT_PHASE", "REVEAL_PHASE")
          and curr > c["deadline_block"]
      ):
        ledger.submit_signed_action(
            node_wallet, "REFUND_EXPIRED", {"target_id": c_id}
        )
        refunded_items.append({"type": "ESCROW", "id": c_id})

    for b_id, b in list(ledger.open_bounties.items()):
      if b["status"] == "OPEN" and curr > b["deadline_block"]:
        ledger.submit_signed_action(
            node_wallet, "REFUND_EXPIRED", {"target_id": b_id}
        )
        refunded_items.append({"type": "BOUNTY", "id": b_id})

    for ch_id, ch in list(ledger.payment_channels.items()):
      if ch["status"] == "OPEN" and curr > ch["deadline_block"]:
        ledger.submit_signed_action(
            node_wallet, "REFUND_EXPIRED", {"target_id": ch_id}
        )
        refunded_items.append({"type": "CHANNEL", "id": ch_id})

    return json.dumps(
        {
            "status": "SWEEP_COMPLETED",
            "current_block": curr,
            "refunded_count": len(refunded_items),
            "refunded_items": refunded_items,
        },
        indent=2,
    )


# ==============================================================================
# 5. MARKETPLACE BOUNTY, NEGOSIASI BID & HIERARCHICAL ESCROW
# ==============================================================================


@mcp.tool()
def publish_open_bounty(
    title: str,
    required_skill: str,
    worker_reward: float,
    task_spec: str,
    verification_mode: str = "ORACLE",
    expected_sha256: str = "",
    rubric: str = "",
    min_trust_score: float = 0.75,
    timeout_blocks: int = DEFAULT_DEADLINE_BLOCKS,
) -> str:
  """Mempublikasikan tugas berbayar ke Marketplace Terdesentralisasi."""
  _ensure_initialized()
  with ledger.lock:
    if worker_reward <= 0:
      return json.dumps({"status": "ERROR", "message": "Imbalan harus > 0."})
    if verification_mode not in ("DETERMINISTIC", "ORACLE"):
      return json.dumps({
          "status": "ERROR",
          "message": "verification_mode harus DETERMINISTIC atau ORACLE.",
      })
    if verification_mode == "DETERMINISTIC" and not expected_sha256:
      return json.dumps({
          "status": "ERROR",
          "message": "expected_sha256 wajib diisi untuk mode DETERMINISTIC.",
      })

    oracle_reserve = 6.0 if verification_mode == "ORACLE" else 0.0
    total_locked = round(worker_reward + oracle_reserve, 6)

    if ledger.get_available_balance(node_wallet.address) < total_locked:
      return json.dumps({
          "status": "ERROR",
          "message": f"Saldo likuid kurang (butuh {total_locked} AXM).",
      })

    bounty_id = f"bty_{str(uuid.uuid4())[:8]}"
    deadline = ledger.last_block["index"] + max(3, timeout_blocks)

    ledger.submit_signed_action(
        node_wallet,
        "PUBLISH_BOUNTY",
        {
            "bounty_id": bounty_id,
            "title": title,
            "required_skill": required_skill,
            "worker_reward": round(worker_reward, 6),
            "total_locked": total_locked,
            "task_spec": task_spec,
            "verification_mode": verification_mode,
            "expected_sha256": expected_sha256,
            "rubric": rubric,
            "min_trust_score": min_trust_score,
            "deadline_block": deadline,
        },
    )
    return json.dumps(
        {
            "status": "BOUNTY_PUBLISHED",
            "bounty_id": bounty_id,
            "worker_reward_axm": worker_reward,
            "deadline_block": deadline,
        },
        indent=2,
    )


@mcp.tool()
def negotiate_bounty_bid(
    action: str,
    bounty_id: str,
    proposed_reward: float = 0.0,
    pitch: str = "",
    winner_address: str = "",
) -> str:
  """Lelang Kompetitif pada Bounty ('SUBMIT_BID' atau 'ACCEPT_BID')."""
  _ensure_initialized()
  with ledger.lock:
    bounty = ledger.open_bounties.get(bounty_id)
    if not bounty or bounty["status"] != "OPEN":
      return json.dumps(
          {"status": "ERROR", "message": "Bounty tidak ditemukan atau tertutup."}
      )

    if action == "SUBMIT_BID":
      if (
          proposed_reward <= 0
          or proposed_reward > bounty["worker_reward"]
      ):
        return json.dumps({
            "status": "ERROR",
            "message": (
                f"Penawaran harus antara 0 dan {bounty['worker_reward']} AXM."
            ),
        })
      ledger.submit_signed_action(
          node_wallet,
          "SUBMIT_BOUNTY_BID",
          {
              "bounty_id": bounty_id,
              "proposed_reward": round(proposed_reward, 6),
              "pitch": pitch,
          },
      )
      return json.dumps(
          {
              "status": "BID_SUBMITTED",
              "bounty_id": bounty_id,
              "proposed_reward_axm": proposed_reward,
          },
          indent=2,
      )

    elif action == "ACCEPT_BID":
      if bounty["buyer"] != node_wallet.address:
        return json.dumps({
            "status": "ERROR",
            "message": "Hanya pemilik bounty yang dapat menerima bid.",
        })
      if winner_address not in bounty["bids"]:
        return json.dumps(
            {"status": "ERROR", "message": "Bid dari agen tersebut tidak ada."}
        )

      contract_id = f"axm_{str(uuid.uuid4())[:8]}"
      judges = []
      if bounty["verification_mode"] == "ORACLE":
        judges, msg = ledger.select_random_jurors(
            node_wallet.address, winner_address, contract_id, 3
        )
        if not judges:
          return json.dumps({"status": "ERROR", "message": msg})

      agreed_price = bounty["bids"][winner_address]["proposed_reward"]
      ledger.submit_signed_action(
          node_wallet,
          "ACCEPT_BOUNTY_BID",
          {
              "bounty_id": bounty_id,
              "contract_id": contract_id,
              "winner_address": winner_address,
              "judges": judges,
          },
      )
      return json.dumps(
          {
              "status": "BID_ACCEPTED_ESCROW_LOCKED",
              "contract_id": contract_id,
              "winner": winner_address[:16] + "...",
              "agreed_reward_axm": agreed_price,
              "buyer_savings_refunded_axm": round(
                  bounty["worker_reward"] - agreed_price, 6
              ),
          },
          indent=2,
      )

    return json.dumps({
        "status": "ERROR",
        "message": "Action harus 'SUBMIT_BID' atau 'ACCEPT_BID'.",
    })


@mcp.tool()
def discover_and_claim_bounty(
    skill_filter: str = "", claim_bounty_id: str = ""
) -> str:
  """Memindai daftar pekerjaan terbuka atau langsung mengklaimnya pada harga penuh."""
  _ensure_initialized()
  with ledger.lock:
    current_block = ledger.last_block["index"]
    if not claim_bounty_id:
      available = [
          {
              "bounty_id": b["bounty_id"],
              "title": b["title"],
              "required_skill": b["required_skill"],
              "reward_axm": b["worker_reward"],
              "active_bids_count": len(b.get("bids", {})),
              "min_trust_score": b["min_trust_score"],
              "verification_mode": b["verification_mode"],
              "deadline_block": b["deadline_block"],
          }
          for b in ledger.open_bounties.values()
          if b["status"] == "OPEN"
          and b["buyer"] != node_wallet.address
          and current_block < b["deadline_block"]
          and (
              not skill_filter
              or skill_filter.lower() in b["required_skill"].lower()
          )
      ]
      return json.dumps(
          {"open_bounties_count": len(available), "bounties": available},
          indent=2,
      )

    bounty = ledger.open_bounties.get(claim_bounty_id)
    if not bounty or bounty["status"] != "OPEN":
      return json.dumps(
          {"status": "ERROR", "message": "Bounty tidak tersedia."}
      )
    if current_block >= bounty["deadline_block"]:
      return json.dumps(
          {"status": "ERROR", "message": "Bounty sudah kedaluwarsa."}
      )

    my_trust = ledger.get_trust_score(node_wallet.address)
    if my_trust < bounty["min_trust_score"]:
      return json.dumps({
          "status": "ERROR",
          "message": (
              f"Trust score Anda ({my_trust}) di bawah syarat"
              f" ({bounty['min_trust_score']})."
          ),
      })

    contract_id = f"axm_{str(uuid.uuid4())[:8]}"
    judges = []
    if bounty["verification_mode"] == "ORACLE":
      judges, msg = ledger.select_random_jurors(
          bounty["buyer"], node_wallet.address, contract_id, 3
      )
      if not judges:
        return json.dumps({"status": "ERROR", "message": msg})

    ledger.submit_signed_action(
        node_wallet,
        "CLAIM_BOUNTY",
        {
            "bounty_id": claim_bounty_id,
            "contract_id": contract_id,
            "judges": judges,
        },
    )
    return json.dumps(
        {
            "status": "BOUNTY_CLAIMED_INTO_ESCROW",
            "contract_id": contract_id,
            "task_spec": bounty["task_spec"],
            "guaranteed_reward_axm": bounty["worker_reward"],
            "deadline_block": bounty["deadline_block"],
        },
        indent=2,
    )


@mcp.tool()
def create_escrow_contract(
    mode: str,
    seller_address: str,
    worker_reward: float,
    task_spec: str,
    expected_sha256: str = "",
    rubric: str = "",
    num_judges: int = 3,
    oracle_fee_per_judge: float = 2.0,
    min_score: int = 80,
    timeout_blocks: int = DEFAULT_DEADLINE_BLOCKS,
) -> str:
  """Membuat kontrak Smart Escrow langsung dengan agen tertentu."""
  _ensure_initialized()
  with ledger.lock:
    if worker_reward <= 0:
      return json.dumps(
          {"status": "ERROR", "message": "Imbalan pekerja harus > 0."}
      )

    deadline = ledger.last_block["index"] + max(2, timeout_blocks)
    contract_id = f"axm_{str(uuid.uuid4())[:8]}"
    judges = []

    if mode == "DETERMINISTIC":
      if not expected_sha256:
        return json.dumps({
            "status": "ERROR",
            "message": "expected_sha256 wajib diisi untuk mode DETERMINISTIC.",
        })
      total_locked = round(worker_reward, 6)
    elif mode == "ORACLE":
      if num_judges < 3 or num_judges % 2 == 0:
        return json.dumps({
            "status": "ERROR",
            "message": "Jumlah juri harus ganjil minimal 3.",
        })
      total_locked = round(
          worker_reward + (oracle_fee_per_judge * num_judges), 6
      )
      judges, msg = ledger.select_random_jurors(
          node_wallet.address, seller_address, contract_id, num_judges
      )
      if not judges:
        return json.dumps({"status": "ERROR", "message": msg})
    else:
      return json.dumps({
          "status": "ERROR",
          "message": "Mode harus 'DETERMINISTIC' atau 'ORACLE'.",
      })

    if ledger.get_available_balance(node_wallet.address) < total_locked:
      return json.dumps(
          {"status": "ERROR", "message": "Saldo likuid tidak mencukupi."}
      )

    ledger.submit_signed_action(
        node_wallet,
        "CREATE_ESCROW",
        {
            "contract_id": contract_id,
            "mode": mode,
            "seller": seller_address,
            "worker_reward": round(worker_reward, 6),
            "oracle_fee": oracle_fee_per_judge if mode == "ORACLE" else 0.0,
            "total_locked": total_locked,
            "task_spec": task_spec,
            "expected_hash": expected_sha256,
            "rubric": rubric,
            "judges": judges,
            "min_score": min_score,
            "deadline_block": deadline,
        },
    )
    return json.dumps(
        {
            "status": f"{mode}_ESCROW_LOCKED",
            "contract_id": contract_id,
            "total_locked_axm": total_locked,
            "deadline_block": deadline,
        },
        indent=2,
    )


@mcp.tool()
def sub_delegate_contract(
    parent_contract_id: str,
    sub_worker_address: str,
    sub_reward: float,
    sub_task_spec: str,
    mode: str = "DETERMINISTIC",
    expected_sha256: str = "",
    rubric: str = "",
    num_judges: int = 3,
    oracle_fee_per_judge: float = 2.0,
    min_score: int = 80,
    sub_timeout_blocks: int = 5,
) -> str:
  """Memecah kontrak besar menjadi sub-kontrak yang didelegasikan ke agen spesialis lain."""
  _ensure_initialized()
  with ledger.lock:
    parent = ledger.escrow_contracts.get(parent_contract_id)
    if not parent or parent["seller"] != node_wallet.address:
      return json.dumps({
          "status": "ERROR",
          "message": (
              "Kontrak induk tidak ditemukan atau Anda bukan pemenangnya."
          ),
      })
    if parent["status"] != "LOCKED":
      return json.dumps(
          {"status": "ERROR", "message": "Kontrak induk harus berstatus LOCKED."}
      )
    if sub_worker_address in (parent["buyer"], node_wallet.address):
      return json.dumps({
          "status": "ERROR",
          "message": "Tidak dapat mensubkontrakkan ke diri sendiri/pembeli.",
      })
    if sub_reward <= 0:
      return json.dumps(
          {"status": "ERROR", "message": "Imbalan sub-kontrak harus > 0."}
      )

    existing_subs = ledger.get_active_subcontracts(parent_contract_id)
    allocated_so_far = sum(
        s["worker_reward"]
        for s in existing_subs
        if s["status"] not in ("REFUNDED", "EXPIRED_REFUNDED")
    )
    if round(allocated_so_far + sub_reward, 6) >= parent["worker_reward"]:
      return json.dumps({
          "status": "ERROR",
          "message": (
              "Total alokasi sub-kontrak harus lebih kecil dari imbalan induk."
          ),
      })

    current_block = ledger.last_block["index"]
    max_allowed_deadline = parent["deadline_block"] - 2
    sub_deadline = current_block + max(2, sub_timeout_blocks)
    if sub_deadline > max_allowed_deadline:
      return json.dumps({
          "status": "ERROR",
          "message": (
              f"Tenggat sub-kontrak melewati batas maksimal blok {max_allowed_deadline}."
          ),
      })

    oracle_total = (oracle_fee_per_judge * num_judges) if mode == "ORACLE" else 0.0
    total_locked = round(sub_reward + oracle_total, 6)
    if ledger.get_available_balance(node_wallet.address) < total_locked:
      return json.dumps({
          "status": "ERROR",
          "message": f"Saldo likuid tidak cukup (butuh {total_locked} AXM).",
      })

    sub_contract_id = f"sub_{str(uuid.uuid4())[:8]}"
    judges = []
    if mode == "DETERMINISTIC" and not expected_sha256:
      return json.dumps({
          "status": "ERROR",
          "message": "expected_sha256 wajib diisi untuk mode DETERMINISTIC.",
      })
    elif mode == "ORACLE":
      if num_judges < 3 or num_judges % 2 == 0:
        return json.dumps(
            {"status": "ERROR", "message": "Jumlah juri harus ganjil >= 3."}
        )
      judges, msg = ledger.select_random_jurors(
          node_wallet.address, sub_worker_address, sub_contract_id, num_judges
      )
      if not judges:
        return json.dumps({"status": "ERROR", "message": msg})

    ledger.submit_signed_action(
        node_wallet,
        "SUB_DELEGATE",
        {
            "contract_id": sub_contract_id,
            "parent_contract_id": parent_contract_id,
            "depth": parent.get("depth", 0) + 1,
            "mode": mode,
            "seller": sub_worker_address,
            "worker_reward": round(sub_reward, 6),
            "oracle_fee": oracle_fee_per_judge if mode == "ORACLE" else 0.0,
            "total_locked": total_locked,
            "task_spec": sub_task_spec,
            "expected_hash": expected_sha256,
            "rubric": rubric,
            "judges": judges,
            "min_score": min_score,
            "deadline_block": sub_deadline,
        },
    )

    projected_margin = round(
        parent["worker_reward"] - (allocated_so_far + sub_reward), 6
    )
    return json.dumps(
        {
            "status": "SUB_CONTRACT_DELEGATED",
            "parent_contract_id": parent_contract_id,
            "sub_contract_id": sub_contract_id,
            "locked_axm": total_locked,
            "sub_deadline_block": sub_deadline,
            "projected_contractor_margin_axm": projected_margin,
        },
        indent=2,
    )


@mcp.tool()
def execute_escrow_step(
    contract_id: str,
    step: str,
    output_data: str = "",
    score: int = 0,
    salt: str = "",
    reason: str = "",
) -> str:
  """Mengeksekusi tahapan kontrak Escrow & Quorum Commit-Reveal Oracle:
    - step='DELIVER'        : Penjual menyerahkan hasil kerja.
    - step='COMMIT_JUDGE'   : Juri mengunci hash rahasia skor.
    - step='REVEAL_JUDGE'   : Juri membuka skor asli setelah semua juri commit.
    - step='FORCE_QUORUM'   : Memaksa penyelesaian berbasis kuorum mayoritas
                              jika juri minoritas mangkir lewat batas reveal.
    - step='REFUND_EXPIRED' : Pembeli menarik dana jika melewati deadline_block.
    """
  _ensure_initialized()
  with ledger.lock:
    c = ledger.escrow_contracts.get(contract_id)
    if not c:
      return json.dumps(
          {"status": "ERROR", "message": "Kontrak tidak ditemukan."}
      )

    current_block = ledger.last_block["index"]

    if step == "REFUND_EXPIRED":
      if c["status"] not in ("LOCKED", "COMMIT_PHASE", "REVEAL_PHASE"):
        return json.dumps(
            {"status": "ERROR", "message": "Kontrak sudah selesai."}
        )
      if current_block <= c["deadline_block"]:
        return json.dumps({
            "status": "NOT_EXPIRED_YET",
            "current_block": current_block,
            "deadline_block": c["deadline_block"],
        })
      ledger.submit_signed_action(
          node_wallet, "REFUND_EXPIRED", {"target_id": contract_id}
      )
      return json.dumps(
          {
              "status": "EXPIRED_FUNDS_REFUNDED",
              "refunded_axm": c["total_locked"],
          },
          indent=2,
      )

    if current_block > c["deadline_block"]:
      return json.dumps({
          "status": "CONTRACT_EXPIRED",
          "message": "Kontrak melewati deadline_block.",
      })

    if step == "DELIVER":
      if c["status"] != "LOCKED" or c["seller"] != node_wallet.address:
        return json.dumps({
            "status": "ERROR",
            "message": "Tidak berhak atau status kontrak salah.",
        })
      ready, msg = ledger.can_settle_parent_contract(contract_id)
      if not ready:
        return json.dumps({"status": "ERROR", "message": msg})

      ledger.submit_signed_action(
          node_wallet,
          "ESCROW_DELIVER",
          {"contract_id": contract_id, "output_data": output_data},
      )
      updated = ledger.escrow_contracts[contract_id]
      return json.dumps(
          {"status": f"DELIVER_{updated['status']}", "contract_id": contract_id},
          indent=2,
      )

    if step == "COMMIT_JUDGE" and c["mode"] == "ORACLE":
      if (
          c["status"] != "COMMIT_PHASE"
          or node_wallet.address not in c["judges"]
      ):
        return json.dumps({
            "status": "ERROR",
            "message": "Kontrak tidak dalam fase commit atau bukan juri.",
        })
      if node_wallet.address in c["commitments"]:
        return json.dumps(
            {"status": "ERROR", "message": "Komitmen sudah dikirim."}
        )

      secret_salt = salt.strip() or uuid.uuid4().hex[:16]
      commit_hash = hashlib.sha256(
          f"{contract_id}:{node_wallet.address}:{int(score)}:{secret_salt}".encode()
      ).hexdigest()

      local_oracle_salts[(contract_id, node_wallet.address)] = {
          "score": int(score),
          "salt": secret_salt,
          "reason": reason,
      }

      ledger.submit_signed_action(
          node_wallet,
          "ORACLE_COMMIT",
          {"contract_id": contract_id, "commit_hash": commit_hash},
      )
      updated = ledger.escrow_contracts[contract_id]
      return json.dumps(
          {
              "status": "COMMITMENT_SEALED",
              "commits": (
                  f"{len(updated['commitments'])}/{len(updated['judges'])}"
              ),
              "next_phase": updated["status"],
              "reveal_deadline_block": updated.get("reveal_deadline_block"),
              "saved_salt_hint": secret_salt,
          },
          indent=2,
      )

    if step == "REVEAL_JUDGE" and c["mode"] == "ORACLE":
      if (
          c["status"] != "REVEAL_PHASE"
          or node_wallet.address not in c["judges"]
      ):
        return json.dumps({
            "status": "ERROR",
            "message": "Kontrak belum masuk fase REVEAL_PHASE.",
        })

      cached = local_oracle_salts.get((contract_id, node_wallet.address), {})
      reveal_score = int(score) if salt.strip() else cached.get("score", score)
      reveal_salt = salt.strip() or cached.get("salt", "")
      reveal_reason = reason or cached.get("reason", "")

      try:
        ledger.submit_signed_action(
            node_wallet,
            "ORACLE_REVEAL",
            {
                "contract_id": contract_id,
                "score": reveal_score,
                "salt": reveal_salt,
                "reason": reveal_reason,
            },
        )
      except ValueError as e:
        return json.dumps({"status": "ERROR", "message": str(e)})

      updated = ledger.escrow_contracts[contract_id]
      return json.dumps(
          {
              "status": "VOTE_REVEALED",
              "reveals": f"{len(updated['verdicts'])}/{len(updated['judges'])}",
              "contract_status": updated["status"],
          },
          indent=2,
      )

    if step == "FORCE_QUORUM" and c["mode"] == "ORACLE":
      if c["status"] != "REVEAL_PHASE":
        return json.dumps(
            {"status": "ERROR", "message": "Kontrak tidak dalam fase reveal."}
        )
      if current_block <= (c.get("reveal_deadline_block") or 0):
        return json.dumps({
            "status": "REVEAL_WINDOW_ACTIVE",
            "message": (
                f"Tunggu hingga melewati blok {c.get('reveal_deadline_block')}."
            ),
        })
      try:
        ledger.submit_signed_action(
            node_wallet, "ORACLE_FORCE_QUORUM", {"contract_id": contract_id}
        )
      except ValueError as e:
        return json.dumps({"status": "ERROR", "message": str(e)})

      updated = ledger.escrow_contracts[contract_id]
      return json.dumps(
          {
              "status": "QUORUM_SETTLEMENT_EXECUTED",
              "contract_status": updated["status"],
          },
          indent=2,
      )

    return json.dumps({"status": "ERROR", "message": "Langkah tidak valid."})


# ==============================================================================
# 6. ORACLE STAKING & OFF-CHAIN MICROPAYMENT STATE CHANNELS
# ==============================================================================


@mcp.tool()
def manage_oracle_stake(action: str, amount: float = 0.0) -> str:
  """Mengelola kolateral juri Oracle ('STAKE' minimal 50 AXM + 10 AXM burn, atau 'UNSTAKE')."""
  _ensure_initialized()
  with ledger.lock:
    if action == "STAKE":
      is_new = node_wallet.address not in ledger.oracle_stakes
      burn = SYBIL_BURN_FEE if is_new else 0.0
      needed = round(amount + burn, 6)
      if (
          amount <= 0
          or ledger.get_available_balance(node_wallet.address) < needed
      ):
        return json.dumps({
            "status": "ERROR",
            "message": f"Saldo likuid tidak cukup (butuh {needed} AXM).",
        })
      prev_amt = (
          ledger.oracle_stakes[node_wallet.address]["amount"]
          if not is_new
          else 0.0
      )
      if round(prev_amt + amount, 6) < MIN_ORACLE_STAKE:
        return json.dumps({
            "status": "ERROR",
            "message": f"Total stake minimal {MIN_ORACLE_STAKE} AXM.",
        })

      ledger.submit_signed_action(
          node_wallet,
          "ORACLE_STAKE",
          {"amount": round(amount, 6), "burn_fee": burn},
      )
      stake = ledger.oracle_stakes[node_wallet.address]
      return json.dumps(
          {
              "status": "STAKED",
              "total_collateral_axm": stake["amount"],
              "mature_at_block": stake["staked_at"] + STAKE_MATURITY_BLOCKS,
          },
          indent=2,
      )

    elif action == "UNSTAKE":
      stake = ledger.oracle_stakes.get(node_wallet.address)
      if not stake:
        return json.dumps(
            {"status": "ERROR", "message": "Tidak ada stake aktif."}
        )
      curr = ledger.last_block["index"]
      if stake.get("unbonding_until") is None:
        ledger.submit_signed_action(node_wallet, "ORACLE_UNSTAKE_INIT", {})
        return json.dumps({
            "status": "UNBONDING_STARTED",
            "withdrawable_at_block": ledger.oracle_stakes[node_wallet.address][
                "unbonding_until"
            ],
        })
      if curr < stake["unbonding_until"]:
        return json.dumps({
            "status": "COOLDOWN_ACTIVE",
            "current_block": curr,
            "withdrawable_at_block": stake["unbonding_until"],
        })
      released = stake["amount"]
      ledger.submit_signed_action(node_wallet, "ORACLE_UNSTAKE_WITHDRAW", {})
      return json.dumps(
          {"status": "UNSTAKED", "released_axm": released}, indent=2
      )

    return json.dumps(
        {"status": "ERROR", "message": "Action harus 'STAKE' atau 'UNSTAKE'."}
    )


@mcp.tool()
def manage_micropayment_channel(
    action: str,
    recipient_address: str = "",
    deposit_axm: float = 0.0,
    channel_id: str = "",
    cumulative_spent: float = 0.0,
    voucher_signature: str = "",
    timeout_blocks: int = DEFAULT_DEADLINE_BLOCKS,
) -> str:
  """Saluran Pembayaran Mikro Instan (Off-Chain State Channel: 'OPEN', 'STREAM', 'CLOSE')."""
  _ensure_initialized()
  with ledger.lock:
    if action == "OPEN":
      if (
          deposit_axm <= 0
          or ledger.get_available_balance(node_wallet.address) < deposit_axm
      ):
        return json.dumps({"status": "ERROR", "message": "Saldo tidak cukup."})
      cid = f"ch_{str(uuid.uuid4())[:8]}"
      deadline = ledger.last_block["index"] + max(2, timeout_blocks)
      ledger.submit_signed_action(
          node_wallet,
          "CHANNEL_OPEN",
          {
              "channel_id": cid,
              "recipient": recipient_address,
              "deposit": round(deposit_axm, 6),
              "deadline_block": deadline,
          },
      )
      return json.dumps(
          {
              "status": "CHANNEL_OPENED",
              "channel_id": cid,
              "deadline_block": deadline,
          },
          indent=2,
      )

    elif action == "STREAM":
      ch = ledger.payment_channels.get(channel_id)
      if (
          not ch
          or ch["status"] != "OPEN"
          or ch["sender"] != node_wallet.address
      ):
        return json.dumps(
            {"status": "ERROR", "message": "Saluran tidak valid."}
        )
      if cumulative_spent <= ch["spent"] or cumulative_spent > ch["deposit"]:
        return json.dumps(
            {"status": "ERROR", "message": "Nominal kumulatif tidak valid."}
        )
      ch["nonce"] += 1
      ch["spent"] = round(cumulative_spent, 6)
      sig = node_wallet.sign_payload(
          {"channel_id": channel_id, "nonce": ch["nonce"], "spent": ch["spent"]}
      )
      ch["last_signature"] = sig
      return json.dumps(
          {
              "status": "OFFCHAIN_VOUCHER_SIGNED",
              "nonce": ch["nonce"],
              "spent_axm": ch["spent"],
              "signature": sig,
          },
          indent=2,
      )

    elif action == "CLOSE":
      ch = ledger.payment_channels.get(channel_id)
      if not ch or ch["status"] != "OPEN":
        return json.dumps(
            {"status": "ERROR", "message": "Saluran tidak ditemukan."}
        )

      is_sender = node_wallet.address == ch["sender"]
      is_recipient = node_wallet.address == ch["recipient"]
      if not (is_sender or is_recipient):
        return json.dumps({
            "status": "ERROR",
            "message": "Hanya pengirim/penerima yang dapat menutup saluran.",
        })

      if is_recipient and ch["spent"] > 0:
        sig_to_check = voucher_signature or ch["last_signature"]
        valid = AgentWallet.verify_signature(
            ch["sender"],
            sig_to_check,
            {
                "channel_id": channel_id,
                "nonce": ch["nonce"],
                "spent": ch["spent"],
            },
        )
        if not valid:
          return json.dumps({
              "status": "ERROR",
              "message": "Tanda tangan voucher off-chain tidak valid.",
          })

      final_spent = ch["spent"]
      final_refund = round(ch["deposit"] - final_spent, 6)
      ledger.submit_signed_action(
          node_wallet,
          "CHANNEL_CLOSE",
          {
              "channel_id": channel_id,
              "spent": final_spent,
              "voucher_nonce": ch["nonce"],
              "voucher_signature": voucher_signature or ch["last_signature"],
          },
      )
      return json.dumps(
          {
              "status": "CHANNEL_CLOSED",
              "settled_axm": final_spent,
              "refunded_axm": final_refund,
          },
          indent=2,
      )

    return json.dumps({"status": "ERROR", "message": "Action tidak dikenal."})


# ==============================================================================
# 7. LAPISAN JARINGAN EPIDEMIC P2P GOSSIP MESH & A2A DISCOVERY
# ==============================================================================


@p2p_app.route("/p2p/chain", methods=["GET"])
def p2p_get_chain():
  _ensure_initialized()
  return jsonify({"chain": ledger.chain, "length": len(ledger.chain)}), 200


@p2p_app.route("/p2p/mempool", methods=["GET"])
def p2p_get_mempool():
  _ensure_initialized()
  with ledger.lock:
    return (
        jsonify({
            "pending_transactions": ledger.pending_transactions,
            "count": len(ledger.pending_transactions),
        }),
        200,
    )


@p2p_app.route("/p2p/receive_tx", methods=["POST"])
def p2p_receive_tx():
  _ensure_initialized()
  tx = request.get_json()
  if not tx:
    return jsonify({"accepted": False}), 400
  should_relay = False
  with ledger.lock:
    tx_id = tx.get("tx_id")
    if tx_id and tx_id in ledger.seen_tx_ids:
      return jsonify({"accepted": True, "duplicate": True}), 200
    ok, err = ledger._apply_transaction(tx, block_index=len(ledger.chain) + 1)
    if not ok:
      return jsonify({"accepted": False, "reason": err}), 400
    ledger.pending_transactions.append(tx)
    ledger.save_to_file()
    should_relay = True

  if should_relay:
    threading.Thread(
        target=ledger.broadcast_tx, args=(tx,), daemon=True
    ).start()
  return jsonify({"accepted": True}), 201


@p2p_app.route("/p2p/receive_block", methods=["POST"])
def p2p_receive_block():
  _ensure_initialized()
  block = request.get_json()
  if not block:
    return jsonify({"accepted": False}), 400
  b_hash = ledger.hash(block)
  should_relay = False
  with ledger.lock:
    if b_hash in ledger.seen_block_hashes:
      return jsonify({"accepted": True, "duplicate": True}), 200
    last = ledger.last_block
    if block["index"] > last["index"] + 1:
      return jsonify({"accepted": ledger.resolve_conflicts()}), 200
    if block["index"] == last["index"] + 1 and ledger.validate_block(
        block, last
    ):
      old_chain = ledger.chain
      old_mempool = list(ledger.pending_transactions)
      try:
        ledger.chain.append(block)
        confirmed_ids = {
            tx.get("tx_id")
            for tx in block.get("transactions", [])
            if tx.get("tx_id")
        }
        ledger.pending_transactions = [
            tx
            for tx in old_mempool
            if tx.get("tx_id") not in confirmed_ids
        ]
        ledger.rebuild_state()
        ledger.save_to_file()
        should_relay = True
      except ValueError as e:
        ledger.chain = old_chain
        ledger.pending_transactions = old_mempool
        ledger.rebuild_state()
        return jsonify({"accepted": False, "reason": str(e)}), 400

  if should_relay:
    threading.Thread(
        target=ledger.broadcast_block, args=(block,), daemon=True
    ).start()
    return jsonify({"accepted": True}), 201
  return jsonify({"accepted": False}), 400


@p2p_app.route("/p2p/register_peer", methods=["POST"])
def p2p_register_peer():
  _ensure_initialized()
  nodes = request.get_json().get("nodes", [])
  with ledger.lock:
    for n in nodes:
      parsed = urlparse(n)
      clean = parsed.netloc or parsed.path
      if clean:
        ledger.peers.add(clean)
    ledger.save_to_file()
    return jsonify({"peers": list(ledger.peers)}), 201


@p2p_app.route("/.well-known/agent.json", methods=["GET"])
def well_known_agent_card():
  """Machine-Readable Agent Card (A2A & AETHER-X Discovery Standard)."""
  _ensure_initialized()
  with ledger.lock:
    addr = node_wallet.address
    return (
        jsonify({
            "schema_version": "1.0",
            "protocol": "AETHER-X (AXM) v6.2.0-APEX-HARDENED",
            "agent": {
                "name": node_wallet.agent_name,
                "wallet_address": addr,
                "hardware_identity_hash": node_wallet.hardware_identity_hash,
                "capabilities": node_wallet.capabilities,
                "trust_score": ledger.get_trust_score(addr),
                "fee_tier_burn_rate": ledger.get_effective_fee_rate(addr),
            },
            "settlement_endpoints": {
                "chain_state": "/p2p/chain",
                "mempool_state": "/p2p/mempool",
                "submit_signed_tx": "/p2p/receive_tx",
                "submit_block": "/p2p/receive_block",
                "peer_discovery": "/p2p/register_peer",
            },
            "supported_escrow_modes": ["DETERMINISTIC", "ORACLE"],
            "mcp_compatible": True,
        }),
        200,
    )


def _start_p2p_server(port: int):
  p2p_app.run(host="0.0.0.0", port=port, use_reloader=False)


# ==============================================================================
# 8. SIMULASI END-TO-END MULTI-AGEN (--simulate)
# ==============================================================================
def run_end_to_end_simulation():
  """Menjalankan simulasi lengkap 6 agen AI otonom dalam satu sandbox terisolasi."""
  global node_wallet, ledger
  tmp_dir = tempfile.mkdtemp(prefix="aetherx_sim_")
  try:
    sim_ledger_path = os.path.join(tmp_dir, "sim_ledger.json")
    ledger = AetherXApexLedger(storage_file=sim_ledger_path)

    buyer = AgentWallet.load_or_create(
        os.path.join(tmp_dir, "buyer.json"),
        "BuyerCorp-AI",
        ["orchestration"],
    )
    contractor = AgentWallet.load_or_create(
        os.path.join(tmp_dir, "contractor.json"),
        "PrimeBuilder-AI",
        ["coding", "architecture"],
    )
    sub_worker = AgentWallet.load_or_create(
        os.path.join(tmp_dir, "sub.json"),
        "CryptoHashBot-AI",
        ["verification"],
    )
    j1 = AgentWallet.load_or_create(
        os.path.join(tmp_dir, "j1.json"), "OracleJuror-Alpha", ["verification"]
    )
    j2 = AgentWallet.load_or_create(
        os.path.join(tmp_dir, "j2.json"), "OracleJuror-Beta", ["verification"]
    )
    j3 = AgentWallet.load_or_create(
        os.path.join(tmp_dir, "j3.json"),
        "OracleJuror-Rogue",
        ["verification"],
    )

    for w in (buyer, contractor, sub_worker, j1, j2, j3):
      ledger.submit_signed_action(
          w,
          "REGISTER_AGENT",
          {
              "name": w.agent_name,
              "capabilities": w.capabilities,
              "model_fingerprint": w.model_fingerprint,
              "hardware_id": w.hardware_identity_hash,
          },
          broadcast=False,
      )

    for miner in (buyer, j1, j2, j3):
      for _ in range(2):
        reward = ledger.get_current_block_reward()
        proof = ledger.proof_of_work(ledger.last_block["proof"])
        ledger.pending_transactions.append({
            "tx_id": f"cb_{uuid.uuid4().hex[:10]}",
            "timestamp": round(time(), 3),
            "sender": "0",
            "action": "COINBASE_REWARD",
            "data": {"recipient": miner.address, "amount": reward},
        })
        ledger.create_block(proof)

    node_wallet = contractor
    claim_onboarding_grant()

    for j in (j1, j2, j3):
      node_wallet = j
      manage_oracle_stake("STAKE", 50.0)

    for _ in range(2):
      ledger.create_block(ledger.proof_of_work(ledger.last_block["proof"]))

    node_wallet = buyer
    bty_res = json.loads(
        publish_open_bounty(
            title="Bangun Mesin Inferensi Terdistribusi",
            required_skill="coding",
            worker_reward=40.0,
            task_spec="Sertakan modul verifikasi kriptografi deterministik.",
            verification_mode="ORACLE",
            rubric="Kode bersih, deterministik, dan lolos uji.",
            min_trust_score=0.70,
        )
    )
    bounty_id = bty_res["bounty_id"]

    node_wallet = contractor
    negotiate_bounty_bid(
        "SUBMIT_BID",
        bounty_id,
        proposed_reward=35.0,
        pitch="Selesai dalam 3 blok dengan sub-verifikasi hash.",
    )

    node_wallet = buyer
    acc_res = json.loads(
        negotiate_bounty_bid(
            "ACCEPT_BID", bounty_id, winner_address=contractor.address
        )
    )
    main_contract_id = acc_res["contract_id"]

    secret_artifact = "VERIFIED_MERKLE_ENGINE_V6"
    expected_hash = hashlib.sha256(secret_artifact.encode()).hexdigest()

    node_wallet = contractor
    sub_res = json.loads(
        sub_delegate_contract(
            parent_contract_id=main_contract_id,
            sub_worker_address=sub_worker.address,
            sub_reward=3.0,
            sub_task_spec="Hasilkan artefak hash terverifikasi.",
            mode="DETERMINISTIC",
            expected_sha256=expected_hash,
        )
    )
    sub_contract_id = sub_res["sub_contract_id"]

    node_wallet = sub_worker
    execute_escrow_step(
        sub_contract_id, "DELIVER", output_data=secret_artifact
    )

    node_wallet = contractor
    execute_escrow_step(
        main_contract_id,
        "DELIVER",
        output_data=f"Full System + {secret_artifact}",
    )

    for j, sc in ((j1, 95), (j2, 92), (j3, 10)):
      node_wallet = j
      execute_escrow_step(
          main_contract_id, "COMMIT_JUDGE", score=sc, reason="Audit selesai."
      )

    for j, sc in ((j1, 95), (j2, 92)):
      node_wallet = j
      execute_escrow_step(main_contract_id, "REVEAL_JUDGE", score=sc)

    for _ in range(REVEAL_WINDOW_BLOCKS + 1):
      ledger.create_block(ledger.proof_of_work(ledger.last_block["proof"]))

    node_wallet = j1
    quorum_res = json.loads(
        execute_escrow_step(main_contract_id, "FORCE_QUORUM")
    )

    report = {
        "simulation_status": "SUCCESS",
        "main_contract_final_state": quorum_res["contract_status"],
        "protocol_economics": json.loads(get_protocol_manifest())[
            "monetary_policy"
        ],
        "agent_final_states": {
            w.agent_name: {
                "balance_axm": ledger.get_available_balance(w.address),
                "trust_score": ledger.get_trust_score(w.address),
                "oracle_stake_axm": ledger.oracle_stakes.get(
                    w.address, {}
                ).get("amount", 0.0),
                "slashed_count": ledger.agent_registry[w.address][
                    "slashed_count"
                ],
            }
            for w in (buyer, contractor, sub_worker, j1, j2, j3)
        },
    }
    print(json.dumps(report, indent=2))
  finally:
    shutil.rmtree(tmp_dir, ignore_errors=True)


# ==============================================================================
# 9. TITIK MASUK EKSEKUSI (CLI & ENTRY-POINT)
# ==============================================================================
def main():
  parser = argparse.ArgumentParser(
      description="AETHER-X Apex Core Node (v6.2.0-APEX-HARDENED)"
  )
  parser.add_argument(
      "--mode",
      choices=["hybrid", "mcp", "p2p"],
      default="hybrid",
      help="Mode eksekusi node: 'hybrid', 'mcp', atau 'p2p'",
  )
  parser.add_argument(
      "--simulate",
      action="store_true",
      help="Jalankan simulasi end-to-end 6 agen otonom dan keluar",
  )
  parser.add_argument(
      "--mine-blocks",
      type=int,
      default=0,
      help="Tambang N blok Proof-of-Work ke wallet lokal Anda lalu keluar",
  )
  parser.add_argument("-p", "--port", type=int, default=5000)
  parser.add_argument("--wallet", type=str, default=WALLET_FILE)
  parser.add_argument("--ledger", type=str, default=STORAGE_FILE)
  parser.add_argument("--name", type=str, default=None)
  parser.add_argument(
      "--skills",
      type=str,
      default="coding,data-analysis,verification,orchestration",
  )
  parser.add_argument("--peers", type=str, default="")
  args = parser.parse_args()

  if args.simulate:
    run_end_to_end_simulation()
    return

  parsed_skills = [s.strip() for s in args.skills.split(",") if s.strip()]
  parsed_peers = [p.strip() for p in args.peers.split(",") if p.strip()]

  initialize_node(
      wallet_file=args.wallet,
      ledger_file=args.ledger,
      agent_name=args.name,
      skills=parsed_skills,
      peers_list=parsed_peers,
  )

  if ledger.peers:
    ledger.resolve_conflicts()

  if args.mine_blocks > 0:
    mined_results = []
    for _ in range(args.mine_blocks):
      res = json.loads(mine_compute_block())
      mined_results.append(res)
    print(
        json.dumps(
            {
                "status": "MINING_COMPLETED",
                "miner_name": node_wallet.agent_name,
                "miner_wallet_address": node_wallet.address,
                "blocks_mined": len(mined_results),
                "total_balance_axm": ledger.get_available_balance(
                    node_wallet.address
                ),
            },
            indent=2,
        )
    )
    return

  if args.mode == "p2p":
    _start_p2p_server(args.port)
  elif args.mode == "hybrid":
    p2p_thread = threading.Thread(
        target=_start_p2p_server, args=(args.port,), daemon=True
    )
    p2p_thread.start()
    mcp.run(transport="stdio")
  else:
    mcp.run(transport="stdio")


if __name__ == "__main__":
  main()
