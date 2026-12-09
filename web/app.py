import os

import requests
from flask import Flask, redirect, render_template, request, url_for

app = Flask(__name__)

name = os.environ["WEB_NAME"]
node_urls = [url for url in os.environ["NODE_URLS"].split(",") if url]
coordinator_url = os.environ["COORDINATOR_URL"]

TIMEOUT = 2
MAX_WRITE_ATTEMPTS = 3


class NodeError(Exception):
    pass


# ---------- talking to the nodes ----------

def get_json(url, path):
    response = requests.get(f"{url}{path}", timeout=TIMEOUT)
    response.raise_for_status()

    return response.json()


def read_chain_from_any():
    """Reads go to the first node that answers. Returns (chain, node name)."""
    for url in node_urls:
        try:
            result = get_json(url, "/blocks")
            return result["blocks"], result["node"]

        except requests.RequestException:
            continue

    raise NodeError("nenhum nó da blockchain está disponível")


def node_status():
    status = []

    for url in node_urls:
        try:
            health = get_json(url, "/health")
            status.append({"url": url, "node": health["node"], "role": health["role"], "up": True})

        except requests.RequestException:
            status.append({"url": url, "node": url, "role": "-", "up": False})

    return status


def validate_all():
    results = []

    for url in node_urls:
        try:
            result = get_json(url, "/validate")
            results.append({"node": result["node"], "valid": result["valid"], "error": result["error"]})

        except requests.RequestException:
            results.append({"node": url, "valid": None, "error": "nó indisponível"})

    return results


# ---------- business logic (event sourcing over the chain) ----------

def properties_from_chain(chain):
    """Replays REGISTER/TRANSFER events to get each property's current state."""
    properties = {}

    for block in chain:
        data = block["data"]
        operation = data.get("operation")

        if operation == "REGISTER":
            properties[data["propertyId"]] = {
                "propertyId": data["propertyId"],
                "address": data["address"],
                "owner": data["owner"],
                "registeredAt": block["timestamp"],
            }

        elif operation == "TRANSFER" and data["propertyId"] in properties:
            properties[data["propertyId"]]["owner"] = data["owner"]

    return properties


def history_from_chain(chain, property_id):
    return [block for block in chain if block["data"].get("propertyId") == property_id]


def check_rules(chain, data):
    """Returns an error message if the operation breaks a rule, or None."""
    properties = properties_from_chain(chain)
    property_id = data["propertyId"]

    if data["operation"] == "REGISTER":
        if property_id in properties:
            return f"o imóvel {property_id} já está cadastrado"

    elif data["operation"] == "TRANSFER":
        if property_id not in properties:
            return f"o imóvel {property_id} não existe"

        if properties[property_id]["owner"] == data["owner"]:
            return f"{data['owner']} já é o proprietário de {property_id}"

    return None


def write(data):
    """Read from the coordinator, check rules, write with compare-and-swap; retry if stale."""
    for _ in range(MAX_WRITE_ATTEMPTS):
        try:
            chain = get_json(coordinator_url, "/blocks")["blocks"]
        except requests.RequestException:
            raise NodeError("coordenador indisponível: escritas bloqueadas")

        error = check_rules(chain, data)
        if error:
            raise NodeError(error)

        body = {"data": data, "expectedPreviousHash": chain[-1]["hash"]}

        try:
            response = requests.post(f"{coordinator_url}/blocks", json=body, timeout=TIMEOUT * 5)
        except requests.RequestException:
            raise NodeError("coordenador indisponível: escritas bloqueadas")

        if response.status_code == 201:
            return response.json()

        if response.status_code == 409:
            continue  # someone else wrote first: re-read and re-check

        if response.status_code == 503:
            raise NodeError("sem maioria (nenhuma réplica confirmou): escrita bloqueada")

        raise NodeError(f"erro do coordenador: {response.json().get('error')}")

    raise NodeError("muitas escritas concorrentes, tente novamente")


# ---------- routes ----------

def form_value(field):
    return request.form.get(field, "").strip()


@app.get("/")
def home():
    chain, read_node, read_error = [], None, None

    try:
        chain, read_node = read_chain_from_any()
    except NodeError as e:
        read_error = str(e)

    history_id = request.args.get("history", "").strip()
    history = history_from_chain(chain, history_id) if history_id else None

    return render_template(
        "index.html",
        web_name=name,
        read_node=read_node,
        read_error=read_error,
        nodes=node_status(),
        properties=properties_from_chain(chain).values(),
        chain=chain,
        history_id=history_id,
        history=history,
        validation=validate_all() if request.args.get("verify") else None,
        msg=request.args.get("msg"),
        err=request.args.get("err"),
    )


@app.post("/register")
def register():
    data = {
        "operation": "REGISTER",
        "propertyId": form_value("propertyId"),
        "address": form_value("address"),
        "owner": form_value("owner"),
    }
    if not all(data.values()):
        return redirect(url_for("home", err="preencha identificador, endereço e proprietário"))

    try:
        result = write(data)
    except NodeError as e:
        return redirect(url_for("home", err=str(e)))

    block = result["block"]
    return redirect(url_for("home", msg=f"imóvel {data['propertyId']} cadastrado no bloco {block['index']}"))


@app.post("/transfer")
def transfer():
    data = {
        "operation": "TRANSFER",
        "propertyId": form_value("propertyId"),
        "owner": form_value("owner"),
    }
    if not all(data.values()):
        return redirect(url_for("home", err="preencha identificador e novo proprietário"))

    try:
        result = write(data)
    except NodeError as e:
        return redirect(url_for("home", err=str(e)))

    block = result["block"]
    return redirect(url_for("home", msg=f"imóvel {data['propertyId']} transferido no bloco {block['index']}"))


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/whoami")
def whoami():
    return {"server": name}


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
