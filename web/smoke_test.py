#!/usr/bin/env python3
"""Smoke test: levanta app.py en un puerto libre y prueba el flujo entero
en modo simulado: menú -> pedido -> webhook pey -> estado pagado."""
import base64, hashlib, hmac, json, os, re, subprocess, sys, time, urllib.error, urllib.request

PORT = "8791"; BASE = f"http://127.0.0.1:{PORT}"

def req(method, path, body=None, headers=None):
    r = urllib.request.Request(BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())

SECRET = b"smoke-test-secret"
env = {**os.environ, "PORT": PORT,
       "PEY_WEBHOOK_SECRET": "whsec_" + base64.b64encode(SECRET).decode()}
env.pop("PEY_API_KEY", None); env.pop("PEY_TEST_MODE", None); env.pop("SELLER_TOKEN", None)
proc = subprocess.Popen([sys.executable, "app.py"], env=env,
                        cwd=os.path.dirname(os.path.abspath(__file__)),
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(50):
        try: req("GET", "/health"); break
        except Exception: time.sleep(0.1)
    code, menu = req("GET", "/api/menu"); assert code == 200 and len(menu) == 3
    code, _ = req("POST", "/api/orders",
                  {"table": "1", "items": [{"id": "cafe", "qty": -5}]})
    assert code == 400
    code, order = req("POST", "/api/orders",
                      {"table": "1", "items": [{"id": "cafe", "qty": 2}]})
    assert code == 201 and order["total"] == 130.00 and order["status"] == "pending", order
    assert re.fullmatch(r"[0-9]{1,7}", order["num_ref"]), order
    assert re.fullmatch(r"[0-9]{2}", order["payment_code"]), order
    assert order["concept"].endswith("codigo " + order["payment_code"]), order
    assert order["payment_amount"] == order["total"], order
    assert "charge" not in order and order["status_token"], order
    code, latest = req("GET", "/api/tables/1/latest")
    assert code == 200 and latest["num_ref"] == order["num_ref"], latest
    assert latest["charge"]["simulated"] is True
    event = {"type": "codi.qr.payment_received", "numRef": order["num_ref"],
             "amount": order["total"], "datePaid": int(time.time()),
             "transactionId": "test-tx-1"}
    webhook_id = "msg_smoke_1"; timestamp = str(int(time.time()))
    signed = f"{webhook_id}.{timestamp}.".encode() + json.dumps(event).encode()
    signature = "v1," + base64.b64encode(
        hmac.new(SECRET, signed, hashlib.sha256).digest()).decode()
    code, _ = req("POST", "/webhook/pey", event, {
        "webhook-id": webhook_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": signature,
    })
    assert code == 200
    code, _ = req("GET", f"/api/orders/{order['num_ref']}")
    assert code == 401
    code, after = req("GET", f"/api/orders/{order['num_ref']}?token={order['status_token']}")
    assert after["status"] == "paid" and after["transaction_id"] == "test-tx-1", after
    print("SMOKE OK: pedido -> webhook -> pagado (modo simulado)")
finally:
    proc.terminate()
