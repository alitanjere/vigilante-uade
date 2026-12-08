"""
Vigilante de vacantes de packs UADE.

Qué hace:
  1. Entra a inscripciones.uade.edu.ar (login de Microsoft con tu mail UADE).
  2. Toca "¡INSCRIBITE!" en Packs y pasa el login de la página de packs (usuario tipo "azolotow").
  3. Elige turno y año, toca Buscar y lee la columna Vacantes.
  4. Si hay vacantes, te manda una notificación urgente al celular por ntfy.

Si AUTO_INSCRIBIR=si y aparece una vacante: toca el carrito, confirma el carrito, acepta los términos
y aprieta Finalizar (te inscribe). Manda una captura de cada paso y, si termina bien, apaga el vigilante.

Modo prueba (PRUEBA=si): una sola revisión y te manda "Prueba OK" con captura.
Modo continuo (PRUEBA=no): repite Buscar cada INTERVALO_SEG durante DURACION_MIN minutos.

No imprime datos personales en los logs (el repo es público): solo mensajes genéricos.
"""

import datetime
import os
import random
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

# ---------------- Configuración (viene de los Secrets / el workflow) ----------------
EMAIL = os.environ.get("UADE_EMAIL", "")
PASSWORD = os.environ.get("UADE_PASSWORD", "")
USUARIO = os.environ.get("UADE_USUARIO", "")
PASSWORD_PIA = os.environ.get("UADE_PASSWORD_PIA") or PASSWORD
TOPIC = os.environ.get("NTFY_TOPIC", "")
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
TURNO = os.environ.get("TURNO", "MAÑANA")
ANIO = os.environ.get("ANIO", "SEGUNDO AÑO")
URL_INICIO = os.environ.get("URL_INICIO", "https://inscripciones.uade.edu.ar/")
ORIGEN_PIA = os.environ.get("ORIGEN_PIA", "https://inscripcionespia.uade.edu.ar")
_prueba_default = "si" if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" else "no"
MANUAL = os.environ.get("PRUEBA", _prueba_default).strip().lower() == "si"
DURACION_MIN = float(os.environ.get("DURACION_MIN", "330"))
INTERVALO_SEG = int(os.environ.get("INTERVALO_SEG", "240"))
# Aviso cuando NO hay vacantes: "siempre" (cada revisión, en silencio), "hora" (~1 por hora) o "dia" (1 por día)
AVISO_SIN_VACANTES = os.environ.get("AVISO_SIN_VACANTES", "siempre").strip().lower()
AUTO_INSCRIBIR = os.environ.get("AUTO_INSCRIBIR", "no").strip().lower() == "si"
MARCA_INSCRIPTO = "inscripto.ok"  # si existe, el workflow no se relanza (ya te inscribió)
ESTADO = "estado/sesion.json"

def ahora():
    return datetime.datetime.now(ZoneInfo("America/Argentina/Buenos_Aires"))
HOSTS_MICROSOFT = ("login.microsoftonline.com", "login.live.com", "login.microsoft.com")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ETAPA = "inicio"


class Problema(Exception):
    """Error con un mensaje pensado para mandarte al celu."""


def etapa(nombre):
    global ETAPA
    ETAPA = nombre
    print(f"> {nombre}")


def sin_acentos(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s).strip().upper()


# ---------------- Notificaciones ----------------
def ntfy(titulo, mensaje, prioridad=3, tags="bell", imagen=None):
    if not TOPIC:
        print("Falta NTFY_TOPIC, no mando notificación.")
        return
    params = {"title": titulo, "priority": str(prioridad), "tags": tags}
    if imagen:
        params["message"] = mensaje
        params["filename"] = "captura.png"
        data, metodo = imagen, "PUT"
    else:
        data, metodo = mensaje.encode("utf-8"), "POST"
    url = f"{NTFY_SERVER}/{TOPIC}?" + urllib.parse.urlencode(params)
    try:
        urllib.request.urlopen(urllib.request.Request(url, data=data, method=metodo), timeout=30).read()
    except Exception as e:  # noqa: BLE001
        print("No pude mandar la notificación:", type(e).__name__)


# ---------------- Login de Microsoft ----------------
def en_microsoft(page):
    return any(h in page.url for h in HOSTS_MICROSOFT)


def visible(page, selector):
    loc = page.locator(selector)
    try:
        return loc.count() > 0 and loc.first.is_visible()
    except Exception:  # noqa: BLE001
        return False


JS_EN_PANTALLA = r"""
(sel) => {
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    if (x < 0 || y < 0 || x > innerWidth || y > innerHeight) continue;
    const arriba = document.elementFromPoint(x, y);
    if (arriba && (arriba === el || el.contains(arriba) || arriba.parentElement === el.parentElement)) {
      el.setAttribute('data-robot-activo', sel);
      return true;
    }
  }
  return false;
}
"""


def en_pantalla(page, selector):
    """True solo si el campo está realmente a la vista (Microsoft deja los otros pasos escondidos al costado)."""
    try:
        return bool(page.evaluate(JS_EN_PANTALLA, selector))
    except Exception:  # noqa: BLE001
        return False


def llenar(page, selector, valor):
    campo = page.locator(f'[data-robot-activo="{selector}"]').first
    campo.click()
    campo.fill(valor)
    if not campo.input_value():
        campo.press_sequentially(valor, delay=40)
    time.sleep(0.5)


def clic_principal(page):
    for sel in ("#idSIButton9", "[data-testid=primaryButton]", "input[type=submit]", "button[type=submit]"):
        if visible(page, sel):
            page.locator(sel).first.click()
            return True
    return False


def login_microsoft(page):
    etapa("login de Microsoft")
    for _ in range(15):
        try:
            page.wait_for_load_state("domcontentloaded", timeout=20000)
        except PWTimeout:
            pass
        time.sleep(2)
        if not en_microsoft(page):
            return
        texto = sin_acentos(page.inner_text("body")[:4000])

        if any(k in texto for k in ("CONTRASENA ES INCORRECTA", "PASSWORD IS INCORRECT", "NO EXISTE", "DOESN'T EXIST")):
            raise Problema("Microsoft dice que el mail o la contraseña están mal. Revisá los Secrets UADE_EMAIL y UADE_PASSWORD.")
        if visible(page, "input[name=otc]") or any(
            k in texto
            for k in (
                "APROBAR LA SOLICITUD", "APROBAR SOLICITUD", "APPROVE SIGN IN", "ESCRIBA EL CODIGO",
                "ENTER CODE", "VERIFICAR SU IDENTIDAD", "VERIFY YOUR IDENTITY", "MAS INFORMACION REQUERIDA",
                "MORE INFORMATION REQUIRED",
            )
        ):
            raise Problema("Microsoft pidió una verificación extra (código o aprobación). El robot no puede hacerla solo.")

        # Microsoft tiene los campos de mail y contraseña cargados a la vez: uso solo el que está a la vista
        if en_pantalla(page, "input[name=passwd]"):
            llenar(page, "input[name=passwd]", PASSWORD)
            clic_principal(page)
            continue
        if en_pantalla(page, "input[name=loginfmt]"):
            llenar(page, "input[name=loginfmt]", EMAIL)
            clic_principal(page)
            continue
        if "ELIJA UNA CUENTA" in texto or "ELEGIR UNA CUENTA" in texto or "PICK AN ACCOUNT" in texto:
            cuenta = page.get_by_text(EMAIL, exact=False)
            if cuenta.count():
                cuenta.first.click()
                continue
        # "¿Quiere mantener la sesión iniciada?" -> Sí
        if visible(page, "#KmsiCheckboxField") or "MANTENER LA SESION" in texto or "STAY SIGNED IN" in texto:
            if visible(page, "#KmsiCheckboxField"):
                page.check("#KmsiCheckboxField")
            clic_principal(page)
            continue
        # Pantalla intermedia sin campos (por ejemplo, un aviso): sigo adelante
        if not page.locator("input[name=loginfmt], input[name=passwd]").count():
            clic_principal(page)
    raise Problema("No pude terminar el login de Microsoft (la pantalla de login puede haber cambiado).")


# ---------------- Navegación ----------------
def ir_a_inscripciones(page):
    etapa("abrir inscripciones")
    page.goto(URL_INICIO, wait_until="domcontentloaded", timeout=60000)
    time.sleep(2)
    for _ in range(4):
        if en_microsoft(page):
            login_microsoft(page)
            try:
                page.wait_for_load_state("domcontentloaded", timeout=30000)
            except PWTimeout:
                pass
            time.sleep(2)
        if page.locator("a.inscribite, a.link-inscripciones").count():
            # Espero que la página termine de cargar sus scripts antes de tocar botones
            esperar(page, 2)
            return
        # Por si hay una portada con botón de "Ingresar"
        boton = page.locator("a, button, input[type=submit]").filter(
            has_text=re.compile(r"ingres|iniciar sesi|log ?in|acceder", re.I)
        )
        if boton.count():
            boton.first.click()
        time.sleep(3)
    raise Problema("No llegué a la página de inscripciones (puede haber cambiado el login).")


JS_MARCAR_PACKS = r"""
() => {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim();
  const titulo = [...document.querySelectorAll('body *')]
    .find(e => /^Packs\s+\d{4}$/i.test(norm(e.textContent)));
  if (!titulo) return 'sin-titulo';
  const links = [...document.querySelectorAll('a.inscribite, a.link-inscripciones')];
  const sig = links.find(a => titulo.compareDocumentPosition(a) & Node.DOCUMENT_POSITION_FOLLOWING);
  if (!sig) return 'sin-boton';
  sig.setAttribute('data-robot', 'packs');
  return 'ok';
}
"""


def abrir_packs(context, page):
    etapa("abrir packs")
    r = page.evaluate(JS_MARCAR_PACKS)
    if r != "ok":
        raise Problema("No encontré el botón ¡INSCRIBITE! de Packs. ¿Puede ser que ya haya cerrado la inscripción a packs?")
    try:
        with context.expect_page(timeout=20000) as nueva:
            page.click("a[data-robot=packs]")
        pia = nueva.value
    except PWTimeout:
        pia = page  # se abrió en la misma pestaña
    # La pestaña nueva arranca en blanco y recién después UADE la manda a la página de packs: espero a que llegue
    try:
        pia.wait_for_url(re.compile(r"inscripcionespia", re.I), timeout=60000)
    except PWTimeout:
        pass
    try:
        pia.wait_for_selector("select", timeout=60000)
    except PWTimeout:
        destino = urllib.parse.urlparse(pia.url)
        raise Problema(f"La página de packs no terminó de cargar (quedó en {destino.netloc or 'blanco'}). Reintento solo.")
    esperar(pia, 1)
    return pia


JS_BUSCAR_SELECT = r"""
(objetivo) => {
  const norm = s => (s || '').normalize('NFKD').replace(/[̀-ͯ]/g, '')
                     .replace(/\s+/g, ' ').trim().toUpperCase();
  for (const s of document.querySelectorAll('select')) {
    const op = [...s.options].find(o => norm(o.text) === norm(objetivo));
    if (op) {
      if (!s.id) s.id = 'robot-' + Math.random().toString(36).slice(2);
      return { sel: '#' + CSS.escape(s.id), value: op.value, ya: s.value === op.value };
    }
  }
  return null;
}
"""

JS_MARCAR_BUSCAR = r"""
() => {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim().toUpperCase();
  const b = [...document.querySelectorAll('a, input[type=submit], input[type=button], button')]
    .find(e => norm(e.value || e.textContent) === 'BUSCAR');
  if (!b) return false;
  b.setAttribute('data-robot', 'buscar');
  return true;
}
"""

JS_LEER_VACANTES = r"""
() => {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim().toUpperCase();
  const header = [...document.querySelectorAll('th, td')].find(c => norm(c.textContent) === 'VACANTES');
  if (!header) return null;
  const filaHeader = header.parentElement;
  const cols = [...filaHeader.children].map(c => norm(c.textContent));
  const idx = (n) => cols.indexOf(n);
  const iVac = cols.indexOf('VACANTES');
  const tabla = header.closest('table');
  return [...tabla.querySelectorAll('tr')]
    .filter(tr => tr !== filaHeader && tr.children.length > iVac)
    .map((tr, n) => {
      const c = i => (i >= 0 && tr.children[i]) ? tr.children[i].textContent.replace(/\s+/g, ' ').trim() : '';
      tr.setAttribute('data-robot-fila', String(n));
      const carrito = tr.querySelector('input[id*="btnCarrito"], input[name$="$btnCarrito"], input[title*="Carrito" i], a[title*="Carrito" i]');
      return {
        fila: n,
        carrito: !!carrito,
        pack: c(idx('PACK')),
        descripcion: c(idx('DESCRIPCIÓN')) || c(idx('DESCRIPCION')),
        turno: c(idx('TURNO')),
        anio: c(idx('AÑO ACADÉMICO')) || c(idx('AÑO ACADEMICO')),
        sede: c(idx('SEDE')),
        vacantes: parseInt(c(iVac).replace(/\D/g, ''), 10) || 0,
      };
    });
}
"""


def esperar(page, extra=1.5):
    try:
        page.wait_for_load_state("networkidle", timeout=30000)
    except PWTimeout:
        pass
    time.sleep(extra)


def elegir(pia, texto):
    info = pia.evaluate(JS_BUSCAR_SELECT, texto)
    if not info:
        raise Problema(f'No encontré la opción "{texto}" en los desplegables. Revisá TURNO / ANIO en el workflow.')
    if not info["ya"]:
        pia.select_option(info["sel"], value=info["value"])
        esperar(pia)


def buscar_vacantes(pia):
    etapa("buscar pack")
    texto = sin_acentos(pia.inner_text("body")[:3000])
    sin_desplegables = pia.locator("select").count() == 0
    if sin_desplegables and ("401" in texto or "UNAUTHORIZED" in texto or "NO AUTORIZADO" in texto):
        raise Problema("No pasó el login de la página de packs. Revisá el Secret UADE_USUARIO (y UADE_PASSWORD_PIA si es otra contraseña).")
    elegir(pia, TURNO)
    elegir(pia, ANIO)
    if not pia.evaluate(JS_MARCAR_BUSCAR):
        raise Problema('No encontré el botón "Buscar" en la página de packs.')
    pia.click("[data-robot=buscar]")
    esperar(pia, 2.5)
    etapa("leer vacantes")
    filas = pia.evaluate(JS_LEER_VACANTES)
    if filas is None:
        raise Problema("Toqué Buscar pero no apareció la tabla de packs.")
    return filas


# ---------------- Inscripción automática ----------------
JS_ACEPTAR_TERMINOS = r"""
() => {
  const norm = s => (s || '').normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toUpperCase();
  let n = 0;
  for (const c of document.querySelectorAll('input[type=checkbox]')) {
    const zona = norm((c.id || '') + ' ' + (c.name || '') + ' ' + (c.closest('label, td, div, span, p')?.textContent || ''));
    if (/TERMINO|ACEPTO|CONOCIMIENTO/.test(zona) && !/BORRAR|ELIMINAR/.test(zona) && !c.checked) {
      c.click();
      n++;
    }
  }
  return n;
}
"""

TEXTO_EXITO = re.compile(r"(INSCRIPCION|INSCRIPTO).{0,40}(REALIZ|FINALIZ|REGISTR|COMPLET|CONFIRM|EXITO)|EXITOSA|CORRECTAMENTE", re.I)


def aceptar_cartelitos(pia):
    """Acepta los carteles propios de la página (condiciones del pack, '¿Desea continuar?')."""
    botones = pia.locator(
        ".ui-dialog:visible button, [role=dialog]:visible button, .modal.in button, .modal.show button"
    ).filter(has_text=re.compile(r"^\s*(aceptar|confirmar|continuar|s[ií])\s*$", re.I))
    try:
        if botones.count():
            botones.first.click(timeout=3000)
            esperar(pia, 1.5)
    except Exception:  # noqa: BLE001
        pass


def foto(pia):
    try:
        return pia.screenshot(full_page=True)
    except Exception:  # noqa: BLE001
        return None


def visible_primero(pia, selector):
    loc = pia.locator(selector)
    for i in range(min(loc.count(), 5)):
        try:
            if loc.nth(i).is_visible():
                return loc.nth(i)
        except Exception:  # noqa: BLE001
            pass
    return None


def inscribir(pia, fila):
    """Carrito -> Confirmar carrito -> términos -> Finalizar. Devuelve el texto final de la página."""
    pia.on("dialog", lambda d: d.accept())  # los confirm()/alert() de la página se aceptan

    etapa("inscribir: agregar al carrito")
    carrito = pia.locator(
        f'tr[data-robot-fila="{fila["fila"]}"] input[id*="btnCarrito"], '
        f'tr[data-robot-fila="{fila["fila"]}"] input[name$="$btnCarrito"], '
        f'tr[data-robot-fila="{fila["fila"]}"] input[title*="Carrito" i]'
    ).first
    if not carrito.count():
        raise Problema("Hay vacante pero la fila del pack no tiene el botón del carrito.")
    carrito.click()
    esperar(pia, 2)
    aceptar_cartelitos(pia)

    etapa("inscribir: confirmar carrito")
    confirmar = None
    for _ in range(15):
        confirmar = visible_primero(pia, 'input[name$="btnConfirmarCarrito"], input[value="Confirmar Carrito" i], a:has-text("Confirmar Carrito"), button:has-text("Confirmar Carrito")')
        if confirmar:
            break
        aceptar_cartelitos(pia)
        time.sleep(2)
    if not confirmar:
        raise Problema("Agregué el pack al carrito pero no apareció el botón \"Confirmar Carrito\".")
    confirmar.click()
    esperar(pia, 3)

    # Puede haber una pantalla de términos con "Continuar" y después la de Finalizar
    apreto_finalizar = False
    for _ in range(8):
        aceptar_cartelitos(pia)
        texto = sin_acentos(pia.inner_text("body")[:6000])
        if apreto_finalizar and (TEXTO_EXITO.search(texto) or not visible_primero(pia, 'input[name$="btnFinalizar"]')):
            return pia.inner_text("body")[:1500]
        marcados = pia.evaluate(JS_ACEPTAR_TERMINOS)
        if marcados:
            time.sleep(1)
        finalizar = visible_primero(pia, 'input[name$="btnFinalizar"], input[value="Finalizar" i], button:has-text("Finalizar"), a:has-text("Finalizar")')
        if finalizar and not apreto_finalizar:
            etapa("inscribir: finalizar")
            ntfy("UADE: llegué a la pantalla final", "Carrito confirmado y términos aceptados. Aprieto Finalizar ahora.", 4, "hourglass_flowing_sand", imagen=foto(pia))
            finalizar.click()
            apreto_finalizar = True
            esperar(pia, 4)
            continue
        if finalizar and apreto_finalizar:
            raise Problema("Apreté Finalizar pero la página sigue pidiendo Finalizar (puede que falte algo).")
        continuar = visible_primero(pia, 'input[value="Continuar" i], button:has-text("Continuar"), a:has-text("Continuar")')
        if continuar:
            etapa("inscribir: continuar")
            continuar.click()
            esperar(pia, 3)
            continue
        if apreto_finalizar:
            return pia.inner_text("body")[:1500]
        raise Problema("Confirmé el carrito pero no encontré cómo seguir (ni Continuar ni Finalizar).")
    raise Problema("El recorrido de inscripción tuvo más pasos de los esperados.")


# ---------------- Programa principal ----------------
def avisar(filas, pia):
    total = sum(f["vacantes"] for f in filas)
    hora = ahora()
    print(f"[{hora:%H:%M}] Packs encontrados: {len(filas)} - vacantes totales: {total}")
    if total > 0:
        detalle = "\n".join(
            f"Pack {f['pack']} ({f['turno']}, {f['anio']}, {f['sede']}): {f['vacantes']} vacante(s)"
            for f in filas if f["vacantes"] > 0
        )
        if AUTO_INSCRIBIR:
            ntfy("¡HAY VACANTE EN UADE!", detalle + "\nEstoy intentando inscribirte solo. Por las dudas entrá vos también.", 5, "rotating_light")
        else:
            ntfy("¡HAY VACANTE EN UADE!", detalle + "\nEntrá YA a inscripciones y agregalo al carrito.", 5, "rotating_light")
    elif MANUAL:
        captura = pia.screenshot(full_page=True)
        ntfy("Prueba OK: el robot funciona",
             f"Entró bien y leyó la tabla. Vacantes ahora: {total}.",
             3, "white_check_mark", imagen=captura)
    elif (
        AVISO_SIN_VACANTES == "siempre"
        or (AVISO_SIN_VACANTES == "hora" and hora.minute < 5)
        or (AVISO_SIN_VACANTES == "dia" and hora.hour == 10 and hora.minute < 5)
    ):
        resumen = "\n".join(f"Pack {f['pack']} ({f['turno']}, {f['anio']}): {f['vacantes']} vacantes" for f in filas)
        # Prioridad 1 = llega en silencio (sin sonido ni vibración)
        ntfy(f"Sin vacantes · {hora:%H:%M}", resumen + f"\nSigo revisando cada ~{max(1, round(INTERVALO_SEG / 60))} min.", 1, "hourglass")
    return total


def main():
    faltan = [n for n, v in (("UADE_EMAIL", EMAIL), ("UADE_PASSWORD", PASSWORD), ("UADE_USUARIO", USUARIO), ("NTFY_TOPIC", TOPIC)) if not v]
    if faltan:
        print("Faltan Secrets:", ", ".join(faltan))
        sys.exit(1)

    os.makedirs("estado", exist_ok=True)
    inicio = time.time()
    pia = None
    pagina_actual = None
    login_ok = False
    ultimo_aviso_error = 0.0
    errores_seguidos = 0
    intento_fallido = False
    inscripto = False

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            storage_state=ESTADO if os.path.exists(ESTADO) else None,
            http_credentials={"username": USUARIO, "password": PASSWORD_PIA, "origin": ORIGEN_PIA},
            locale="es-AR",
            timezone_id="America/Argentina/Buenos_Aires",
            user_agent=UA,
            viewport={"width": 1366, "height": 900},
        )
        context.set_default_timeout(30000)
        try:
            while True:
                try:
                    if pia is None or pia.is_closed():
                        page = context.new_page()
                        pagina_actual = page
                        ir_a_inscripciones(page)
                        login_ok = True
                        try:
                            context.storage_state(path=ESTADO)
                        except Exception:  # noqa: BLE001
                            pass
                        pia = abrir_packs(context, page)
                    pagina_actual = pia
                    filas = buscar_vacantes(pia)
                    total = avisar(filas, pia)
                    errores_seguidos = 0
                    if total > 0 and AUTO_INSCRIBIR and not intento_fallido:
                        fila = next(f for f in filas if f["vacantes"] > 0)
                        try:
                            final = inscribir(pia, fila)
                        except Exception as e:  # noqa: BLE001
                            intento_fallido = True  # en esta vuelta no reintento: no quiero duplicar nada
                            motivo = str(e) if isinstance(e, Problema) else f"Error en la etapa '{ETAPA}' ({type(e).__name__})."
                            ntfy("⚠️ NO PUDE TERMINAR LA INSCRIPCIÓN",
                                 motivo + "\nEntrá YA a inscripciones y terminala vos (el pack puede haber quedado en el carrito).",
                                 5, "rotating_light", imagen=foto(pia))
                            e.ya_avisado = True
                            raise
                        inscripto = True
                        with open(MARCA_INSCRIPTO, "w") as fh:
                            fh.write(ahora().isoformat())
                        ntfy("✅ TE INSCRIBÍ EN EL PACK",
                             f"Pack {fila['pack']} ({fila['turno']}, {fila['anio']}, {fila['sede']}).\n"
                             "Lo que mostró la página al final:\n" + re.sub(r"\s+", " ", final)[:600] +
                             "\nRevisalo en WebCampus / MiUADE (Mi Semana). Apago el vigilante.",
                             5, "tada", imagen=foto(pia))
                        break
                except Exception as e:  # noqa: BLE001
                    errores_seguidos += 1
                    msg = str(e) if isinstance(e, Problema) else f"Error inesperado en la etapa '{ETAPA}' ({type(e).__name__})."
                    print("PROBLEMA:", msg)
                    # Avisa como mucho una vez por hora (en prueba, siempre)
                    if getattr(e, "ya_avisado", False):
                        pass
                    elif MANUAL or time.time() - ultimo_aviso_error > 3600:
                        ultimo_aviso_error = time.time()
                        captura = None
                        try:
                            if pagina_actual is not None and not pagina_actual.is_closed():
                                captura = pagina_actual.screenshot(full_page=True)
                        except Exception:  # noqa: BLE001
                            pass
                        extra = "" if MANUAL else "\nVoy a reintentar solo."
                        ntfy("UADE: el robot tuvo un problema", msg + extra, 4, "warning", imagen=captura)
                    if MANUAL:
                        sys.exit(1)
                    # Empiezo de cero en la próxima vuelta (nuevo login)
                    for pg in list(context.pages):
                        try:
                            pg.close()
                        except Exception:  # noqa: BLE001
                            pass
                    pia = None
                    pagina_actual = None

                if MANUAL or inscripto:
                    break
                if time.time() - inicio > DURACION_MIN * 60:
                    print("Terminé este turno de vigilancia; el workflow me vuelve a lanzar.")
                    break
                espera = INTERVALO_SEG if errores_seguidos == 0 else min(INTERVALO_SEG * 2, 600)
                time.sleep(espera + random.randint(0, 20))
        finally:
            if login_ok:
                try:
                    context.storage_state(path=ESTADO)
                except Exception:  # noqa: BLE001
                    pass
            browser.close()


if __name__ == "__main__":
    main()
