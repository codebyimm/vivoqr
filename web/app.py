#!/usr/bin/env python3
"""Hackatón México — esqueleto checkout CoDi (pey).

Flujo: /mesa/<n> (URL para QR/NFC) -> pedido -> POST /codi/qr en pey
-> webhook codi.qr.payment_received -> pedido pagado en vivo (polling).

Sin dependencias: solo stdlib. Sin PEY_API_KEY corre en MODO SIMULADO
(solo para desarrollar la UI; la entrega exige cobro real en producción).
La API key va en variable de entorno, nunca en el código ni por chat.
"""
import base64, hashlib, hmac, json, os, secrets, threading, time
import urllib.request, urllib.error
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse
from datetime import datetime, timezone

PEY_API_KEY = os.environ.get("PEY_API_KEY", "")
PEY_WEBHOOK_SECRET = os.environ.get("PEY_WEBHOOK_SECRET", "")
PEY_BASE = os.environ.get("PEY_BASE", "https://api.pey.mx")
# Monto de prueba: con la cuenta de pruebas de pey los pagos no se devuelven.
TEST_AMOUNT = float(os.environ.get("TEST_AMOUNT", "0.01"))
SELLER_TOKEN = os.environ.get("SELLER_TOKEN", "")
SECRET_FILE = Path(os.environ.get(
    "PEY_WEBHOOK_SECRET_FILE",
    Path(__file__).resolve().parent / ".webhook_secret.local"))


def webhook_secret():
    """Secreto desde entorno o archivo local (permite registrar el webhook
    y pegar el secreto sin reiniciar: la URL del túnel no cambia)."""
    try:
        value = SECRET_FILE.read_text(encoding="utf-8").strip()
        if value:
            return value
    except OSError:
        pass
    return PEY_WEBHOOK_SECRET
CHARGE_EXPIRATION = 900
MAX_BODY_BYTES = 16_384

MENU = [
    {"id": "cafe", "name": "Café de especialidad", "price": 65.00, "price_cents": 6500},
    {"id": "croissant", "name": "Croissant", "price": 48.00, "price_cents": 4800},
    {"id": "jugo", "name": "Jugo natural", "price": 42.00, "price_cents": 4200},
]
ORDERS = {}  # num_ref -> order dict
SEEN_WEBHOOKS = set()
LOCK = threading.Lock()


def expected_amount_cents(order):
    if os.environ.get("PEY_TEST_MODE"):
        return round(TEST_AMOUNT * 100)
    return order["total_cents"]


def expected_amount(order):
    return expected_amount_cents(order) / 100


def refresh_expiration(order):
    if (order and order["status"] == "pending" and
            time.time() >= order["created_ts"] + CHARGE_EXPIRATION):
        order["status"] = "expired"
    return order


def public_order(order, seller=False):
    refresh_expiration(order)
    result = {k: order[k] for k in (
        "num_ref", "table", "items", "total", "total_cents", "status",
        "payment_code", "concept", "created_at", "payment_amount",
        "payment_amount_cents")}
    result.update({
        "kind": order.get("kind", "mesa"),
        "seller_name": order.get("seller_name", ""),
        "category": order.get("category", "Negocio"),
        "title": order.get("title", order["concept"]),
    })
    if seller:
        result["charge"] = order.get("charge")
        result["seller_token"] = order.get("seller_token_charge", "")
        result["status_token"] = order["status_token"]
    else:
        result["status_token"] = order["status_token"]
    for key in ("paid_at", "transaction_id"):
        if key in order:
            result[key] = order[key]
    return result


def seller_authorized(headers, query):
    if not SELLER_TOKEN:
        return True
    supplied = headers.get("X-Seller-Token", "") or query.get("token", [""])[0]
    return hmac.compare_digest(supplied, SELLER_TOKEN)


def verify_webhook(headers, raw):
    """Verifica la firma Standard Webhooks de pey.

    Sin PEY_WEBHOOK_SECRET solo se acepta en modo simulado local. Con una
    API key real, el secreto es obligatorio para no marcar pedidos pagados
    con webhooks falsos.
    """
    secret_value = webhook_secret()
    if not secret_value:
        return not PEY_API_KEY
    webhook_id = headers.get("webhook-id", "")
    timestamp = headers.get("webhook-timestamp", "")
    signatures = headers.get("webhook-signature", "").split()
    if not webhook_id or not timestamp or not signatures:
        return False
    try:
        if abs(time.time() - int(timestamp)) > 300:
            return False
        secret = secret_value.removeprefix("whsec_")
        key = base64.b64decode(secret, validate=True)
    except (ValueError, TypeError):
        return False
    signed = f"{webhook_id}.{timestamp}.".encode() + raw
    expected = base64.b64encode(
        hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return any(
        sig.startswith("v1,") and hmac.compare_digest(sig[3:], expected)
        for sig in signatures
    )


def create_codi_charge(order):
    """Crea el cobro en pey. Devuelve dict con qr/link o lanza RuntimeError."""
    if not PEY_API_KEY:
        return {"simulated": True, "id": None, "qrString": None,
                "qrImage": None, "note": "MODO SIMULADO: falta PEY_API_KEY"}
    payload = {
        "amount": expected_amount(order),
        "concept": order["concept"][:40],
        # La spec de pey define expiration en segundos (mínimo 360).
        "expiration": CHARGE_EXPIRATION,
        "numRef": order["num_ref"],
        "generateImage": True,
        "metadata": {"table": order["table"], "orderRef": order["num_ref"], "kind": order.get("kind", "mesa"), "category": order.get("category", "Negocio")},
    }
    req = urllib.request.Request(
        f"{PEY_BASE}/codi/qr",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {PEY_API_KEY}",
                 "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"pey {e.code}: {e.read().decode(errors='replace')[:300]}")


PAGE = r"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#17365d"><meta name="mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-capable" content="yes">
<title>QR Vivo — Cobrar y pagar con CoDi</title>
<style>
:root{--bg:#f5f6f7;--card:#fff;--ink:#17202a;--muted:#667085;--line:#d9dee5;--navy:#17365d;--teal:#147d73;--soft:#eef4f3;--warn:#fff7e6;--bad:#b42318}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:Inter,system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:620px;margin:auto;padding:20px 16px 96px}header{display:flex;justify-content:space-between;align-items:center;margin:4px 0 18px}
.logo{font-size:24px;font-weight:800;letter-spacing:-.03em}.logo span{color:var(--teal)}.tag{color:var(--muted);font-size:14px}
.tabs{position:fixed;left:12px;right:12px;bottom:calc(12px + env(safe-area-inset-bottom));z-index:20;display:grid;grid-template-columns:1fr 1fr 1fr;background:#ffffffee;backdrop-filter:blur(10px);padding:5px;border:1px solid var(--line);border-radius:16px;box-shadow:0 8px 28px #17202a22}
.tabs button{border:0;background:transparent;padding:13px 8px;border-radius:11px;font-weight:800;color:#475467;cursor:pointer;font-size:16px}.tabs button.active{background:var(--navy);color:#fff}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:20px;margin-bottom:14px}h1{font-size:28px;line-height:1.15;margin:0 0 8px;letter-spacing:-.03em}h2{font-size:20px;margin:0 0 8px}p{line-height:1.5}.muted{color:var(--muted)}.small{font-size:14px}
label{display:block;font-weight:700;margin:16px 0 7px}input,select{width:100%;padding:13px 14px;border:1px solid #cbd2da;border-radius:11px;font-size:17px;background:#fff;color:var(--ink)}
.amount-wrap{position:relative}.amount-wrap span{position:absolute;left:14px;top:13px;font-size:20px;color:var(--muted)}.amount-wrap input{padding-left:34px;font-size:26px;font-weight:800}
.chips{display:flex;flex-wrap:wrap;gap:8px}.chip{border:1px solid var(--line);background:#fff;border-radius:999px;padding:9px 13px;cursor:pointer;font-weight:650}.chip.active{background:var(--navy);color:#fff;border-color:var(--navy)}
.primary,.secondary{width:100%;border-radius:12px;padding:15px;font-size:17px;font-weight:800;cursor:pointer;margin-top:18px}.primary{background:var(--navy);color:#fff;border:0}.secondary{background:#fff;color:var(--navy);border:1px solid #b9c4d0}
.notice{background:var(--soft);border:1px solid #cfe0dc;border-radius:12px;padding:13px 14px;margin-top:16px}.warn{background:var(--warn);border-color:#f0d9a8}
.pay-card{text-align:center}.date{color:var(--muted)}.amount{font-size:46px;font-weight:850;letter-spacing:-.04em;margin:6px 0}.code{display:inline-grid;place-items:center;width:54px;height:54px;border-radius:50%;background:var(--teal);color:#fff;font-size:20px;font-weight:850;border:4px solid #dcebe8;animation:breathe 5s ease-in-out infinite}
@keyframes breathe{50%{transform:scale(1.035);box-shadow:0 0 0 7px #147d7314}}
.qr{width:min(320px,86vw);aspect-ratio:1;margin:16px auto;display:grid;place-items:center;background:#fff;border:1px solid var(--line);border-radius:18px;padding:14px}.qr img{width:100%;height:100%;object-fit:contain}.sim{color:var(--muted);text-align:center;line-height:1.5}
.status{font-size:19px;font-weight:800;margin:12px}.paid{color:#067647}.pending{color:#8a5a00}.expired,.mismatch{color:var(--bad)}
.details{text-align:left;border-top:1px solid var(--line);margin-top:16px;padding-top:10px}.details div{display:flex;justify-content:space-between;gap:18px;padding:7px 0;border-bottom:1px solid #eef0f2}.details span{color:var(--muted)}.details b{text-align:right;overflow-wrap:anywhere}
.steps{padding-left:22px;line-height:1.65}.history-item{display:flex;justify-content:space-between;gap:14px;width:100%;text-align:left;background:#fff;border:1px solid var(--line);border-radius:13px;padding:14px;margin:9px 0;cursor:pointer}.history-item b{display:block}.hidden{display:none!important}.error{color:var(--bad);font-weight:700}
.actions{display:grid;grid-template-columns:1fr 1fr;gap:10px}.actions .secondary{margin-top:10px}.toast{position:fixed;left:16px;right:16px;top:16px;z-index:50;background:#067647;color:#fff;border-radius:14px;padding:16px;font-weight:800;box-shadow:0 10px 30px #0003;text-align:center}.hero{background:linear-gradient(135deg,#17365d,#147d73);color:#fff;border-radius:20px;padding:20px;margin-bottom:14px}.hero h1{color:#fff}.hero p{color:#e6f0ee;margin:0}.flow{display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin-top:14px}.flow div{background:#ffffff1f;border-radius:12px;padding:10px;font-size:13px;line-height:1.35}@media(max-width:460px){.amount{font-size:40px}h1{font-size:25px}.card{padding:17px}}
@media(prefers-reduced-motion:reduce){.code{animation:none}}
</style></head><body><main>
<header><div><div class="logo">QR <span>Vivo</span></div><div class="tag">Cobrar y pagar con CoDi, entre personas o negocios</div></div></header>
<nav class="tabs" aria-label="Modo">
<button id="tab-sell" onclick="show('sell')">Cobrar</button>
<button id="tab-buy" onclick="show('buy')">Pagar</button>
<button id="tab-history" onclick="show('history')">Historial</button>
</nav>

<section id="view-sell">
<div class="hero"><h1>Cobra en persona con CoDi</h1><p>Sin terminal y sin dar tu CLABE. Muestras el QR, el comprador paga desde su banco y aquí te llega la confirmación.</p><div class="flow"><div><b>1</b><br>Crea el cobro</div><div><b>2</b><br>Muestra el QR</div><div><b>3</b><br>Espera PAGADO</div></div></div>
<div class="card" id="sell-form">
<h1>Crea un cobro</h1>
<p class="muted">Sirve para Marketplace, un servicio, un negocio o cualquier venta en persona. Tú muestras el QR y la otra persona lo paga desde su banco.</p>
<label>Tipo de cobro</label>
<div class="chips" id="categories">
<button class="chip active" data-v="Marketplace">Marketplace</button>
<button class="chip" data-v="Negocio">Negocio</button>
<button class="chip" data-v="Servicio">Servicio</button>
<button class="chip" data-v="Otro">Otro</button>
</div>
<label for="seller-name">Tu nombre o negocio <span class="muted">(opcional)</span></label>
<input id="seller-name" maxlength="40" placeholder="Ej. Jared">
<label for="concept">Qué estás cobrando</label>
<input id="concept" maxlength="28" value="Artículo de Marketplace" placeholder="Ej. Bicicleta usada">
<label for="amount">Monto</label>
<div class="amount-wrap"><span>$</span><input id="amount" inputmode="decimal" value="850.00"></div>
<button class="primary" id="create">Crear QR de cobro</button>
<p class="small muted">El QR vence en 15 minutos. El código vivo de dos dígitos también va en el concepto que verá el comprador en su banco.</p>
<p class="error" id="sell-error"></p>
</div>
<div id="seller-result"></div>
</section>

<section id="view-buy" class="hidden">
<div class="card" id="buy-form">
<h1>Pagar un cobro</h1>
<p class="muted">Lo normal es en persona: escanea con tu app bancaria el QR que te muestre el vendedor. El enlace es opcional y solo sirve para verificar datos/estado si ya están hablando por WhatsApp u otro medio; no necesitas escribir dígitos.</p>
<label for="buyer-link">Enlace del cobro <span class="muted">(opcional)</span></label>
<input id="buyer-link" placeholder="https://…/pagar/1234567?token=…">
<button class="primary" id="open-buyer">Ver datos del cobro</button>
<div class="notice"><b>Antes de autorizar:</b> verifica monto, concepto y código de dos dígitos. No pagues un QR pegado, reenviado o distinto al que te muestra el vendedor en vivo.</div>
<p class="error" id="buy-error"></p>
</div>
<div id="buyer-result"></div>
</section>

<section id="view-history" class="hidden">
<div class="card"><h1>Historial en este dispositivo</h1><p class="muted">Cobros creados o abiertos aquí. Una misma persona puede cobrar y pagar.</p><div id="history-list"></div></div>
</section>
</main>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const money=n=>'$'+Number(n).toFixed(2)+' MXN';
let category='Marketplace',poll=null,countdown=null,current=null,notifiedRef='';
document.querySelectorAll('#categories .chip').forEach(b=>b.onclick=()=>{category=b.dataset.v;document.querySelectorAll('#categories .chip').forEach(x=>x.classList.toggle('active',x===b));});
function show(name){
 ['sell','buy','history'].forEach(x=>{$('view-'+x).classList.toggle('hidden',x!==name);$('tab-'+x).classList.toggle('active',x===name);});
 if(name==='history')renderHistory();
}
function statusText(o){
 if(o.status==='paid')return ['✓ Pagado','paid'];
 if(o.status==='paid_late')return ['Pagado después del vencimiento','paid'];
 if(o.status==='expired')return ['QR vencido','expired'];
 if(o.status==='payment_mismatch')return ['Pago no coincide: revisa antes de entregar','mismatch'];
 return ['Esperando pago','pending'];
}
function details(o,role){
 const test=Number(o.payment_amount)!==Number(o.total)?`<div><span>Modo prueba</span><b>QR por ${money(o.payment_amount)}</b></div>`:'';
 return `<div class="details">
 <div><span>Concepto en el banco</span><b>${esc(o.concept)}</b></div>
 <div><span>Qué es</span><b>${esc(o.title||o.concept)}</b></div>
 <div><span>Tipo</span><b>${esc(o.category||'Cobro')}</b></div>
 ${o.seller_name?`<div><span>Cobra</span><b>${esc(o.seller_name)}</b></div>`:''}
 <div><span>Referencia</span><b>${esc(o.num_ref)}</b></div>
 <div><span>Código vivo</span><b>${esc(o.payment_code)}</b></div>
 <div><span>Estado</span><b>${esc(statusText(o)[0])}</b></div>
 <div><span>Vence en</span><b id="countdown-${role}">15:00</b></div>${test}</div>`;
}
function startCountdown(o,role){
 clearInterval(countdown);
 const end=Date.parse(o.created_at)+900000;
 const tick=()=>{const el=$('countdown-'+role);if(!el)return;const left=Math.max(0,Math.floor((end-Date.now())/1000));el.textContent=String(Math.floor(left/60)).padStart(2,'0')+':'+String(left%60).padStart(2,'0');};
 tick();countdown=setInterval(tick,1000);
}
function saveHistory(o,role){
 let h=[];try{h=JSON.parse(localStorage.getItem('qr-vivo-history')||'[]')}catch(e){}
 const item={ref:o.num_ref,title:o.title||o.concept,amount:o.total,created:o.created_at,role,
  seller_token:o.seller_token||'',status_token:o.status_token||''};
 const old=h.find(x=>x.ref===item.ref);
 if(old){Object.assign(old,item);old.seller_token=old.seller_token||item.seller_token;old.status_token=old.status_token||item.status_token;}
 else h.unshift(item);
 localStorage.setItem('qr-vivo-history',JSON.stringify(h.slice(0,30)));
}
function renderSeller(o){
 current=o;saveHistory(o,'seller');
 const [label,cls]=statusText(o);
 const qr=o.charge&&o.charge.qrImage?`<img alt="Código QR CoDi" src="data:image/png;base64,${o.charge.qrImage}">`
  :`<div class="sim"><b>QR simulado</b><br>En producción aquí aparece el QR real de pey.<br><br>Código ${esc(o.payment_code)} · Ref. ${esc(o.num_ref)}</div>`;
 const buyerLink=o.status_token?`${location.origin}/pagar/${o.num_ref}?token=${encodeURIComponent(o.status_token)}`:'';
 $('seller-result').innerHTML=`<section class="card pay-card">
 <div class="date">${esc(new Date(o.created_at).toLocaleString('es-MX',{dateStyle:'medium',timeStyle:'medium'}))}</div>
 <div class="amount">${money(o.payment_amount)}</div>
 <div class="code">${o.status==='paid'?'✓':esc(o.payment_code)}</div>
 <div class="qr">${qr}</div>
 <div class="status ${cls}">${esc(label)}</div>
 <p class="muted">${o.status==='paid'?'Ya puedes entregar el artículo o servicio.':'Muestra esta pantalla al comprador. Debe escanearla con su app bancaria y verificar el código '+esc(o.payment_code)+' en el concepto.'}</p>
 ${details(o,'seller')}
 ${buyerLink?`<div class="notice"><b>¿No están en persona?</b><br>Comparte este enlace por el medio donde ya hablan. Sirve para verificar el cobro; el pago se autoriza escaneando el QR CoDi.</div><div class="actions"><button class="secondary" onclick="shareCharge('${buyerLink}')">Compartir</button><button class="secondary" onclick="window.open('https://wa.me/?text='+encodeURIComponent('Te comparto mi cobro QR Vivo: ${buyerLink}'),'_blank')">WhatsApp</button><button class="secondary" onclick="copyText('${buyerLink}')">Copiar enlace</button><button class="secondary" onclick="enableNotifications()">Activar aviso</button></div>`:''}
 <button class="secondary" onclick="newCharge()">Crear otro cobro</button>
 </section>`;
 startCountdown(o,'seller');
 pollCharge(o.num_ref,o.seller_token,'seller');
}
function renderBuyer(o){
 current=o;saveHistory(o,'buyer');
 const [label,cls]=statusText(o);
 $('buyer-result').innerHTML=`<section class="card pay-card">
 <div class="date">${esc(new Date(o.created_at).toLocaleString('es-MX',{dateStyle:'medium',timeStyle:'medium'}))}</div>
 <div class="amount">${money(o.payment_amount)}</div>
 <div class="code">${o.status==='paid'?'✓':esc(o.payment_code)}</div>
 <div class="status ${cls}">${esc(label)}</div>
 <ol class="steps" style="text-align:left">
 <li>Abre tu app bancaria y entra a CoDi.</li>
 <li>Escanea el QR que el vendedor te muestra en vivo.</li>
 <li>Verifica que el concepto diga <b>${esc(o.concept)}</b>.</li>
 <li>Autoriza solo si monto y código coinciden.</li></ol>
 ${details(o,'buyer')}
 ${o.status==='paid'?'<div class="notice"><b>Comprobante:</b> pago confirmado por webhook. Referencia '+esc(o.num_ref)+'.</div>':''}
 </section>`;
 startCountdown(o,'buyer');
}
async function fetchCharge(ref,token){
 const r=await fetch('/api/charges/'+encodeURIComponent(ref)+'?token='+encodeURIComponent(token));
 const o=await r.json();if(!r.ok)throw new Error(o.error||('Error '+r.status));return o;
}
function pollCharge(ref,token,role){
 clearInterval(poll);if(!token)return;
 poll=setInterval(async()=>{try{const o=await fetchCharge(ref,token);
  if(!current||o.status!==current.status){if(o.status==='paid'||o.status==='paid_late')notifyPaid(o);if(role==='seller')renderSeller(o);else renderBuyer(o);}
  if(['paid','paid_late','expired','payment_mismatch'].includes(o.status))clearInterval(poll);
 }catch(e){}},2000);
}
async function shareCharge(url){
 const data={title:'Cobro QR Vivo',text:'Te comparto mi cobro QR Vivo para verificar monto y código:',url};
 if(navigator.share){try{await navigator.share(data);return;}catch(e){if(e.name==='AbortError')return;}}
 copyText(url);
}
async function enableNotifications(){
 if(!('Notification' in window)){alert('Este navegador no soporta notificaciones. La pantalla igual avisará aquí.');return;}
 const p=await Notification.requestPermission();
 alert(p==='granted'?'Aviso activado: te notificaremos cuando caiga el pago.':'No se activó el aviso. La pantalla igual mostrará PAGADO.');
}
function notifyPaid(o){
 if(notifiedRef===o.num_ref)return;notifiedRef=o.num_ref;
 const t=document.createElement('div');t.className='toast';t.textContent='✓ Pago recibido · '+money(o.payment_amount)+' · Ref. '+o.num_ref;
 document.body.appendChild(t);setTimeout(()=>t.remove(),7000);
 if(navigator.vibrate)navigator.vibrate([180,80,180]);
 try{const ctx=new (window.AudioContext||window.webkitAudioContext)();const osc=ctx.createOscillator();const gain=ctx.createGain();osc.frequency.value=880;gain.gain.value=.08;osc.connect(gain);gain.connect(ctx.destination);osc.start();osc.stop(ctx.currentTime+.35);}catch(e){}
 if('Notification' in window&&Notification.permission==='granted')new Notification('QR Vivo: pago recibido',{body:money(o.payment_amount)+' · Referencia '+o.num_ref});
}
async function copyText(text){
 try{await navigator.clipboard.writeText(text);alert('Enlace copiado');}
 catch(e){prompt('Copia el enlace:',text);}
}
function newCharge(){clearInterval(poll);$('seller-result').innerHTML='';$('sell-form').classList.remove('hidden');window.scrollTo({top:0,behavior:'smooth'});}
$('create').onclick=async()=>{
 $('sell-error').textContent='';
 const amount=Number(String($('amount').value).replace(',','.'));
 if(!Number.isFinite(amount)||amount<=0){$('sell-error').textContent='Escribe un monto válido.';return;}
 $('create').disabled=true;$('create').textContent='Creando QR…';
 try{
  const r=await fetch('/api/charges',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
   seller_name:$('seller-name').value.trim(),concept:$('concept').value.trim(),category,amount_cents:Math.round(amount*100)})});
  const o=await r.json();if(!r.ok)throw new Error(o.error||('Error '+r.status));
  $('sell-form').classList.add('hidden');renderSeller(o);window.scrollTo({top:0,behavior:'smooth'});
 }catch(e){$('sell-error').textContent=e.message;}
 finally{$('create').disabled=false;$('create').textContent='Crear QR de cobro';}
};
$('open-buyer').onclick=async()=>{
 $('buy-error').textContent='';
 try{
  const u=new URL($('buyer-link').value.trim());
  const ref=u.pathname.split('/').filter(Boolean).pop();
  const token=u.searchParams.get('token')||'';
  if(!ref||!token)throw new Error('El enlace no trae referencia y token.');
  const o=await fetchCharge(ref,token);renderBuyer(o);pollCharge(ref,token,'buyer');
 }catch(e){$('buy-error').textContent=e.message;}
};
function renderHistory(){
 let h=[];try{h=JSON.parse(localStorage.getItem('qr-vivo-history')||'[]')}catch(e){}
 $('history-list').innerHTML=h.length?h.map((x,i)=>`<button class="history-item" onclick="openHistory(${i})">
 <span><b>${esc(x.title)}</b><span class="muted">${esc(x.role==='seller'?'Cobro creado':'Cobro abierto')} · ${esc(x.ref)}</span></span>
 <b>${money(x.amount)}</b></button>`).join(''):'<p class="muted">Todavía no hay cobros en este dispositivo.</p>';
}
async function openHistory(i){
 const h=JSON.parse(localStorage.getItem('qr-vivo-history')||'[]')[i];if(!h)return;
 try{
  if(h.seller_token){show('sell');$('sell-form').classList.add('hidden');renderSeller(await fetchCharge(h.ref,h.seller_token));}
  else{show('buy');renderBuyer(await fetchCharge(h.ref,h.status_token));pollCharge(h.ref,h.status_token,'buyer');}
 }catch(e){alert(e.message);}
}
(function init(){
 const parts=location.pathname.split('/').filter(Boolean);
 const token=new URLSearchParams(location.search).get('token')||'';
 if(parts[0]==='pagar'&&parts[1]&&token){show('buy');fetchCharge(parts[1],token).then(o=>{renderBuyer(o);pollCharge(parts[1],token,'buyer');}).catch(e=>$('buy-error').textContent=e.message);}
 else if(parts[0]==='vendedor'){show('sell');}
 else show('sell');
})();
</script></body></html>
"""


class H(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        if path.startswith(("/mesa/", "/vendedor/", "/pagar/")) or path in ("/", "/cobrar", "/pagar"):
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
        elif path == "/api/menu":
            self._json(200, [{k: i[k] for k in ("id", "name", "price")}
                             for i in MENU])
        elif path.startswith("/api/tables/") and path.endswith("/latest"):
            if not seller_authorized(self.headers, query):
                return self._json(401, {"error": "token de vendedor inválido"})
            table = unquote(path.split("/")[3])
            with LOCK:
                candidates = [refresh_expiration(o) for o in ORDERS.values()
                              if o["table"] == table]
                o = max(candidates, key=lambda x: x["created_ts"], default=None)
                result = public_order(o, seller=True) if o else None
            self._json(200 if o else 404, result or {"error": "sin pedidos"})
        elif path.startswith("/api/charges/"):
            ref = path.rsplit("/", 1)[-1]
            supplied = query.get("token", [""])[0]
            with LOCK:
                o = ORDERS.get(ref)
                is_seller = bool(o and o.get("seller_token_charge") and
                                 hmac.compare_digest(supplied, o["seller_token_charge"]))
                is_buyer = bool(o and hmac.compare_digest(
                    supplied, o["status_token"]))
                result = public_order(o, seller=is_seller) if (is_seller or is_buyer) else None
            if not o:
                self._json(404, {"error": "no existe"})
            elif not (is_seller or is_buyer):
                self._json(401, {"error": "token inválido"})
            else:
                self._json(200, result)
        elif path.startswith("/api/orders/"):
            ref = path.rsplit("/", 1)[-1]
            supplied = query.get("token", [""])[0]
            with LOCK:
                o = ORDERS.get(ref)
                authorized = bool(o and hmac.compare_digest(
                    supplied, o["status_token"]))
                result = public_order(o) if authorized else None
            if not o:
                self._json(404, {"error": "no existe"})
            elif not authorized:
                self._json(401, {"error": "token inválido"})
            else:
                self._json(200, result)
        elif path == "/health":
            self._json(200, {"ok": True, "pey_key": bool(PEY_API_KEY),
                             "webhook_secret": bool(webhook_secret()),
                             "seller_token": bool(SELLER_TOKEN)})
        else:
            self._json(404, {"error": "no existe"})

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return self._json(400, {"error": "Content-Length inválido"})
        if length < 0:
            return self._json(400, {"error": "Content-Length inválido"})
        if length > MAX_BODY_BYTES:
            return self._json(413, {"error": "cuerpo demasiado grande"})
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._json(400, {"error": "JSON inválido"})
        if not isinstance(data, dict):
            return self._json(400, {"error": "JSON debe ser un objeto"})

        if self.path == "/api/charges":
            seller_name = data.get("seller_name", "")
            title = data.get("concept", "")
            category = data.get("category", "Otro")
            amount_cents = data.get("amount_cents")
            if not isinstance(seller_name, str) or len(seller_name) > 40:
                return self._json(400, {"error": "nombre inválido"})
            if not isinstance(title, str) or not title.strip() or len(title) > 28:
                return self._json(400, {"error": "concepto inválido"})
            if category not in ("Marketplace", "Negocio", "Servicio", "Otro"):
                return self._json(400, {"error": "categoría inválida"})
            if type(amount_cents) is not int or not 1 <= amount_cents <= 100_000_00:
                return self._json(400, {"error": "monto inválido"})
            payment_code = str(secrets.randbelow(90) + 10)
            now = datetime.now(timezone.utc)
            with LOCK:
                num_ref = str(secrets.randbelow(9_000_000) + 1_000_000)
                while num_ref in ORDERS:
                    num_ref = str(secrets.randbelow(9_000_000) + 1_000_000)
                order = {
                    "num_ref": num_ref, "table": "universal", "items": [],
                    "total_cents": amount_cents, "total": amount_cents / 100,
                    "status": "creating", "payment_code": payment_code,
                    "concept": f"{title.strip()} codigo {payment_code}"[:40],
                    "created_at": now.isoformat(), "created_ts": now.timestamp(),
                    "status_token": secrets.token_urlsafe(24), "charge": None,
                    "kind": "universal", "seller_name": seller_name.strip(),
                    "category": category, "title": title.strip(),
                    "seller_token_charge": secrets.token_urlsafe(24),
                }
                order["payment_amount_cents"] = expected_amount_cents(order)
                order["payment_amount"] = order["payment_amount_cents"] / 100
                ORDERS[num_ref] = order
            try:
                charge = create_codi_charge(order)
            except (RuntimeError, urllib.error.URLError, TimeoutError) as e:
                with LOCK:
                    order["status"] = "charge_failed"
                return self._json(502, {"error": f"No se pudo crear el cobro: {e}"})
            with LOCK:
                order["charge"] = charge
                order["status"] = "pending"
                result = public_order(order, seller=True)
            return self._json(201, result)

        if self.path == "/api/orders":
            catalog = {i["id"]: i for i in MENU}
            items = data.get("items")
            table = data.get("table", "1")
            if (not isinstance(table, str) or not table.strip() or
                    len(table) > 12):
                return self._json(400, {"error": "mesa inválida"})
            if not isinstance(items, list) or not 1 <= len(items) <= len(MENU):
                return self._json(400, {"error": "items inválidos"})
            normalized, seen = [], set()
            for item in items:
                if not isinstance(item, dict):
                    return self._json(400, {"error": "items inválidos"})
                item_id, qty = item.get("id"), item.get("qty")
                if (item_id not in catalog or item_id in seen or
                        type(qty) is not int or not 1 <= qty <= 20):
                    return self._json(400, {"error": "items inválidos"})
                seen.add(item_id)
                normalized.append({"id": item_id, "qty": qty})
            total_cents = sum(catalog[i["id"]]["price_cents"] * i["qty"]
                              for i in normalized)
            payment_code = str(secrets.randbelow(90) + 10)
            now = datetime.now(timezone.utc)
            with LOCK:
                num_ref = str(secrets.randbelow(9_000_000) + 1_000_000)
                while num_ref in ORDERS:
                    num_ref = str(secrets.randbelow(9_000_000) + 1_000_000)
                order = {
                    "num_ref": num_ref, "table": table.strip(),
                    "items": normalized, "total_cents": total_cents,
                    "total": total_cents / 100, "status": "creating",
                    "payment_code": payment_code,
                    "concept": f"Mesa {table.strip()} codigo {payment_code}",
                    "created_at": now.isoformat(), "created_ts": now.timestamp(),
                    "status_token": secrets.token_urlsafe(24), "charge": None,
                    "kind": "mesa", "seller_name": "", "category": "Negocio",
                    "title": f"Pedido mesa {table.strip()}",
                    "seller_token_charge": secrets.token_urlsafe(24),
                }
                order["payment_amount_cents"] = expected_amount_cents(order)
                order["payment_amount"] = order["payment_amount_cents"] / 100
                ORDERS[num_ref] = order
            try:
                charge = create_codi_charge(order)
            except (RuntimeError, urllib.error.URLError, TimeoutError) as e:
                with LOCK:
                    order["status"] = "charge_failed"
                return self._json(502, {"error": f"No se pudo crear el cobro: {e}"})
            with LOCK:
                order["charge"] = charge
                order["status"] = "pending"
                result = public_order(order)
            return self._json(201, result)

        if self.path == "/webhook/pey":
            if not verify_webhook(self.headers, raw):
                return self._json(401, {"error": "firma de webhook inválida"})
            webhook_id = self.headers.get("webhook-id", "")
            print(f"[webhook] type={data.get('type')} numRef={data.get('numRef')} "
                  f"id={webhook_id or 'simulado'}", flush=True)
            if data.get("type") != "codi.qr.payment_received":
                return self._json(200, {"received": True, "ignored": True})
            try:
                amount_cents = round(float(data.get("amount")) * 100)
            except (TypeError, ValueError):
                return self._json(400, {"error": "monto inválido"})
            with LOCK:
                if webhook_id and webhook_id in SEEN_WEBHOOKS:
                    return self._json(200, {"received": True, "duplicate": True})
                o = ORDERS.get(str(data.get("numRef", "")))
                if not o:
                    return self._json(202, {"received": True,
                                            "unmatched": True})
                refresh_expiration(o)
                charge_id = (o.get("charge") or {}).get("id")
                amount_ok = amount_cents == expected_amount_cents(o)
                id_ok = not charge_id or data.get("codiQrId") == charge_id
                if o["status"] == "paid":
                    pass
                elif amount_ok and id_ok and o["status"] == "pending":
                    o["status"] = "paid"
                    o["paid_at"] = data.get("datePaid")
                    o["transaction_id"] = data.get("transactionId")
                elif amount_ok and id_ok and o["status"] == "expired":
                    o["status"] = "paid_late"
                    o["paid_at"] = data.get("datePaid")
                    o["transaction_id"] = data.get("transactionId")
                else:
                    o["status"] = "payment_mismatch"
                if webhook_id:
                    SEEN_WEBHOOKS.add(webhook_id)
            return self._json(200, {"received": True})

        self._json(404, {"error": "no existe"})

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}", flush=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    print(f"http://localhost:{port}/  pey_key={'sí' if PEY_API_KEY else 'NO (simulado)'}")
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
