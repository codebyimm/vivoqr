# QR Vivo

Cobros CoDi universales para cualquier persona: Marketplace, negocio, servicio u otro. Una misma persona puede vender y comprar.

## Formas de uso
- **Web:** backend + interfaz en Render (`web/`). Crea el QR con pey, recibe el webhook firmado y marca PAGADO.
- **Android:** APK instalable (`android/`), cliente de la web/backend. Se compila en GitHub Actions y se descarga desde Releases.
- **PC:** lanzador en `pc/` que abre la interfaz web configurada.

## Seguridad
Nunca pongas tu API key de pey ni el secreto del webhook en el APK, en GitHub o en el cliente PC. Viven solo como variables de entorno del backend.

## Backend en Render
1. Crea un Web Service desde este repo, raíz `web/`.
2. Start command: `python3 app.py`.
3. Variables: `PEY_API_KEY`, `PEY_WEBHOOK_SECRET`, `SELLER_TOKEN`, `PEY_TEST_MODE=1`, `TEST_AMOUNT=0.01`.
4. Registra en pey el webhook `https://TU-SERVICIO.onrender.com/webhook/pey`.

## Android
Cambia `SERVER_URL` en `android/app/build.gradle` por la URL pública de Render antes de compilar. El workflow `.github/workflows/android.yml` genera el APK debug en cada push y lo sube como artefacto.
