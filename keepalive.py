"""
keepalive.py - Mantiene despierta la app de Streamlit.

Streamlit Community Cloud (free) duerme la app tras 12 h sin trafico real.
Un GET comun NO alcanza: la pagina dormida igual responde HTTP 200 (una shell
estatica con <div id="root">), y la app recien arranca cuando el navegador
ejecuta el JavaScript y abre el WebSocket. Por eso usamos un navegador real
(Chromium headless): carga la app de verdad y, si esta dormida, clickea el
boton "Yes, get this app back up!".

Lo ejecuta la GitHub Action .github/workflows/keepalive.yml cada pocas horas.
La URL se lee de la variable de entorno STREAMLIT_URL (definida en el workflow);
si no esta, usa la URL por defecto de mas abajo.

Solo termina con error (y avisa por mail) si NO puede ni cargar la pagina.
Si la app ya estaba despierta, termina OK; si la desperto, termina OK.
"""

import os
import re
import sys

from playwright.sync_api import sync_playwright

URL = os.environ.get(
    "STREAMLIT_URL",
    "https://finanzas-personales-app.streamlit.app",
)

# Texto del boton que muestra Streamlit cuando la app esta dormida:
# "Yes, get this app back up!". Buscamos el fragmento, sin distinguir mayusculas.
WAKE_RE = re.compile("get this app back up", re.I)


def buscar_boton_despertar(page):
    """Devuelve el locator del boton de despertar si esta en la pagina, o None."""
    boton = page.get_by_role("button", name=WAKE_RE)
    if boton.count() > 0:
        return boton
    boton = page.get_by_text(WAKE_RE)
    if boton.count() > 0:
        return boton
    return None


def main() -> None:
    print(f"Visitando {URL}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # 1) Cargar la pagina (con margen: la app puede tardar en responder)
        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=90000)
        except Exception as e:
            print(f"ERROR: no se pudo cargar la URL: {e}")
            browser.close()
            sys.exit(1)

        print(f"Pagina cargada. Titulo: {page.title()!r}")

        # 2) Darle tiempo a que el JavaScript renderice (la app o la pantalla de
        #    dormido) y reintentar la busqueda del boton por si aparece tarde.
        boton = None
        for _ in range(3):            # ~6s x 3 = hasta 18s, corta apenas lo encuentra
            page.wait_for_timeout(6000)
            boton = buscar_boton_despertar(page)
            if boton is not None:
                break

        # 3) Despertar si estaba dormida; si no, ya estaba despierta
        if boton is not None:
            print("La app estaba DORMIDA -> clickeo 'get this app back up'")
            try:
                boton.first.click()
            except Exception as e:
                print(f"Aviso: no pude clickear ({e}); el browser igual genero trafico")
            page.wait_for_timeout(60000)   # le doy tiempo a arrancar
            print("WAKE: la app quedo arrancando")
        else:
            print("OK: la app ya estaba despierta")

        browser.close()


if __name__ == "__main__":
    main()
