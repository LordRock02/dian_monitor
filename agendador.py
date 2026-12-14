"""
Agendamiento ASISTIDO de la cita DIAN.

Cuando el monitor detecta el trámite, este módulo abre un navegador VISIBLE en
tu PC y avanza solo por el flujo real del portal (estructura verificada dic-2026):

  PasoUno   -> Tipo persona, Videoatención, categoría, desplegable "Trámite"
  PasoDos   -> (Ciudad/Sede si aplica), Fecha (calendario Kendo), Hora
  PasoTres  -> Datos personales + reCAPTCHA + casilla de tratamiento de datos
  PasoCuatro-> Resumen y botón "Agendar cita"

El bot rellena todo lo que puede y SE DETIENE en el reCAPTCHA: ese paso, la
casilla de tratamiento de datos y "Siguiente" los haces tú en la ventana abierta.
Opcionalmente (AUTO_CONFIRMAR=si) pulsa "Agendar cita" cuando llegues al Paso 4.
En cada paso guarda el HTML y una captura en capturas/<fecha>/.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import Locator, Page, TimeoutError as PWTimeout, sync_playwright

import dian_monitor as dm

TIPO_DOCUMENTO = os.getenv("TIPO_DOCUMENTO", "Cédula de ciudadanía")
NUMERO_DOCUMENTO = os.getenv("NUMERO_DOCUMENTO", "").strip()
NOMBRE_COMPLETO = os.getenv("NOMBRE_COMPLETO", "").strip()
TELEFONO = os.getenv("TELEFONO", "").strip()
CORREO = os.getenv("CORREO", "").strip()
AUTO_CONFIRMAR = os.getenv("AUTO_CONFIRMAR", "no").lower() in ("1", "true", "si", "sí", "yes")
ESPERA_USUARIO_MIN = int(os.getenv("ESPERA_USUARIO_MIN", "15"))

log = dm.log


# --------------------------------------------------------------------------- #
# Helpers sobre los controles del portal ([pantalla=...][nombre=...])
# --------------------------------------------------------------------------- #
def ctrl(page: Page, pantalla: str, nombre: str) -> Locator:
    return page.locator(f'[pantalla="{pantalla}"][nombre="{nombre}"]').first


def opciones(sel: Locator) -> list[str]:
    return [t.strip() for t in sel.locator("option").all_inner_texts()]


def esperar_opciones(sel: Locator, minimo: int = 1, ms: int = 10000) -> list[str]:
    """Espera a que el <select> tenga al menos `minimo` opciones no vacías."""
    fin = time.time() + ms / 1000
    while time.time() < fin:
        ops = opciones(sel)
        if len([o for o in ops if o]) >= minimo:
            return ops
        time.sleep(0.3)
    return opciones(sel)


RE_HORA = re.compile(r"\d{1,2}:\d{2}")


def esperar_horas(page: Page, ms: int = 10000) -> list[str]:
    """El select de horas trae opciones residuales (p. ej. 'Cali') hasta que carga:
    sólo se aceptan textos con formato de hora."""
    sel = ctrl(page, "PasoDos", "Horas").locator("select")
    fin = time.time() + ms / 1000
    while time.time() < fin:
        horas = [o for o in opciones(sel) if RE_HORA.search(o)]
        if horas:
            return horas
        time.sleep(0.3)
    return []


def siguiente(page: Page, pantalla: str, timeout: int = 15000) -> None:
    """El botón habilitado sólo tiene tamaño cuando el paso está completo."""
    btn = ctrl(page, pantalla, "btnSiguiente")
    btn.wait_for(state="visible", timeout=timeout)
    btn.scroll_into_view_if_needed()
    btn.click()


def paso_visible(page: Page, pantalla: str, nombre: str, timeout: int = 20000) -> None:
    ctrl(page, pantalla, nombre).wait_for(state="visible", timeout=timeout)


def guardar_paso(page: Page, carpeta: Path, nombre: str) -> Path | None:
    """Guarda HTML + captura del estado actual (para estudiar el flujo)."""
    try:
        carpeta.mkdir(parents=True, exist_ok=True)
        (carpeta / f"{nombre}.html").write_text(page.content(), encoding="utf-8")
        png = carpeta / f"{nombre}.png"
        page.screenshot(path=str(png), full_page=True)
        return png
    except Exception as e:  # noqa: BLE001
        log.warning("No se pudo guardar el paso %s: %s", nombre, e)
        return None


def nueva_carpeta() -> Path:
    return dm.BASE_DIR / "capturas" / datetime.now().strftime("%Y%m%d_%H%M%S")


# --------------------------------------------------------------------------- #
# Pasos reutilizables (también los usa el monitor para leer fechas/horas)
# --------------------------------------------------------------------------- #
def seleccionar_tramite(page: Page, texto_tramite: str) -> None:
    sel = ctrl(page, "PasoUno", "Servicios").locator("select")
    sel.select_option(label=texto_tramite)
    page.wait_for_timeout(800)


def elegir_ciudad_y_sede(page: Page) -> tuple[str, str]:
    """Si el trámite pide ciudad/sede, elige la primera ciudad preferida disponible."""
    ciudad = sede = ""
    sel_c = ctrl(page, "PasoDos", "Ciudades").locator("select")
    if sel_c.count() and sel_c.is_visible():
        ops = esperar_opciones(sel_c, ms=5000)
        reales = [o for o in ops if o]
        if reales:
            preferidas = [o for c in dm.CIUDADES for o in reales if dm.norm(c) in dm.norm(o)]
            ciudad = (preferidas or reales)[0]
            sel_c.select_option(label=ciudad)
            sel_s = ctrl(page, "PasoDos", "Sedes").locator("select")
            if sel_s.count() and sel_s.is_visible():
                sedes = [o for o in esperar_opciones(sel_s, ms=8000) if o]
                if sedes:
                    sede = sedes[0]
                    sel_s.select_option(label=sede)
    return ciudad, sede


def calendario_abierto(page: Page) -> bool:
    try:
        box = ctrl(page, "PasoDos", "Calendario").bounding_box()
        return bool(box and box["height"] > 150)
    except Exception:  # noqa: BLE001
        return False


def abrir_calendario(page: Page) -> None:
    """El campo 'Fecha' (control btnFecha) abre/cierra el calendario Kendo."""
    if calendario_abierto(page):
        return
    btn = ctrl(page, "PasoDos", "btnFecha")
    btn.scroll_into_view_if_needed()
    btn.click(timeout=5000)
    fin = time.time() + 3
    while time.time() < fin and not calendario_abierto(page):
        page.wait_for_timeout(200)
    page.wait_for_timeout(800)  # la animación dura 0.75 s


def dias_habilitados(page: Page, meses: int = 3) -> list[Locator]:
    cal = ctrl(page, "PasoDos", "Calendario")
    sel = "td.k-calendar-td:not(.k-disabled):not(.k-other-month) a"
    for _ in range(meses):
        dias = cal.locator(sel).all()
        if dias:
            return dias
        nxt = cal.locator(".k-nav-next:not(.k-disabled)")
        if not nxt.count():
            break
        nxt.first.click()
        page.wait_for_timeout(1000)
    return []


def leer_fechas_y_horas(page: Page, max_dias: int = 3) -> tuple[list[str], list[str]]:
    """Lee (sin agendar) los primeros días habilitados y sus horas."""
    abrir_calendario(page)
    dias = dias_habilitados(page)
    fechas = [d.get_attribute("title") or d.inner_text() for d in dias]
    horarios: list[str] = []
    for i in range(min(max_dias, len(dias))):
        dias_i = dias_habilitados(page) if i else dias
        if i >= len(dias_i):
            break
        titulo = dias_i[i].get_attribute("title") or dias_i[i].inner_text()
        dias_i[i].click()
        horas = esperar_horas(page, ms=8000)
        if horas:
            horarios.append(f"{titulo}: {', '.join(horas[:8])}{' …' if len(horas) > 8 else ''}")
        if i + 1 < min(max_dias, len(dias)):
            abrir_calendario(page)
    return fechas, horarios


def elegir_primera_fecha_y_hora(page: Page) -> tuple[str, str]:
    abrir_calendario(page)
    dias = dias_habilitados(page)
    if not dias:
        raise RuntimeError("No hay días habilitados en el calendario")
    fecha = dias[0].get_attribute("title") or dias[0].inner_text()
    dias[0].click()
    horas = esperar_horas(page)
    if not horas:
        raise RuntimeError(f"El día {fecha} no tiene horas disponibles")
    ctrl(page, "PasoDos", "Horas").locator("select").select_option(label=horas[0])
    page.wait_for_timeout(500)
    return fecha, horas[0]


def rellenar_datos(page: Page) -> list[str]:
    """Rellena el Paso 3 con los datos del .env. NO toca el CAPTCHA ni la casilla
    de tratamiento de datos ni la pregunta '¿datos correctos?'."""
    hecho = []
    sel_td = ctrl(page, "PasoTres", "TipoDocumento").locator("select")
    if sel_td.count():
        ops = [o for o in esperar_opciones(sel_td, ms=5000) if o]
        match = [o for o in ops if dm.norm(TIPO_DOCUMENTO) in dm.norm(o)]
        if match:
            sel_td.select_option(label=match[0])
            hecho.append(f"tipo doc: {match[0]}")
    if NUMERO_DOCUMENTO:
        inp = ctrl(page, "PasoTres", "tbxNumeroDoc").locator("input")
        inp.fill(NUMERO_DOCUMENTO)
        inp.press("Tab")
        hecho.append("número de documento")
        page.wait_for_timeout(3000)  # el portal busca si el documento ya está registrado
    for nombre, valor, etiqueta in (("tbxNombreCompleto", NOMBRE_COMPLETO, "nombre"),
                                    ("tbxTelefono", TELEFONO, "celular"),
                                    ("tbxCorreo", CORREO, "correo")):
        if not valor:
            continue
        inp = ctrl(page, "PasoTres", nombre).locator("input")
        try:
            if inp.is_visible() and not inp.input_value():
                inp.fill(valor)
                hecho.append(etiqueta)
        except Exception:  # noqa: BLE001
            pass
    return hecho


def visible(page: Page, pantalla: str, nombre: str) -> bool:
    try:
        return ctrl(page, pantalla, nombre).is_visible()
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- #
# Flujo asistido
# --------------------------------------------------------------------------- #
def asistir(tramite: str | None = None, categoria: str = "Devoluciones",
            headless: bool = False, auto_confirmar: bool | None = None,
            espera_min: int | None = None, prueba: bool = False) -> bool:
    """Devuelve True si la cita quedó agendada."""
    auto_confirmar = AUTO_CONFIRMAR if auto_confirmar is None else auto_confirmar
    espera_min = ESPERA_USUARIO_MIN if espera_min is None else espera_min
    carpeta = nueva_carpeta()
    etiqueta = "🧪 PRUEBA " if prueba else ""
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless, args=["--start-maximized"])
        ctx = browser.new_context(locale="es-CO", timezone_id="America/Bogota", no_viewport=True)
        page = ctx.new_page()
        page.set_default_timeout(dm.TIMEOUT_MS)
        try:
            dm.navegar_hasta_servicios(page, categoria)
            if dm.modal_sin_especialidades(page, espera_ms=4000):
                png = guardar_paso(page, carpeta, "00_sin_especialidades")
                log.info("Asistido: el trámite ya no está disponible.")
                dm.send_telegram(f"{etiqueta}😕 DIAN: al abrir la ventana el trámite ya no estaba "
                                 f"disponible (otra vez 'sin especialidades'). Sigo vigilando.\n{dm.URL}", png)
                return False

            sel = ctrl(page, "PasoUno", "Servicios").locator("select")
            ops = [o for o in esperar_opciones(sel) if o]
            if not tramite:
                vehic = [o for o in ops if dm.es_tramite_vehiculo(o)]
                tramite = (vehic or ops)[0]
            seleccionar_tramite(page, tramite)
            guardar_paso(page, carpeta, "01_paso_uno")
            siguiente(page, "PasoUno")

            paso_visible(page, "PasoDos", "txtPasoDos")
            ciudad, sede = elegir_ciudad_y_sede(page)
            fecha, hora = elegir_primera_fecha_y_hora(page)
            guardar_paso(page, carpeta, "02_paso_dos")
            siguiente(page, "PasoDos")

            paso_visible(page, "PasoTres", "txtPasoTres")
            hecho = rellenar_datos(page)
            png = guardar_paso(page, carpeta, "03_paso_tres")

            lugar = f"{ciudad} / {sede}" if ciudad else "Videoatención"
            dm.send_telegram(
                f"{etiqueta}🖥️ DIAN: ventana lista en tu PC — ¡corre!\n"
                f"📋 {tramite}\n📍 {lugar}\n📅 {fecha} – {hora}\n"
                f"✍️ Rellené: {', '.join(hecho) or 'nada (faltan datos en .env)'}\n\n"
                "Te falta: resolver el CAPTCHA, marcar 'Acepto el tratamiento de datos', "
                "responder '¿datos correctos?' si aparece y pulsar Siguiente"
                + (" (yo pulso 'Agendar cita')." if auto_confirmar else " → 'Agendar cita'.")
                + f"\n⏳ Dejo la ventana abierta {espera_min} min.", png)

            return esperar_usuario(page, carpeta, auto_confirmar, espera_min, etiqueta)
        except Exception as e:  # noqa: BLE001
            log.exception("Fallo en el modo asistido")
            png = guardar_paso(page, carpeta, "99_error")
            dm.send_telegram(f"{etiqueta}⚠️ DIAN asistido falló: {type(e).__name__}: {e}"[:900]
                             + f"\nEntra manualmente: {dm.URL}", png)
            # Deja la ventana un rato para que puedas seguir tú desde donde quedó
            if not headless:
                esperar_usuario(page, carpeta, False, min(espera_min, 10), etiqueta)
            return False
        finally:
            try:
                ctx.close()
                browser.close()
            except Exception:  # noqa: BLE001
                pass


def esperar_usuario(page: Page, carpeta: Path, auto_confirmar: bool,
                    espera_min: int, etiqueta: str) -> bool:
    fin = time.time() + espera_min * 60
    paso4_guardado = False
    error_avisado = ""
    while time.time() < fin:
        if page.is_closed():
            log.info("El usuario cerró la ventana.")
            return False
        try:
            if visible(page, "ModalInfoCita", "txtTituloModal"):
                png = guardar_paso(page, carpeta, "05_cita_agendada")
                info = ctrl(page, "ModalInfoCita", "txtInfoAdicional").inner_text()
                dm.send_telegram(f"{etiqueta}✅ DIAN: ¡CITA AGENDADA!\n{info}", png)
                page.wait_for_timeout(60000)
                return True
            # El portal muestra errores (p. ej. hora ya tomada) en un modal: avisar con foto.
            if visible(page, "ModalError", "btnAceptar"):
                texto = ctrl(page, "ModalError", "txtInfoAdicional").inner_text().strip() or \
                    page.locator(".contenido-modal").locator("visible=true").first.inner_text().strip()
                if texto != error_avisado:
                    error_avisado = texto
                    png = guardar_paso(page, carpeta, f"error_{datetime.now():%H%M%S}")
                    dm.send_telegram(f"{etiqueta}⚠️ DIAN mostró un error en la ventana asistida:\n"
                                     f"{texto[:500]}\nLa ventana sigue abierta para que lo corrijas.", png)
            else:
                error_avisado = ""
            if visible(page, "PasoCuatro", "txtPasoCuatro") and not paso4_guardado:
                guardar_paso(page, carpeta, "04_paso_cuatro")
                paso4_guardado = True
                if auto_confirmar and visible(page, "PasoCuatro", "btnAgendarCita"):
                    log.info("AUTO_CONFIRMAR: pulsando 'Agendar cita'")
                    ctrl(page, "PasoCuatro", "btnAgendarCita").click()
        except Exception as e:  # noqa: BLE001
            if page.is_closed():
                return False
            log.debug("esperar_usuario: %s", e)
        time.sleep(2)
    png = guardar_paso(page, carpeta, "98_tiempo_agotado") if not page.is_closed() else None
    dm.send_telegram(f"{etiqueta}⌛ DIAN: se acabó el tiempo de la ventana asistida. "
                     f"Así quedó la pantalla. Si no alcanzaste, entra manual: {dm.URL}", png)
    return False
