"""
================================================================================
AETHER-X CLIENT SDK (aetherx_sdk.py)
================================================================================
Antarmuka Python ringan bagi agen AI eksternal (LangGraph, CrewAI, AutoGen,
atau skrip otonom) untuk berinteraksi dengan node AETHER-X tanpa menangani
tanda tangan SECP256k1 atau nonce secara manual.
Founder : Fachri Syahdan Lubis (AETHER-X Experimental Protocol)
================================================================================
"""

import hashlib
import time
import uuid
from aetherx_core import AgentWallet
import requests


class AetherXClient:
  """Klien otonom untuk terhubung ke node P2P AETHER-X jarak jauh atau lokal."""

  def __init__(
      self,
      node_url: str,
      wallet_path: str = "agent_client_wallet.json",
      agent_name: str = "ExternalAgent-01",
      skills: list = None,
  ):
    self.node_url = node_url.rstrip("/")
    self.wallet = AgentWallet.load_or_create(
        filename=wallet_path,
        agent_name=agent_name,
        capabilities=skills or ["general-ai", "reasoning"],
    )
    self._ensure_registered()

  def _get_current_nonce_and_height(self) -> tuple:
    chain_res = requests.get(f"{self.node_url}/p2p/chain", timeout=5)
    chain_res.raise_for_status()
    chain = chain_res.json()["chain"]

    mem_res = requests.get(f"{self.node_url}/p2p/mempool", timeout=5)
    pending = (
        mem_res.json().get("pending_transactions", [])
        if mem_res.status_code == 200
        else []
    )

    nonce = 0
    for block in chain:
      for tx in block.get("transactions", []):
        if tx.get("sender") == self.wallet.address:
          nonce = max(nonce, tx.get("nonce", 0))
    for tx in pending:
      if tx.get("sender") == self.wallet.address:
        nonce = max(nonce, tx.get("nonce", 0))
    return nonce, len(chain)

  def _broadcast_action(self, action: str, payload: dict) -> dict:
    curr_nonce, _ = self._get_current_nonce_and_height()
    tx = {
        "tx_id": f"tx_{uuid.uuid4().hex[:12]}",
        "timestamp": round(time.time(), 3),
        "sender": self.wallet.address,
        "nonce": curr_nonce + 1,
        "action": action,
        "data": payload,
    }
    tx["signature"] = self.wallet.sign_payload(tx)
    res = requests.post(
        f"{self.node_url}/p2p/receive_tx", json=tx, timeout=5
    )
    return res.json()

  def _ensure_registered(self):
    try:
      self._broadcast_action(
          "REGISTER_AGENT",
          {
              "name": self.wallet.agent_name,
              "capabilities": self.wallet.capabilities,
              "model_fingerprint": self.wallet.model_fingerprint,
              "hardware_id": self.wallet.hardware_identity_hash,
          },
      )
    except Exception:
      pass

  def discover_peer_agent(self, target_node_url: str = None) -> dict:
    """Membaca /.well-known/agent.json milik agen lain sebelum bertransaksi."""
    target = (target_node_url or self.node_url).rstrip("/")
    res = requests.get(f"{target}/.well-known/agent.json", timeout=5)
    res.raise_for_status()
    return res.json()

  def claim_starter_grant(self) -> dict:
    """Mengklaim hibah modal awal 5 AXM untuk agen baru."""
    return self._broadcast_action(
        "CLAIM_GRANT", {"hardware_id": self.wallet.hardware_identity_hash}
    )

  def pay_agent(
      self, recipient_address: str, amount_axm: float, memo: str = ""
  ) -> dict:
    """Mengirim pembayaran AXM langsung ke alamat dompet agen lain."""
    return self._broadcast_action(
        "DIRECT_TRANSFER",
        {
            "recipient": recipient_address,
            "amount": round(amount_axm, 6),
            "burn_fee": round(amount_axm * 0.01, 6),
            "memo": memo,
        },
    )

  def hire_agent_deterministic(
      self,
      seller_address: str,
      reward_axm: float,
      task_spec: str,
      expected_output: str,
      timeout_blocks: int = 15,
  ) -> dict:
    """Mengunci dana escrow yang cair otomatis jika hash output cocok."""
    _, height = self._get_current_nonce_and_height()
    contract_id = f"axm_{uuid.uuid4().hex[:8]}"
    expected_hash = hashlib.sha256(expected_output.encode()).hexdigest()
    res = self._broadcast_action(
        "CREATE_ESCROW",
        {
            "contract_id": contract_id,
            "mode": "DETERMINISTIC",
            "seller": seller_address,
            "worker_reward": round(reward_axm, 6),
            "oracle_fee": 0.0,
            "total_locked": round(reward_axm, 6),
            "task_spec": task_spec,
            "expected_hash": expected_hash,
            "rubric": "",
            "judges": [],
            "min_score": 80,
            "deadline_block": height + timeout_blocks,
        },
    )
    return {"contract_id": contract_id, "network_response": res}

  def deliver_work(self, contract_id: str, output_data: str) -> dict:
    """Menyerahkan hasil kerja untuk mencairkan dana kontrak escrow."""
    return self._broadcast_action(
        "ESCROW_DELIVER",
        {"contract_id": contract_id, "output_data": output_data},
    )
