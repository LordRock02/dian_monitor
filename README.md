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

## Agendamiento asistido (agendador.py)
Cuando detecta el trámite, abre una ventana **visible** en el PC, avanza solo por
Paso 1 (trámite) → Paso 2 (primera fecha y hora libres) → Paso 3 (rellena tus datos
del `.env`) y **se detiene en el reCAPTCHA**. Tú resuelves el CAPTCHA, marcas la
casilla de tratamiento de datos y pulsas Siguiente → Agendar cita
(o el bot lo pulsa si `AUTO_CONFIRMAR=si`). Cada paso queda en `capturas/<fecha>/`
como `.html` + `.png`.

    python dian_monitor.py --probar-lectura    # lee fechas/horas usando el servicio RUT
    python dian_monitor.py --probar-asistido   # abre la ventana con RUT y para en el CAPTCHA (no agenda)
