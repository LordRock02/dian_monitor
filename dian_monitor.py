"""
Monitor de agendamiento DIAN - Devolución de IVA vehículos híbridos/eléctricos.

Flujo verificado en el portal (dic-2026):
  Inicio -> "Agendar cita" -> "Persona Natural"/"Persona Jurídica"
  -> "Videoatención" -> "Seleccione el tipo de servicio" -> "Devoluciones."
  -> (hoy) modal "No se encontraron especialidades relacionadas según los filtros seleccionados."

El monitor observa y avisa por Telegram. El modo asistido (agendador.py) avanza
hasta el CAPTCHA y lo deja para ti: el bot nunca intenta resolver un CAPTCHA.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import requests
from dotenv import load_dotenv
from playwright.sync_api import (
    Error as PlaywrightError,
    Page,
    TimeoutError as PWTimeout,
    sync_playwright,
)

# --------------------------------------------------------------------------- #
# Configuración
# --------------------------------------------------------------------------- #
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

URL = "https://agendamiento.dian.gov.co/"
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
TIPO_PERSONA = os.getenv("TIPO_PERSONA", "natural").strip().lower()  # natural | juridica
CIUDADES = [c.strip() for c in os.getenv(
    "CIUDADES", "Bogotá,Bucaramanga,Cali,Manizales,Medellín").split(",") if c.strip()]
INTERVALO_SEG = int(os.getenv("INTERVALO_SEG", "300"))
JITTER_SEG = int(os.getenv("JITTER_SEG", "30"))
MODO_ASISTIDO = os.getenv("MODO_ASISTIDO", "si").lower() in ("1", "true", "yes", "si", "sí")
HEADLESS = os.getenv("HEADLESS", "true").lower() in ("1", "true", "yes", "si", "sí")
TIMEOUT_MS = int(os.getenv("TIMEOUT_MS", "30000"))

STATE_FILE = BASE_DIR / "state.json"
LAST_ERROR_PNG = BASE_DIR / "last_error.png"
HIT_PNG = BASE_DIR / "hit.png"
CAPTCHA_PNG = BASE_DIR / "captcha.png"
SIN_PNG = BASE_DIR / "sin_disponibilidad.png"

MSG_SIN_ESPECIALIDADES = "No se encontraron especialidades relacionadas"
# Palabras clave que identifican el trámite buscado (se comparan sin tildes)
KW_VEHICULO = ("vehicul", "hibrid", "electric")
KW_FECHAS = re.compile(
    r"(\b\d{1,2}:\d{2}\s*(a\.?\s*m\.?|p\.?\s*m\.?)?|\b\d{1,2}/\d{1,2}/\d{2,4}\b|horario disponible|fechas? disponibles?)",
    re.IGNORECASE,
)
KW_BLOQUEO = ("access denied", "acceso denegado", "request blocked", "too many requests",
              "has sido bloqueado", "forbidden", "error 403", "error 429")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout),
              logging.FileHandler(BASE_DIR / "monitor.log", encoding="utf-8")],
)
log = logging.getLogger("dian")


def norm(s: str) -> str:
    """Minúsculas y sin tildes, para comparar textos de forma robusta."""
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def ahora() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def send_telegram(text: str, photo: Path | None = None) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("Faltan TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID en .env")
        return False
    api = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
    for intento in range(3):
        try:
            if photo and photo.exists():
                with photo.open("rb") as fh:
                    r = requests.post(f"{api}/sendPhoto",
                                      data={"chat_id": TELEGRAM_CHAT_ID, "caption": text[:1024]},
                                      files={"photo": fh}, timeout=30)
                if r.ok and len(text) > 1024:  # caption limitado: manda el resto como texto
                    requests.post(f"{api}/sendMessage",
                                  data={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=20)
            else:
                r = requests.post(f"{api}/sendMessage",
                                  data={"chat_id": TELEGRAM_CHAT_ID, "text": text,
                                        "disable_web_page_preview": "true"}, timeout=20)
            if r.ok:
                return True
            log.warning("Telegram respondió %s: %s", r.status_code, r.text[:300])
        except requests.RequestException as e:
            log.warning("Error enviando Telegram (intento %d): %s", intento + 1, e)
        time.sleep(3 * (intento + 1))
    return False


# --------------------------------------------------------------------------- #
# Estado (anti-duplicados)
# --------------------------------------------------------------------------- #
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# --------------------------------------------------------------------------- #
# Resultado de un chequeo
# --------------------------------------------------------------------------- #
@dataclass
class Resultado:
    estado: str                       # SIN_DISPONIBILIDAD | DISPONIBLE | CAMBIO | CAPTCHA | ERROR
    detalle: str = ""
    tramites: list[str] = field(default_factory=list)
    ciudades: list[str] = field(default_factory=list)
    horarios: list[str] = field(default_factory=list)
    captura: Path | None = None

    def huella(self) -> str:
        """Firma del estado: sólo se alerta si cambia."""
        base = json.dumps([self.estado, sorted(self.tramites), sorted(self.ciudades),
                           sorted(self.horarios)], ensure_ascii=False)
        return hashlib.sha256(base.encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# Helpers Playwright
# --------------------------------------------------------------------------- #
def click_text(page: Page, texto: str, timeout: int = TIMEOUT_MS) -> None:
    """Clic en el elemento visible más interno que contiene `texto`."""
    loc = page.get_by_text(re.compile(re.escape(texto), re.IGNORECASE)).locator("visible=true").first
    loc.wait_for(state="visible", timeout=timeout)
    loc.scroll_into_view_if_needed()
    loc.click()


def modal_sin_especialidades(page: Page, espera_ms: int) -> bool:
    try:
        page.get_by_text(MSG_SIN_ESPECIALIDADES).locator("visible=true").first.wait_for(
            state="visible", timeout=espera_ms)
        return True
    except PWTimeout:
        return False


def cerrar_modal(page: Page) -> None:
    """Cierra el modal con 'Aceptar' o la X. Nunca falla."""
    try:
        btn = page.locator(".contenido-modal").get_by_text("Aceptar", exact=True).locator("visible=true")
        if btn.count() == 0:
            btn = page.get_by_text("Aceptar", exact=True).locator("visible=true")
        if btn.count():
            btn.first.click(timeout=5000)
            return
        page.locator(".contenido-modal, .modal").get_by_text("×").first.click(timeout=3000)
    except Exception as e:  # noqa: BLE001
        log.debug("No se pudo cerrar el modal: %s", e)
        try:
            page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001
            pass


def hay_captcha_o_bloqueo(page: Page) -> str | None:
    """Detecta un reCAPTCHA *visible* o una página de bloqueo.

    El portal carga iframes de reCAPTCHA ocultos desde el inicio; sólo se
    considera CAPTCHA si alguno es visible en pantalla.
    """
    for fr in page.locator("iframe[src*='recaptcha'], iframe[src*='hcaptcha'], iframe[title*='captcha' i]").all():
        try:
            if fr.is_visible():
                box = fr.bounding_box()
                if box and box["width"] > 50 and box["height"] > 50:
                    return "reCAPTCHA visible en la página"
        except PlaywrightError:
            continue
    try:
        body = norm(page.inner_text("body", timeout=5000))[:5000]
    except PlaywrightError:
        body = ""
    for kw in KW_BLOQUEO:
        if kw in body:
            return f"Posible bloqueo: '{kw}'"
    return None


def screenshot(page: Page, path: Path) -> Path | None:
    try:
        page.screenshot(path=str(path), full_page=True)
        return path
    except Exception as e:  # noqa: BLE001
        log.warning("No se pudo guardar captura %s: %s", path.name, e)
        return None


# --------------------------------------------------------------------------- #
# Chequeo principal
# --------------------------------------------------------------------------- #
SERVICIOS_CONOCIDOS = {norm(s) for s in (
    "RUT y orientación TAC.", "Aduanas.", "Conferencias o capacitaciones.", "Devoluciones.",
    "Autogestión servicios en línea con NAF.", "Inconsistencias Grandes Contribuyentes.",
    "Cobranzas.", "Defensoría.")}


def opciones_nuevas(lineas: list[str]) -> list[str]:
    """Textos que aparecen tras 'Seleccione el tipo de servicio' y antes de 'Anterior',
    quitando los servicios que ya existían hoy."""
    try:
        ini = next(i for i, l in enumerate(lineas) if "seleccione el tipo de servicio" in norm(l))
    except StopIteration:
        ini = 0
    fin = next((i for i in range(ini, len(lineas)) if norm(lineas[i]) == "anterior"), len(lineas))
    return [l for l in lineas[ini + 1:fin] if norm(l) not in SERVICIOS_CONOCIDOS][:15]


def es_tramite_vehiculo(texto: str) -> bool:
    t = norm(texto)
    return ("vehicul" in t and any(k in t for k in ("hibrid", "electric"))) or \
        sum(k in t for k in KW_VEHICULO) >= 2


def navegar_hasta_servicios(page: Page, categoria: str = "Devoluciones", goto: bool = True) -> None:
    """Inicio -> Agendar cita -> tipo persona -> Videoatención -> categoría."""
    if goto:
        page.goto(URL, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
    page.locator('[pantalla="Inicio"][nombre="btnSolicitarCita"]').wait_for(state="visible")
    page.locator('[pantalla="Inicio"][nombre="btnSolicitarCita"]').click()
    page.get_by_text("Seleccione el tipo de persona").wait_for(timeout=TIMEOUT_MS)
    click_text(page, "Jurídica" if TIPO_PERSONA.startswith("jur") else "Natural")
    page.get_by_text("¿Cómo prefiere la cita?").wait_for(timeout=TIMEOUT_MS)
    click_text(page, "Videoatención")
    page.get_by_text("Seleccione el tipo de servicio").wait_for(timeout=TIMEOUT_MS)
    click_text(page, categoria)


def chequear(page: Page, categoria: str = "Devoluciones", forzar_tramite: bool = False) -> Resultado:
    page.goto(URL, wait_until="domcontentloaded", timeout=TIMEOUT_MS)

    if (motivo := hay_captcha_o_bloqueo(page)):
        return Resultado("CAPTCHA", motivo, captura=screenshot(page, CAPTCHA_PNG))

    # 1-4. Agendar cita -> persona -> Videoatención -> categoría
    navegar_hasta_servicios(page, categoria, goto=False)

    if (motivo := hay_captcha_o_bloqueo(page)):
        return Resultado("CAPTCHA", motivo, captura=screenshot(page, CAPTCHA_PNG))

    # 5. Evaluar: modal de "sin especialidades" (el portal lo muestra ~1 s después)
    if modal_sin_especialidades(page, espera_ms=8000):
        captura = screenshot(page, SIN_PNG)  # antes de cerrar, para adjuntarla si se avisa
        cerrar_modal(page)
        return Resultado("SIN_DISPONIBILIDAD", "Modal 'No se encontraron especialidades...'",
                         captura=captura)

    # 6. No hubo modal: leer el desplegable "Trámite" (PasoUno/Servicios)
    import agendador as ag  # import diferido (agendador importa este módulo)
    carpeta = ag.nueva_carpeta()
    page.wait_for_timeout(1500)
    sel = ag.ctrl(page, "PasoUno", "Servicios").locator("select")
    opciones = [o for o in ag.esperar_opciones(sel, ms=5000) if o] if sel.count() else []
    captura = ag.guardar_paso(page, carpeta, "01_tramites")
    tramites = [o for o in opciones if es_tramite_vehiculo(o)]
    if forzar_tramite and opciones and not tramites:  # sólo para pruebas con otra categoría
        tramites = opciones[:1]
    if not tramites:
        lineas = [l.strip() for l in page.inner_text("body").splitlines() if l.strip()]
        tramites = [l for l in lineas if es_tramite_vehiculo(l)]

    if not tramites:
        # Desapareció el modal pero no se reconoce el trámite por palabras clave:
        # se avisa igual como "CAMBIO" (la DIAN podría llamarlo de otra forma).
        nuevas = opciones or opciones_nuevas(
            [l.strip() for l in page.inner_text("body").splitlines() if l.strip()])
        log.info("Sin modal y sin trámite reconocido. Opciones: %s", " | ".join(nuevas))
        return Resultado("CAMBIO",
                         "Ya no sale el modal de 'No se encontraron especialidades', pero no "
                         f"reconocí un trámite de vehículos híbridos/eléctricos. HTML y capturas en {carpeta.name}.",
                         tramites=nuevas[:15], captura=captura)

    # 7. Seleccionar el trámite y pasar al Paso 2 SOLO para leer fechas/horas (no agenda).
    ciudades: list[str] = []
    fechas: list[str] = []
    horarios: list[str] = []
    try:
        if tramites[0] in opciones:
            ag.seleccionar_tramite(page, tramites[0])
            if modal_sin_especialidades(page, espera_ms=3000):
                captura = screenshot(page, SIN_PNG)
                cerrar_modal(page)
                return Resultado("SIN_DISPONIBILIDAD",
                                 f"El trámite '{tramites[0]}' aparece pero responde sin especialidades",
                                 captura=captura)
            ag.siguiente(page, "PasoUno", timeout=10000)
            ag.paso_visible(page, "PasoDos", "txtPasoDos")
            ag.guardar_paso(page, carpeta, "02_paso_dos")
            sel_c = ag.ctrl(page, "PasoDos", "Ciudades").locator("select")
            if sel_c.count() and sel_c.is_visible():
                todas = [o for o in ag.esperar_opciones(sel_c, ms=5000) if o]
                ciudades = [o for o in todas if any(norm(c) in norm(o) for c in CIUDADES)] or todas
                if ciudades:
                    ag.elegir_ciudad_y_sede(page)
            fechas, horarios = ag.leer_fechas_y_horas(page)
            captura = ag.guardar_paso(page, carpeta, "03_fechas_horas") or captura
    except Exception as e:  # noqa: BLE001
        log.info("No se pudieron leer fechas/horas (se alerta igual): %s", e)
        captura = ag.guardar_paso(page, carpeta, "99_error_lectura") or captura

    detalle = "Se puede seleccionar el trámite de devolución de vehículos híbridos/eléctricos."
    if fechas and not horarios:
        detalle += f" Días habilitados: {', '.join(fechas[:5])}."
    elif not fechas:
        detalle += " No vi días habilitados en el calendario."
    if captura:
        try:
            HIT_PNG.write_bytes(Path(captura).read_bytes())
            captura = HIT_PNG
        except OSError:
            pass
    return Resultado("DISPONIBLE", detalle, tramites=tramites[:5], ciudades=ciudades[:10],
                     horarios=horarios, captura=captura)


def ejecutar_ciclo(state: dict) -> Resultado:
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=HEADLESS)
        ctx = browser.new_context(
            locale="es-CO",
            timezone_id="America/Bogota",
            viewport={"width": 1280, "height": 900},
        )
        page = ctx.new_page()
        page.set_default_timeout(TIMEOUT_MS)
        try:
            res = chequear(page)
        except Exception as e:  # noqa: BLE001
            log.exception("Fallo inesperado en el chequeo")
            res = Resultado("ERROR", f"{type(e).__name__}: {e}"[:500],
                            captura=screenshot(page, LAST_ERROR_PNG))
        finally:
            ctx.close()
            browser.close()

    procesar_resultado(res, state)

    # Modo asistido: abre una ventana visible, avanza y rellena hasta el CAPTCHA.
    if res.estado == "DISPONIBLE" and MODO_ASISTIDO and not state.get("cita_agendada"):
        import agendador as ag
        tramite = next((t for t in res.tramites if es_tramite_vehiculo(t)), None)
        if ag.asistir(tramite=tramite):
            state["cita_agendada"] = ahora()
            save_state(state)
    return res


def procesar_resultado(res: Resultado, state: dict) -> None:
    huella = res.huella()
    previo = state.get("ultima_huella")
    log.info("Resultado: %s - %s", res.estado, res.detalle)

    if res.estado == "DISPONIBLE":
        if huella != previo:
            partes = [
                "🚗⚡ DIAN: ¡HAY DISPONIBILIDAD! Devolución IVA vehículos híbridos/eléctricos",
                f"🕒 Revisión: {ahora()}",
                f"👤 Tipo persona: {TIPO_PERSONA} | Modalidad: Videoatención",
                f"📋 Trámite(s): {'; '.join(res.tramites)}",
            ]
            if res.ciudades:
                partes.append(f"📍 Ciudades detectadas: {', '.join(res.ciudades)}")
            if res.horarios:
                partes.append("📅 Fechas/horas vistas:\n" + "\n".join(f"  • {h}" for h in res.horarios))
            partes.append(res.detalle)
            if MODO_ASISTIDO:
                partes += ["", "🖥️ Abriendo ventana en tu PC y rellenando datos (te aviso cuando esté lista).",
                           "📱 Si estás fuera, entra ya desde el celular:", URL]
            else:
                partes += ["", "⚠️ El bot NO agendó nada. Entra y complétala manualmente:", URL]
            if send_telegram("\n".join(partes), res.captura):
                state["ultima_huella"] = huella
                state["ultima_alerta"] = ahora()
        else:
            log.info("Disponibilidad ya notificada (sin cambios); no se repite alerta.")

    elif res.estado == "CAMBIO":
        if huella != previo:
            partes = [
                "🔔 DIAN: CAMBIO DETECTADO en Devoluciones (Videoatención)",
                f"🕒 Revisión: {ahora()}",
                res.detalle,
            ]
            if res.tramites:
                partes.append(f"📋 Opciones nuevas en pantalla: {'; '.join(res.tramites)}")
            partes += ["", "⚠️ El bot NO agendó nada. Entra a revisar:", URL]
            if send_telegram("\n".join(partes), res.captura):
                state["ultima_huella"] = huella
                state["ultima_alerta"] = ahora()
        else:
            log.info("Cambio ya notificado (sin novedades); no se repite alerta.")

    elif res.estado == "SIN_DISPONIBILIDAD":
        if previo and state.get("ultimo_estado") in ("DISPONIBLE", "CAMBIO"):
            send_telegram(f"ℹ️ DIAN: volvió el mensaje de 'sin especialidades' ({ahora()}). Sigo vigilando.",
                          res.captura)
        state["ultima_huella"] = None

    elif res.estado == "CAPTCHA":
        if state.get("ultimo_estado") != "CAPTCHA":
            send_telegram(f"🛑 DIAN: CAPTCHA o bloqueo detectado ({ahora()}).\n{res.detalle}\n"
                          f"Pauso este ciclo y reintento en el siguiente.\n{URL}", res.captura)

    elif res.estado == "ERROR":
        state["errores_seguidos"] = state.get("errores_seguidos", 0) + 1
        # Avisar al 3er error seguido (y luego cada 12 ≈ 1 h) para no hacer spam.
        n = state["errores_seguidos"]
        if n == 3 or (n > 3 and n % 12 == 0):
            send_telegram(f"⚠️ DIAN monitor: {n} errores seguidos ({ahora()}).\n{res.detalle}",
                          res.captura)
    if res.estado != "ERROR":
        state["errores_seguidos"] = 0

    state["ultimo_estado"] = res.estado
    state["ultima_revision"] = ahora()
    save_state(state)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main() -> None:
    ap = argparse.ArgumentParser(description="Monitor DIAN devolución IVA vehículos híbridos/eléctricos")
    ap.add_argument("--once", action="store_true", help="Ejecuta un único chequeo y sale")
    ap.add_argument("--test-telegram", action="store_true", help="Envía un mensaje de prueba y sale")
    ap.add_argument("--headed", action="store_true", help="Muestra el navegador (depuración)")
    ap.add_argument("--test-screenshot", action="store_true",
                    help="Recorre el portal y envía la captura a Telegram (prueba)")
    ap.add_argument("--probar-lectura", action="store_true",
                    help="Prueba la lectura de trámite/fechas/horas usando el servicio RUT (no envía nada)")
    ap.add_argument("--probar-asistido", action="store_true",
                    help="Prueba el modo asistido con el servicio RUT (no agenda; se detiene en el CAPTCHA)")
    ap.add_argument("--get-chat-id", action="store_true",
                    help="Muestra los chat_id que han escrito al bot (escríbele /start antes)")
    args = ap.parse_args()

    if args.get_chat_id:
        r = requests.get(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates", timeout=20)
        data = r.json()
        if not data.get("ok"):
            print(f"Error de Telegram: {data}")
            sys.exit(1)
        chats = {}
        for upd in data.get("result", []):
            msg = upd.get("message") or upd.get("channel_post") or upd.get("my_chat_member") or {}
            chat = msg.get("chat")
            if chat:
                chats[chat["id"]] = chat.get("username") or chat.get("title") or chat.get("first_name")
        if not chats:
            print("No hay mensajes. Abre tu bot en Telegram, pulsa Iniciar / escribe /start y repite.")
            sys.exit(1)
        for cid, nombre in chats.items():
            print(f"TELEGRAM_CHAT_ID={cid}   ({nombre})")
        sys.exit(0)

    global HEADLESS
    if args.headed:
        HEADLESS = False

    if args.probar_lectura:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=HEADLESS)
            page = browser.new_page(locale="es-CO", viewport={"width": 1280, "height": 900})
            page.set_default_timeout(TIMEOUT_MS)
            res = chequear(page, categoria="RUT y orientación TAC.", forzar_tramite=True)
            browser.close()
        print(f"{res.estado}: {res.detalle}\nTrámites: {res.tramites}\nCiudades: {res.ciudades}")
        print("Horarios:\n  " + "\n  ".join(res.horarios))
        sys.exit(0)

    if args.probar_asistido:
        import agendador as ag
        ag.asistir(categoria="RUT y orientación TAC.", auto_confirmar=False,
                   espera_min=3, prueba=True)
        sys.exit(0)

    if args.test_screenshot:
        # Recorre el flujo real y envía la captura, sin tocar state.json ni alertas.
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=HEADLESS)
            ctx = browser.new_context(locale="es-CO", timezone_id="America/Bogota",
                                      viewport={"width": 1280, "height": 900})
            page = ctx.new_page()
            page.set_default_timeout(TIMEOUT_MS)
            try:
                res = chequear(page)
            except Exception as e:  # noqa: BLE001
                res = Resultado("ERROR", f"{type(e).__name__}: {e}"[:500],
                                captura=screenshot(page, LAST_ERROR_PNG))
            finally:
                ctx.close()
                browser.close()
        foto = res.captura
        ok = send_telegram(f"🧪 Prueba del monitor DIAN ({ahora()})\n"
                           f"Estado detectado: {res.estado}\n{res.detalle}\n{URL}", foto)
        print(f"{res.estado}: {res.detalle} | Telegram {'enviado ✅' if ok else 'falló ❌'}")
        sys.exit(0 if ok else 1)

    if args.test_telegram:
        ok = send_telegram(f"✅ Prueba del monitor DIAN ({ahora()}). Telegram funciona.\n{URL}")
        print("Mensaje enviado ✅" if ok else "Fallo al enviar ❌ (revisa monitor.log)")
        sys.exit(0 if ok else 1)

    state = load_state()
    if args.once:
        res = ejecutar_ciclo(state)
        print(f"{res.estado}: {res.detalle}")
        return

    log.info("Monitor iniciado. Persona=%s, ciudades=%s, intervalo=%ss±%ss",
             TIPO_PERSONA, CIUDADES, INTERVALO_SEG, JITTER_SEG)
    while True:
        res = ejecutar_ciclo(state)
        espera = max(60, INTERVALO_SEG + random.randint(-JITTER_SEG, JITTER_SEG))
        if res.estado == "CAPTCHA":
            espera *= 2  # back-off: no insistir si el sitio nos está frenando
        log.info("Próxima revisión en %d s", espera)
        try:
            time.sleep(espera)
        except KeyboardInterrupt:
            log.info("Detenido por el usuario.")
            break


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Detenido por el usuario.")
