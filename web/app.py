import os
from flask import Flask

app = Flask(__name__)
name = os.environ["WEB_NAME"]

@app.get("/")
def home():
    return f"<h1>Sistemas Distribuídos</h1><p>Resposta de {name}</p>"

@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/whoami")
def whoami():
    return {"servidor": name}

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
