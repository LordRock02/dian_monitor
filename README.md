# Monitor DIAN – Devolución IVA vehículos híbridos/eléctricos

Revisa https://agendamiento.dian.gov.co/ cada 5 min (±30 s) y avisa por Telegram
cuando el trámite aparece. **Nunca agenda, nunca llena datos personales, nunca resuelve CAPTCHAs.**

## Instalación (PowerShell)
    python -m venv .venv
    .\.venv\Scripts\Activate.ps1
    pip install -r requirements.txt
    python -m playwright install chromium

## Uso
    python dian_monitor.py --test-telegram   # prueba de Telegram
    python dian_monitor.py --once            # un chequeo y sale
    python dian_monitor.py --once --headed   # igual, viendo el navegador
    python dian_monitor.py                   # bucle continuo

Configuración en `.env` (ver `.env.example`). Archivos generados: `state.json`,
`monitor.log`, `hit.png`, `last_error.png`, `captcha.png`.
