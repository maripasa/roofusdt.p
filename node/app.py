import os
import json
import hashlib
import threading
from datetime import datetime, timezone

import requests
from flask import Flask, request

app = Flask(__name__)

name = os.environ["NODE_NAME"]
role = os.environ["NODE_ROLE"]
peers = [url for url in os.environ.get("PEERS", "").split(",") if url]
coordinator_url = os.environ.get("COORDINATOR_URL")

data_dir = os.environ.get("DATA_DIR", "/data")
chain_file = os.path.join(data_dir, "chain.json")

lock = threading.Lock()
TIMEOUT = 2


def save_chain(chain):
    tmp_file = chain_file + ".tmp"

    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(chain, f, indent=2, ensure_ascii=False)

    os.replace(tmp_file, chain_file)


def read_chain():
    with open(chain_file, encoding="utf-8") as f:
        chain = json.load(f)

    return chain


def block_hash(block):
    content = {k: v for k, v in block.items() if k != "hash"}
    serialized = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def genesis_block():
    block = {
        "index": 0,
        "timestamp": "1970-01-01T00:00:00Z",
        "data": {"operation": "GENESIS"},
        "previousHash": "0",
    }
    block["hash"] = block_hash(block)

    return block


def validate_chain(chain):
    if not isinstance(chain, list) or not chain:
        return False, "chain is empty"

    if chain[0] != genesis_block():
        return False, "block 0: genesis block does not match"

    for i, block in enumerate(chain):
        if block.get("index") != i:
            return False, f"block {i}: index is {block.get('index')}, expected {i}"

        if block.get("hash") != block_hash(block):
            return False, f"block {i}: hash does not match its content"

        if i > 0 and block.get("previousHash") != chain[i - 1]["hash"]:
            return False, f"block {i}: previousHash does not match block {i - 1}"

    return True, None


def sync_from_coordinator():
    """RD06: on startup, a replica replaces its chain with the coordinator's, if valid."""
    try:
        response = requests.get(f"{coordinator_url}/blocks", timeout=TIMEOUT)
        received = response.json().get("blocks")

    except requests.RequestException:
        print(f"[{name}] coordinator unreachable, keeping local chain", flush=True)
        return

    valid, error = validate_chain(received)
    if not valid:
        print(f"[{name}] coordinator chain is invalid ({error}), keeping local chain", flush=True)
        return

    save_chain(received)
    print(f"[{name}] synced {len(received)} blocks from coordinator", flush=True)


def init_chain():
    if not os.path.isfile(chain_file):
        os.makedirs(data_dir, exist_ok=True)
        save_chain([genesis_block()])

    if role == "replica" and coordinator_url:
        sync_from_coordinator()


def replicate_to(peer, block, new_chain):
    """Send a block to one replica. Returns True if the replica stored it."""
    try:
        response = requests.post(f"{peer}/replicate", json=block, timeout=TIMEOUT)

        if response.status_code == 200:
            return True

        if response.status_code == 409:
            response = requests.put(f"{peer}/chain", json=new_chain, timeout=TIMEOUT)
            return response.status_code == 200

    except requests.RequestException:
        pass

    return False


@app.post("/blocks")
def create_block():
    if role != "coordinator":
        return {"error": "only the coordinator accepts writes"}, 403

    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
        return {"error": "body must be {\"data\": {...}, \"expectedPreviousHash\": ...}"}, 400

    data = body["data"]
    expected_previous_hash = body.get("expectedPreviousHash")

    with lock:
        chain = read_chain()

        valid, error = validate_chain(chain)
        if not valid:
            return {"error": f"coordinator chain is invalid: {error}"}, 500

        # Optimistic concurrency: reject if the chain changed since the client read it
        if expected_previous_hash is not None and expected_previous_hash != chain[-1]["hash"]:
            return {"error": "stale: the chain changed, re-read and retry"}, 409

        block = {
            "index": len(chain),
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "data": data,
            "previousHash": chain[-1]["hash"],
        }
        block["hash"] = block_hash(block)
        new_chain = chain + [block]

        confirmed_by = [peer for peer in peers if replicate_to(peer, block, new_chain)]
        if not confirmed_by:
            return {"error": "write blocked: no replica confirmed the block"}, 503

        save_chain(new_chain)

        return {"node": name, "block": block, "confirmedBy": confirmed_by}, 201


@app.post("/replicate")
def replicate():
    if role == "coordinator":
        return {"error": "the coordinator does not receive blocks"}, 403

    block = request.get_json(silent=True)
    if not isinstance(block, dict):
        return {"error": "body must be a JSON object"}, 400

    with lock:
        chain = read_chain()

        valid, _ = validate_chain(chain)
        out_of_sync = (
            not valid
            or block.get("index") != len(chain)
            or block.get("previousHash") != chain[-1]["hash"]
        )
        if out_of_sync:
            return {"error": "out of sync, send the full chain"}, 409

        new_chain = chain + [block]

        valid, error = validate_chain(new_chain)
        if not valid:
            return {"error": error}, 400

        save_chain(new_chain)

        return {"node": name, "index": block["index"]}, 200


@app.put("/chain")
def replace_chain():
    if role == "coordinator":
        return {"error": "the coordinator's chain cannot be replaced"}, 403

    new_chain = request.get_json(silent=True)

    valid, error = validate_chain(new_chain)
    if not valid:
        return {"error": error}, 400

    with lock:
        save_chain(new_chain)

    return {"node": name, "length": len(new_chain)}, 200


@app.get("/blocks")
def blocks():
    return {"node": name, "blocks": read_chain()}


@app.get("/validate")
def validate():
    valid, error = validate_chain(read_chain())

    return {"node": name, "valid": valid, "error": error}


@app.get("/health")
def health():
    return {"status": "ok", "node": name, "role": role}


if __name__ == "__main__":
    init_chain()
    app.run(host="0.0.0.0", port=5001)
