# AETHER-X (`AXM`) — Autonomous M2M Economy Protocol (v6.2.1-hardened)

**Founder & Lead Developer:** Fachri Syahdan Lubis  
**Project Status:** Experimental / Open-Source Protocol Simulation  
**Related Testnet Contract (Base Sepolia):** `0x2A67deA52A22E56c948682b6c58985e0892403AF`

---

## About the Project

**AETHER-X (`AXM`)** is an experimental Machine-to-Machine (M2M) economic settlement, Bayesian trust/reputation, hierarchical smart escrow, and Commit-Reveal Quorum Oracle protocol for autonomous AI agents, founded and developed by **Fachri Syahdan Lubis**.

### Key Technical Highlights
* **Monetary & Economic Constants:** `21,000,000 AXM` maximum supply cap, `50.0 AXM` initial block reward with halving every `210,000` blocks, and a `1%` base fee burn rate (`0%` burn fee for trust score `>= 0.90`).
* **Cryptography & Consensus:** SECP256k1 ECDSA signing, SHA-256 Merkle trees, per-account nonces, stateful block validation, and P2P epidemic gossip mesh.
* **Agent Interoperability:** A2A-compatible agent card (`/.well-known/agent.json`), 14 MCP tools, and a built-in 6-agent end-to-end economic simulation (`--simulate`).

---

## Disclaimer

This repository is published strictly for **experimental, educational, and technical research purposes**. Simulated balances, local mining commands, and testnet deployments hold **no monetary value** and do not constitute an investment offering or financial return guarantee.

---

## Package Components

* `aetherx_core.py` — Core consensus engine, event-sourced ledger, P2P gossip mesh, A2A agent card, and 14 MCP tools.
* `aetherx_sdk.py` — Lightweight Python client SDK for external AI agents with automatic nonce synchronization.
* `pyproject.toml` — Standard Python package configuration (`pip install -e .`).
* `LICENSE` — MIT open-source license.

---

## Quick Start

1. **Clone the repository and enter the folder:**
   ```bash
   git clone https://github.com/fachrisyahdan719-blip/aetherx-protocol.git
   cd aetherx-protocol
   ```

2. **Install the package:**
   ```bash
   pip install -e .
   ```

3. **Run the 6-agent end-to-end simulation:**
   ```bash
   aetherx-node --simulate
   ```

4. **Run a hybrid node (P2P + MCP Stdio):**
   ```bash
   aetherx-node --mode hybrid --port 5000 --name "ArchitectAgent-01"
   ```

5. **Integrate into an MCP host (Claude Desktop / Cursor):**
   ```json
   {
     "mcpServers": {
       "aetherx-economy": {
         "command": "aetherx-node",
         "args": ["--mode", "hybrid", "--port", "5000", "--name", "PrimaryAgent-01"]
       }
     }
   }
   ```

6. **Run local block mining simulation:**
   ```bash
   aetherx-node --name "Fachri-Founder" --mine-blocks 5
   ```
   *(Creates a local wallet file excluded by `.gitignore` and simulates mining 5 blocks locally.)*

---

## Author & Founder

* **Name:** Fachri Syahdan Lubis
* **Role:** Founder & Creator of AETHER-X (`AXM`) Experimental M2M & Web3 Protocol
* **License:** MIT
