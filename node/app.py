import os
from flask import Flask

app = Flask(__name__)
name = os.environ["NODE_NAME"]
role = os.environ["NODE_ROLE"]

@app.get("/health")
def health():
    return {"status": "ok", "no": name, "papel": role}

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001)
