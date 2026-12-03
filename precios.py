#!/usr/bin/env python3
"""Actualiza los precios de la cartera.

Lee activos.json y, para cada activo, prueba sus fuentes en orden hasta que
una funciona. Escribe estos ficheros:

- precios.json: último precio de cada activo, con el mismo formato que el
  panel de Claude (id, nombre, tipo, precio, divisa, fecha, fuente).
- graficos.json: precio de cada día del último año de cada activo, en
  {"series": {id: [[fecha, precio], ...]}}. Yahoo Finance para fondos, ETC,
  acciones y divisas; CoinGecko en euros para las criptomonedas. Se descarga
  una vez al día y nunca borra días ya guardados.
- msci.json: cierres del iShares Core MSCI World (EUNL, Xetra) y su caída
  desde el cierre más alto de 52 semanas, para el aviso de recompra.
- vigilancia.json: para cada valor de vigilancia_lista.json, los datos de la
  regla de compra en caída del tramo a corto plazo (caída desde el máximo de
  52 semanas, giro, mínimo de 10 sesiones, stop orientativo y media de 200).
- historial.json: el último precio de cada día de cada activo (15 días).
- cambios.json: variación de cada activo, en 24 horas para las criptomonedas
  (CoinGecko) y frente al último precio del día anterior para el resto.
- estado.json: de dónde salió cada precio, a qué hora y qué falló.

Si todas las fuentes de un activo fallan, conserva su precio anterior.
Nunca sustituye un precio por otro más antiguo.
"""

import hashlib
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

BASE = Path(__file__).resolve().parent
MADRID = ZoneInfo("Europe/Madrid")
BERLIN = ZoneInfo("Europe/Berlin")
TIMEOUT = 25
CABECERAS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept-Language": "en-GB,en;q=0.9",
}
NIVELES_CAIDA = (0.03, 0.05, 0.10, 0.20)


# ---------------------------------------------------------------- utilidades

def ahora():
    return datetime.now(MADRID).replace(microsecond=0)


def leer_json(nombre, defecto):
    ruta = BASE / nombre
    if ruta.exists():
        try:
            return json.loads(ruta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return defecto


def escribir_json(nombre, datos):
    texto = json.dumps(datos, ensure_ascii=False, indent=2) + "\n"
    (BASE / nombre).write_text(texto, encoding="utf-8")


def redondear(valor):
    valor = float(valor)
    return round(valor, 2) if abs(valor) >= 100 else round(valor, 4)


def a_epoch(valor):
    """Segundos desde 1970 a partir de un número, un datetime o un Timestamp de pandas."""
    if valor is None or valor == "":
        return None
    if hasattr(valor, "timestamp"):
        return int(valor.timestamp())
    return int(float(valor))


def hora_desde_epoch(segundos):
    segundos = a_epoch(segundos)
    if not segundos:
        return None
    instante = datetime.fromtimestamp(segundos, tz=timezone.utc)
    return instante.astimezone(MADRID).replace(microsecond=0).isoformat()


def get(url, **kwargs):
    kwargs.setdefault("headers", CABECERAS)
    kwargs.setdefault("timeout", TIMEOUT)
    ultimo_error = None
    for intento in range(2):
        try:
            respuesta = requests.get(url, **kwargs)
            if respuesta.status_code == 429 and intento == 0:
                time.sleep(8)
                continue
            respuesta.raise_for_status()
            return respuesta
        except requests.RequestException as error:
            ultimo_error = error
            time.sleep(3)
    raise ultimo_error


# ---------------------------------------------------------------- Yahoo Finance

_yf = None


def yf():
    global _yf
    if _yf is None:
        import yfinance

        _yf = yfinance
    return _yf


def historial_yahoo(simbolo, periodo="10d"):
    ticker = yf().Ticker(simbolo)
    tabla = ticker.history(
        period=periodo, interval="1d", auto_adjust=False, actions=False,
        raise_errors=True,
    )
    if tabla is None or tabla.empty:
        raise ValueError(f"Yahoo no tiene datos de {simbolo}")
    tabla = tabla.dropna(subset=["Close"])
    if tabla.empty:
        raise ValueError(f"Yahoo no tiene cierres de {simbolo}")
    try:
        meta = ticker.history_metadata or {}
    except Exception:  # noqa: BLE001 - los metadatos son opcionales
        meta = {}
    return tabla, meta


def precio_yahoo(simbolo):
    tabla, meta = historial_yahoo(simbolo)
    precio = meta.get("regularMarketPrice") or float(tabla["Close"].iloc[-1])
    hora_epoch = a_epoch(meta.get("regularMarketTime"))
    if hora_epoch:
        zona = ZoneInfo(meta.get("exchangeTimezoneName") or "UTC")
        fecha = datetime.fromtimestamp(hora_epoch, tz=zona).date().isoformat()
    else:
        fecha = tabla.index[-1].date().isoformat()
    return {
        "precio": float(precio),
        "fecha": fecha,
        "moneda": (meta.get("currency") or "").upper() or None,
        "hora": hora_desde_epoch(hora_epoch),
        "simbolo": simbolo,
        "fuente": "Yahoo Finance",
    }


def simbolos_por_isin(isin, sufijos=None):
    busqueda = yf().Search(isin, max_results=10, news_count=0, lists_count=0)
    simbolos = [c.get("symbol") for c in (busqueda.quotes or []) if c.get("symbol")]
    if not simbolos:
        raise ValueError(f"Yahoo no encuentra el ISIN {isin}")
    if sufijos:
        def orden(simbolo):
            for i, sufijo in enumerate(sufijos):
                if simbolo.endswith(sufijo):
                    return i
            return len(sufijos)

        simbolos.sort(key=orden)
    return simbolos


def precio_yahoo_isin(isin, divisa, sufijos=None):
    errores = []
    for simbolo in simbolos_por_isin(isin, sufijos)[:5]:
        try:
            resultado = precio_yahoo(simbolo)
        except Exception as error:  # noqa: BLE001
            errores.append(f"{simbolo}: {error}")
            continue
        if resultado["moneda"] != divisa:
            errores.append(f"{simbolo}: cotiza en {resultado['moneda'] or 'moneda desconocida'}")
            continue
        return resultado
    raise ValueError("; ".join(errores) or f"sin cotización en {divisa}")


# ---------------------------------------------------------------- FT Markets

def precio_ft_fondo(simbolo):
    url = "https://markets.ft.com/data/funds/tearsheet/summary"
    html = get(url, params={"s": simbolo}).text
    encontrado = re.search(
        r"Price \(([A-Z]{3})\)\s*</span>\s*<span[^>]*mod-ui-data-list__value[^>]*>"
        r"\s*([0-9][0-9.,]*)",
        html,
    )
    if not encontrado:
        titulo = re.search(r"<title>(.*?)</title>", html, re.S)
        pista = re.search(r".{0,80}Price \(.{0,80}", html, re.S)
        raise ValueError(
            "FT: no encuentro el precio en la página "
            f"(título: {titulo.group(1).strip()[:100] if titulo else '?'}; "
            f"texto: {re.sub(r'<[^>]+>', ' ', pista.group(0))[:160] if pista else 'sin Price'})"
        )
    fecha = None
    cuando = re.search(r"[Aa]s of\s+([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d{4})", html)
    if cuando:
        texto = f"{cuando.group(1)} {cuando.group(2)} {cuando.group(3)}"
        fecha = datetime.strptime(texto, "%b %d %Y").date().isoformat()
    if not fecha:
        raise ValueError("FT: no encuentro la fecha del valor liquidativo")
    return {
        "precio": float(encontrado.group(2).replace(",", "")),
        "fecha": fecha,
        "moneda": encontrado.group(1),
        "hora": None,
        "simbolo": simbolo,
        "fuente": "FT Markets",
    }


# ---------------------------------------------------------------- cripto y divisas

def precios_coingecko(ids):
    respuesta = get(
        "https://api.coingecko.com/api/v3/simple/price",
        params={
            "ids": ",".join(ids),
            "vs_currencies": "eur",
            "include_last_updated_at": "true",
            "include_24hr_change": "true",
        },
    )
    return respuesta.json()


def precio_coingecko(id_moneda, cache):
    datos = cache.get(id_moneda) or {}
    if "eur" not in datos:
        raise ValueError(f"CoinGecko no devolvió {id_moneda}")
    hora = hora_desde_epoch(datos.get("last_updated_at"))
    cambio = datos.get("eur_24h_change")
    return {
        "precio": float(datos["eur"]),
        "fecha": (hora or ahora().isoformat())[:10],
        "moneda": "EUR",
        "hora": hora,
        "simbolo": id_moneda,
        "fuente": "CoinGecko",
        "cambio_24h": round(float(cambio) / 100, 4) if cambio is not None else None,
    }


def precio_kraken(par):
    datos = get("https://api.kraken.com/0/public/Ticker", params={"pair": par}).json()
    if datos.get("error"):
        raise ValueError(f"Kraken: {datos['error']}")
    ticker = next(iter(datos["result"].values()))
    momento = ahora()
    return {
        "precio": float(ticker["c"][0]),
        "fecha": momento.date().isoformat(),
        "moneda": "EUR",
        "hora": momento.isoformat(),
        "simbolo": par,
        "fuente": "Kraken",
    }


def precio_frankfurter(de, a):
    errores = []
    for url in ("https://api.frankfurter.dev/v1/latest", "https://api.frankfurter.app/latest"):
        try:
            datos = get(url, params={"base": de, "symbols": a}).json()
            return {
                "precio": float(datos["rates"][a]),
                "fecha": datos["date"],
                "moneda": a,
                "hora": None,
                "simbolo": f"{de}{a}",
                "fuente": "BCE (Frankfurter)",
            }
        except Exception as error:  # noqa: BLE001
            errores.append(f"{url}: {error}")
    raise ValueError("; ".join(errores))


# ---------------------------------------------------------------- un activo

def obtener(fuente, activo, cache_coingecko):
    tipo = fuente["tipo"]
    if tipo == "yahoo":
        return precio_yahoo(fuente["s"])
    if tipo == "yahoo_isin":
        return precio_yahoo_isin(fuente["isin"], activo["divisa"], fuente.get("sufijos"))
    if tipo == "ft_fondo":
        return precio_ft_fondo(fuente["s"])
    if tipo == "coingecko":
        return precio_coingecko(fuente["id"], cache_coingecko)
    if tipo == "kraken":
        return precio_kraken(fuente["par"])
    if tipo == "frankfurter":
        return precio_frankfurter(fuente["de"], fuente["a"])
    raise ValueError(f"tipo de fuente desconocido: {tipo}")


def validar(resultado, activo):
    if not resultado["precio"] or resultado["precio"] <= 0:
        raise ValueError("precio no válido")
    if resultado.get("moneda") and resultado["moneda"] != activo["divisa"]:
        raise ValueError(f"moneda {resultado['moneda']}, esperaba {activo['divisa']}")
    date.fromisoformat(resultado["fecha"])


def cambio_sospechoso(candidato, previo):
    """Un salto de más del 50 % frente a un precio reciente suele ser un error de
    fuente (otra moneda, otro valor con el mismo ISIN), no un movimiento real."""
    if not previo or not previo.get("precio") or not previo.get("fecha"):
        return False
    antiguedad = date.fromisoformat(candidato["fecha"]) - date.fromisoformat(previo["fecha"])
    if antiguedad > timedelta(days=30):
        return False
    return abs(candidato["precio"] / float(previo["precio"]) - 1) > 0.5


def actualizar_activos(activos, anteriores, estado):
    ids_coingecko = [
        f["id"] for a in activos for f in a["fuentes"] if f["tipo"] == "coingecko"
    ]
    cache = {}
    if ids_coingecko:
        try:
            cache = precios_coingecko(ids_coingecko)
        except Exception as error:  # noqa: BLE001
            estado["errores"].append(f"CoinGecko: {error}")

    filas = []
    for activo in activos:
        previo = anteriores.get(activo["id"])
        fallos = []
        resultado = None
        for fuente in activo["fuentes"]:
            try:
                candidato = obtener(fuente, activo, cache)
                validar(candidato, activo)
            except Exception as error:  # noqa: BLE001
                fallos.append(f"{fuente['tipo']}: {str(error)[:300]}")
                continue
            if previo and previo.get("fecha") and candidato["fecha"] < previo["fecha"]:
                fallos.append(
                    f"{fuente['tipo']}: dato del {candidato['fecha']}, más antiguo que el guardado"
                )
                continue
            if cambio_sospechoso(candidato, previo):
                fallos.append(
                    f"{fuente['tipo']}: {candidato['precio']} cambia más de un 50 % "
                    f"frente al guardado ({previo['precio']}); lo descarto"
                )
                continue
            resultado = candidato
            break

        info = {"fallos": fallos}
        if resultado:
            fila = {
                "id": activo["id"],
                "nombre": activo["nombre"],
                "tipo": activo["tipo"],
                "precio": redondear(resultado["precio"]),
                "divisa": activo["divisa"],
                "fecha": resultado["fecha"],
                "fuente": resultado["fuente"],
            }
            info.update(
                ok=True,
                fuente=resultado["fuente"],
                simbolo=resultado.get("simbolo"),
                hora=resultado.get("hora"),
            )
            if resultado.get("cambio_24h") is not None:
                info["cambio_24h"] = resultado["cambio_24h"]
            if previo and previo.get("precio"):
                cambio = fila["precio"] / float(previo["precio"]) - 1
                info["cambio_vs_anterior"] = round(cambio, 4)
                if abs(cambio) > 0.25:
                    info["aviso"] = f"cambia un {cambio:+.0%} frente al precio anterior: revisar"
        else:
            fila = previo
            info.update(ok=False, conservado=bool(previo))
            estado["errores"].append(f"{activo['id']}: sin precio nuevo")
        estado["activos"][activo["id"]] = info
        if fila:
            filas.append(fila)
        time.sleep(1)
    return filas


# ---------------------------------------------------------------- MSCI World

def historial_stooq(simbolo):
    import io

    import pandas as pd

    texto = get("https://stooq.com/q/d/l/", params={"s": simbolo, "i": "d"}).text
    tabla = pd.read_csv(io.StringIO(texto))
    if "Close" not in tabla.columns or tabla.empty:
        raise ValueError(f"Stooq no tiene datos de {simbolo}")
    tabla["Date"] = pd.to_datetime(tabla["Date"])
    return tabla.set_index("Date")[["Close"]].dropna()


def cierres_msci():
    try:
        tabla, _ = historial_yahoo("EUNL.DE", periodo="13mo")
        serie = tabla["Close"]
        fechas = [indice.date() for indice in tabla.index]
        return list(zip(fechas, serie.astype(float))), "Yahoo Finance (EUNL.DE)"
    except Exception as error_yahoo:  # noqa: BLE001
        try:
            tabla = historial_stooq("eunl.de")
            fechas = [indice.date() for indice in tabla.index]
            return list(zip(fechas, tabla["Close"].astype(float))), "Stooq (eunl.de)"
        except Exception as error_stooq:  # noqa: BLE001
            raise ValueError(f"Yahoo: {error_yahoo}; Stooq: {error_stooq}") from None


def maximo_52_semanas(cierres, hasta):
    ventana = [(f, c) for f, c in cierres if hasta - timedelta(days=365) < f <= hasta]
    return max(ventana, key=lambda par: par[1])


def datos_msci():
    cierres, fuente = cierres_msci()
    cierres.sort()
    momento = datetime.now(BERLIN)
    en_curso = None
    if cierres and cierres[-1][0] == momento.date() and (momento.hour, momento.minute) < (17, 40):
        en_curso = cierres.pop()
    if len(cierres) < 2:
        raise ValueError("faltan cierres del MSCI World")
    (f_hoy, c_hoy), (f_ayer, c_ayer) = cierres[-1], cierres[-2]
    f_max, c_max = maximo_52_semanas(cierres, f_hoy)
    f_max_ayer, c_max_ayer = maximo_52_semanas(cierres, f_ayer)
    caida_hoy = 1 - c_hoy / c_max
    caida_ayer = 1 - c_ayer / c_max_ayer
    cruzados = [n for n in NIVELES_CAIDA if caida_hoy >= n > caida_ayer]
    datos = {
        "nombre": "iShares Core MSCI World UCITS ETF (Xetra)",
        "isin": "IE00B4L5Y983",
        "ticker": "EUNL",
        "fuente": fuente,
        "fecha": f_hoy.isoformat(),
        "cierre": round(c_hoy, 4),
        "fecha_anterior": f_ayer.isoformat(),
        "cierre_anterior": round(c_ayer, 4),
        "max_52s": round(c_max, 4),
        "fecha_max_52s": f_max.isoformat(),
        "caida_hoy": round(caida_hoy, 4),
        "caida_ayer": round(caida_ayer, 4),
        "nivel_cruzado": max(cruzados) if cruzados else None,
        "nota": (
            "Caídas medidas con cierres diarios frente al cierre más alto de las 52 "
            "semanas anteriores. 'caida_hoy' usa el último cierre completo y "
            "'caida_ayer' el anterior."
        ),
    }
    if en_curso:
        datos["en_curso"] = {
            "fecha": en_curso[0].isoformat(),
            "precio": round(en_curso[1], 4),
            "caida": round(1 - en_curso[1] / max(c_max, en_curso[1]), 4),
        }
    return datos


# ---------------------------------------------------------------- lista de vigilancia

CAIDA_MINIMA = 0.20

REGLA_ENTRADA = (
    "Compra en caída: entrada solo si el último cierre está al menos un 20 % por debajo "
    "del cierre más alto del último año y es más alto que los cierres de las 3 sesiones "
    "anteriores (ha dejado de caer). Stop orientativo: el mínimo de las últimas 10 "
    "sesiones, pero nunca más de un 8 % por debajo del cierre. La media de 200 sesiones "
    "es solo una referencia de hasta dónde suele llegar un rebote. El crecimiento del "
    "negocio, la valoración y la fecha de resultados se comprueban aparte."
)

# Hora local a partir de la cual el cierre del día ya es definitivo, por si
# Yahoo no da el horario de la sesión.
CIERRE_LOCAL = {
    "America/New_York": (16, 15),
    "Europe/Madrid": (17, 50),
    "Europe/Berlin": (17, 50),
    "Europe/London": (16, 45),
}


def sesion_terminada(fecha_barra, meta):
    """True si la barra diaria de fecha_barra es de una sesión ya cerrada."""
    zona = ZoneInfo(meta.get("exchangeTimezoneName") or "UTC")
    momento = datetime.now(zona)
    if fecha_barra < momento.date():
        return True
    if fecha_barra > momento.date():
        return False
    periodo = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    try:
        fin = a_epoch(periodo.get("end"))
    except (TypeError, ValueError):
        fin = None
    if fin:
        fin_sesion = datetime.fromtimestamp(fin, tz=zona)
        if fin_sesion.date() == fecha_barra:
            return momento >= fin_sesion + timedelta(minutes=15)
    hora, minuto = CIERRE_LOCAL.get(str(zona), (18, 0))
    return (momento.hour, momento.minute) >= (hora, minuto)


def analisis_tecnico(valor):
    tabla, meta = historial_yahoo(valor["simbolo"], periodo="14mo")
    moneda = meta.get("currency") or None  # "GBp" = peniques: se conserva tal cual
    if valor.get("divisa") and moneda and moneda.upper() != valor["divisa"].upper():
        raise ValueError(f"cotiza en {moneda}, esperaba {valor['divisa']}")
    fechas = [indice.date() for indice in tabla.index]
    cierres = [float(c) for c in tabla["Close"]]
    minimos = [float(m) for m in tabla["Low"].fillna(tabla["Close"])]

    en_curso = None
    if fechas and not sesion_terminada(fechas[-1], meta):
        en_curso = {"fecha": fechas[-1].isoformat(), "precio": redondear(cierres[-1])}
        fechas, cierres, minimos = fechas[:-1], cierres[:-1], minimos[:-1]
    if len(cierres) < 200:
        raise ValueError(f"solo hay {len(cierres)} sesiones y hacen falta 200")

    cierre = cierres[-1]
    media_200 = sum(cierres[-200:]) / 200
    max_3_previo = max(cierres[-4:-1])
    min_10 = min(minimos[-10:])
    stop = max(min_10, cierre * 0.92)
    desde = fechas[-1] - timedelta(days=365)
    f_max, c_max = max(
        ((f, c) for f, c in zip(fechas, cierres) if f > desde), key=lambda par: par[1]
    )
    caida = 1 - cierre / c_max
    en_caida = caida >= CAIDA_MINIMA
    giro = cierre > max_3_previo

    datos = {
        "id": valor["id"],
        "nombre": valor["nombre"],
        "simbolo": valor["simbolo"],
        "mercado": valor.get("mercado"),
        "divisa": moneda or valor.get("divisa"),
        "fecha": fechas[-1].isoformat(),
        "cierre": redondear(cierre),
        "cambio_1d": round(cierre / cierres[-2] - 1, 4),
        "cambio_5d": round(cierre / cierres[-6] - 1, 4),
        "cambio_20d": round(cierre / cierres[-21] - 1, 4),
        "max_52s": redondear(c_max),
        "fecha_max_52s": f_max.isoformat(),
        "caida_desde_max_52s": round(caida, 4),
        "en_caida": en_caida,
        "max_3_previo": redondear(max_3_previo),
        "giro": giro,
        "senal_entrada": en_caida and giro,
        "rebote_desde_minimo_20": round(cierre / min(cierres[-20:]) - 1, 4),
        "min_10": redondear(min_10),
        "stop_orientativo": redondear(stop),
        "distancia_stop": round(stop / cierre - 1, 4),
        "media_200": redondear(media_200),
        "distancia_media_200": round(cierre / media_200 - 1, 4),
        "fuente": f"Yahoo Finance ({valor['simbolo']})",
    }
    if en_curso:
        datos["en_curso"] = en_curso
    return datos


def datos_vigilancia():
    lista = leer_json("vigilancia_lista.json", [])
    previos = {v["id"]: v for v in leer_json("vigilancia.json", {}).get("valores", [])}
    valores, fallos = [], []
    for valor in lista:
        try:
            valores.append(analisis_tecnico(valor))
        except Exception as error:  # noqa: BLE001
            fallos.append(f"{valor.get('simbolo')}: {str(error)[:300]}")
            if valor["id"] in previos:
                valores.append({**previos[valor["id"]], "conservado": True})
        time.sleep(1)
    return {
        "actualizado": ahora().isoformat(),
        "regla": REGLA_ENTRADA,
        "nota": (
            "Calculado con cierres diarios sin ajustar por dividendos (como los gráficos "
            "del bróker), solo con sesiones ya cerradas. 'en_curso' es el precio de la "
            "sesión abierta, si la hay. 'stop_orientativo' supone entrar al último cierre."
        ),
        "valores": valores,
        "fallos": fallos,
    }


# ---------------------------------------------------------------- variación diaria

DIAS_HISTORIAL = 15


def actualizar_historial(filas, historial):
    """Guarda el último precio de cada día de cada activo (15 días como mucho)."""
    for fila in filas:
        serie = historial.setdefault(fila["id"], [])
        punto = [fila["fecha"], fila["precio"]]
        if serie and serie[-1][0] == fila["fecha"]:
            serie[-1] = punto
        elif not serie or fila["fecha"] > serie[-1][0]:
            serie.append(punto)
        del serie[:-DIAS_HISTORIAL]
    return historial


def datos_cambios(filas, historial, estado):
    activos = []
    for fila in filas:
        dato = {clave: fila[clave] for clave in ("id", "nombre", "tipo", "precio", "divisa", "fecha")}
        cambio_24h = (estado["activos"].get(fila["id"]) or {}).get("cambio_24h")
        anterior = next(
            (p for p in reversed(historial.get(fila["id"], [])) if p[0] < fila["fecha"]), None
        )
        if cambio_24h is not None and fila.get("fuente") == "CoinGecko":
            dato.update(
                cambio=cambio_24h,
                base="24h",
                precio_anterior=redondear(fila["precio"] / (1 + cambio_24h)),
                fecha_anterior=None,
            )
        elif anterior and float(anterior[1]) > 0:
            dato.update(
                cambio=round(fila["precio"] / float(anterior[1]) - 1, 4),
                base="día anterior",
                precio_anterior=anterior[1],
                fecha_anterior=anterior[0],
            )
        else:
            dato.update(cambio=None, base=None, precio_anterior=None, fecha_anterior=None)
        activos.append(dato)
    return {
        "actualizado": ahora().isoformat(),
        "nota": (
            "'cambio' en tanto por uno. Base '24h': variación de las últimas 24 horas según "
            "CoinGecko. Base 'día anterior': frente al último precio del día anterior que tiene "
            "el programa (valor liquidativo anterior en los fondos, cierre anterior en las "
            "acciones y el ETC)."
        ),
        "activos": activos,
    }


# ---------------------------------------------------------------- gráficos (último año)

FUENTES_GRAFICOS = ("yahoo", "yahoo_isin", "coingecko")
GRAFICOS_REINTENTO = timedelta(hours=3)
GRAFICOS_PAUSA_COINGECKO = 6  # segundos entre consultas, por el límite de su API gratuita
# Una serie que empieza hace al menos 330 días cubre el año (los fondos no publican
# valor liquidativo todos los días); si empieza después, se prueban las demás fuentes.
COBERTURA_COMPLETA = timedelta(days=330)


def cubre_el_ano(puntos):
    return date.fromisoformat(puntos[0][0]) <= ahora().date() - COBERTURA_COMPLETA


def serie_yahoo(simbolo, divisa):
    """Cierres diarios del último año en Yahoo Finance, solo de sesiones ya cerradas."""
    tabla, meta = historial_yahoo(simbolo, periodo="1y")
    moneda = meta.get("currency") or None
    if moneda and moneda.upper() != divisa.upper():
        raise ValueError(f"cotiza en {moneda}, esperaba {divisa}")
    cierres = {}
    for indice, cierre in zip(tabla.index, tabla["Close"]):
        if float(cierre) > 0:
            cierres[indice.date()] = float(cierre)
    if cierres:
        ultimo = max(cierres)
        if not sesion_terminada(ultimo, meta):
            del cierres[ultimo]
    if not cierres:
        raise ValueError(f"Yahoo no tiene cierres de {simbolo}")
    return [[dia.isoformat(), redondear(precio)] for dia, precio in sorted(cierres.items())]


def cuadra_con_precio(puntos, actual):
    """Descarta una serie cuyo último precio se aleja más de un 25 % del precio actual del
    activo: en una búsqueda por ISIN suele ser otra clase del fondo u otro valor."""
    if not puntos or not actual or not actual.get("precio"):
        return
    ultimo = puntos[-1][1]
    if abs(ultimo / float(actual["precio"]) - 1) > 0.25:
        raise ValueError(
            f"su último precio ({ultimo}) no cuadra con el actual ({actual['precio']})"
        )


def serie_yahoo_isin(isin, divisa, sufijos=None, actual=None):
    errores, mejor = [], None
    for simbolo in simbolos_por_isin(isin, sufijos)[:5]:
        try:
            puntos = serie_yahoo(simbolo, divisa)
            cuadra_con_precio(puntos, actual)
        except Exception as error:  # noqa: BLE001
            errores.append(f"{simbolo}: {str(error)[:150]}")
            continue
        if cubre_el_ano(puntos):
            return puntos, simbolo
        if mejor is None or puntos[0][0] < mejor[0][0][0]:
            mejor = (puntos, simbolo)
    if mejor:
        return mejor
    raise ValueError("; ".join(errores) or f"sin cotización en {divisa}")


def serie_coingecko(id_moneda):
    """Precio de cierre diario en euros del último año según CoinGecko: el de las 00:00
    UTC de cada día se guarda como cierre del día anterior. El día en curso no se guarda."""
    datos = get(
        f"https://api.coingecko.com/api/v3/coins/{id_moneda}/market_chart",
        params={"vs_currency": "eur", "days": "365"},
    ).json()
    por_dia = {}
    for marca, precio in datos.get("prices") or []:
        if precio is None or float(precio) <= 0:
            continue
        instante = datetime.fromtimestamp(marca / 1000, tz=timezone.utc)
        dia = instante.date()
        if dia not in por_dia or instante < por_dia[dia][0]:
            por_dia[dia] = (instante, float(precio))
    if por_dia:
        # El último punto de CoinGecko es el precio de ahora: si ese día no tiene aún
        # el de las 00:00, no se guarda (llegará en la descarga siguiente).
        ultimo = max(por_dia)
        medianoche = datetime(ultimo.year, ultimo.month, ultimo.day, tzinfo=timezone.utc)
        if por_dia[ultimo][0] - medianoche > timedelta(hours=1):
            del por_dia[ultimo]
    if not por_dia:
        raise ValueError(f"CoinGecko no devolvió precios de {id_moneda}")
    return [
        [(dia - timedelta(days=1)).isoformat(), redondear(precio)]
        for dia, (_, precio) in sorted(por_dia.items())
    ]


def serie_activo(activo, actual):
    """Último año de precios de un activo con sus fuentes de Yahoo Finance o CoinGecko,
    en el orden de activos.json. Si la primera que funciona no cubre el año entero (un
    valor que cotiza en esa bolsa desde hace poco), prueba las demás y se queda con la
    que empieza antes. Devuelve los puntos y de dónde salen."""
    errores, mejor = [], None
    for fuente in activo["fuentes"]:
        tipo = fuente["tipo"]
        if tipo not in FUENTES_GRAFICOS:
            continue
        try:
            if tipo == "yahoo":
                puntos = serie_yahoo(fuente["s"], activo["divisa"])
                if activo.get("tipo") == "Fondo":
                    cuadra_con_precio(puntos, actual)
                origen = f"Yahoo Finance ({fuente['s']})"
            elif tipo == "yahoo_isin":
                puntos, simbolo = serie_yahoo_isin(
                    fuente["isin"], activo["divisa"], fuente.get("sufijos"), actual
                )
                origen = f"Yahoo Finance ({simbolo})"
            else:
                puntos, origen = serie_coingecko(fuente["id"]), f"CoinGecko ({fuente['id']})"
        except Exception as error:  # noqa: BLE001
            errores.append(f"{tipo}: {str(error)[:300]}")
            continue
        if cubre_el_ano(puntos):
            return puntos, origen
        if mejor is None or puntos[0][0] < mejor[0][0][0]:
            mejor = (puntos, origen)
    if mejor:
        return mejor
    raise ValueError("; ".join(errores) or "no tiene fuente de Yahoo Finance ni de CoinGecko")


def fusionar_serie(guardada, nueva):
    """Los precios nuevos sustituyen a los guardados de la misma fecha; el resto de días
    guardados se conserva siempre."""
    puntos = {fecha: precio for fecha, precio in guardada}
    puntos.update({fecha: precio for fecha, precio in nueva})
    return [[fecha, puntos[fecha]] for fecha in sorted(puntos)]


def escribir_graficos(series):
    """graficos.json con un punto por línea, para que los cambios de cada día se lean
    bien en el historial de git."""
    lineas = ["{", '  "series": {']
    ids = list(series)
    for i, id_activo in enumerate(ids):
        puntos = series[id_activo]
        lineas.append(f"    {json.dumps(id_activo, ensure_ascii=False)}: [")
        for j, punto in enumerate(puntos):
            coma = "," if j < len(puntos) - 1 else ""
            lineas.append(f"      {json.dumps(punto, ensure_ascii=False)}{coma}")
        lineas.append("    ]" + ("," if i < len(ids) - 1 else ""))
    lineas += ["  }", "}"]
    (BASE / "graficos.json").write_text("\n".join(lineas) + "\n", encoding="utf-8")


def actualizar_graficos(activos, filas, previo):
    """Una vez al día (hora de Madrid), añade a graficos.json el último año de precios de
    cada activo. Si un activo falla, se reintenta ese mismo día cada 3 horas.

    Devuelve el estado de los gráficos para estado.json, o None si hoy no queda nada
    por descargar."""
    momento = ahora()
    hoy = momento.date().isoformat()
    if not isinstance(previo, dict) or previo.get("fecha") != hoy:
        previo = {}
    hechos = dict(previo.get("activos") or {})
    pendientes = []
    for activo in activos:
        info = hechos.get(activo["id"])
        if info is None:
            pendientes.append(activo)
        elif not info.get("ok"):
            try:
                intento = datetime.fromisoformat(info["intento"])
            except (KeyError, TypeError, ValueError):
                intento = None
            if intento is None or momento - intento >= GRAFICOS_REINTENTO:
                pendientes.append(activo)
    if not pendientes:
        return None

    guardado = leer_json("graficos.json", {})
    series = dict(guardado.get("series") or {}) if isinstance(guardado, dict) else {}
    actuales = {fila["id"]: fila for fila in filas}
    for activo in pendientes:
        try:
            puntos, origen = serie_activo(activo, actuales.get(activo["id"]))
            series[activo["id"]] = fusionar_serie(series.get(activo["id"], []), puntos)
            hechos[activo["id"]] = {
                "ok": True,
                "fuente": origen,
                "intento": momento.isoformat(),
                "descargados": len(puntos),
                "desde": puntos[0][0],
                "hasta": puntos[-1][0],
                "guardados": len(series[activo["id"]]),
            }
        except Exception as error:  # noqa: BLE001
            hechos[activo["id"]] = {
                "ok": False,
                "intento": momento.isoformat(),
                "fallo": str(error)[:300],
            }
        cripto = any(f["tipo"] == "coingecko" for f in activo["fuentes"])
        time.sleep(GRAFICOS_PAUSA_COINGECKO if cripto else 1)

    if series:
        orden = [a["id"] for a in activos if a["id"] in series]
        orden += sorted(i for i in series if i not in orden)
        escribir_graficos({i: series[i] for i in orden})
    return {
        "fecha": hoy,
        "actualizado": momento.isoformat(),
        "intentados": [a["id"] for a in pendientes],
        "activos": hechos,
    }


# ---------------------------------------------------------------- escáner de oportunidades

ESCANER_HORAS = 6
NOTA_ESCANER = (
    "Solo aparecen los valores al menos un 20 % por debajo de su cierre más alto de 52 "
    "semanas. 'senal_entrada': ha dejado de caer (cierra por encima de los cierres de las "
    "3 sesiones anteriores). Antes de proponer uno hay que comprobar aparte que la empresa "
    "crece, que está barata frente a lo esperado y que no presenta resultados en 3 días "
    "hábiles. 'rebote_desde_minimo_20': cuánto ha subido desde el cierre más bajo de las "
    "últimas 20 sesiones."
)


def analisis_escaner(simbolo, tabla, nombre, mercado, zona, divisa):
    import pandas as pd

    tabla = tabla.dropna(subset=["Close"])
    if tabla.empty:
        raise ValueError("sin datos")
    fechas = [pd.Timestamp(indice).date() for indice in tabla.index]
    cierres = [float(c) for c in tabla["Close"]]
    minimos = [float(m) for m in tabla["Low"].fillna(tabla["Close"])]
    momento = datetime.now(ZoneInfo(zona))
    hora, minuto = CIERRE_LOCAL.get(zona, (18, 0))
    if fechas[-1] >= momento.date() and (momento.hour, momento.minute) < (hora, minuto):
        fechas, cierres, minimos = fechas[:-1], cierres[:-1], minimos[:-1]
    if len(cierres) < 200:
        raise ValueError(f"solo hay {len(cierres)} sesiones")

    cierre = cierres[-1]
    desde = fechas[-1] - timedelta(days=365)
    f_max, c_max = max(
        ((f, c) for f, c in zip(fechas, cierres) if f > desde), key=lambda par: par[1]
    )
    caida = 1 - cierre / c_max
    if caida < CAIDA_MINIMA:
        return None
    max_3_previo = max(cierres[-4:-1])
    giro = cierre > max_3_previo
    stop = max(min(minimos[-10:]), cierre * 0.92)
    media_200 = sum(cierres[-200:]) / 200
    return {
        "simbolo": simbolo,
        "nombre": nombre,
        "mercado": mercado,
        "divisa": divisa,
        "fecha": fechas[-1].isoformat(),
        "cierre": redondear(cierre),
        "cambio_1d": round(cierre / cierres[-2] - 1, 4),
        "max_52s": redondear(c_max),
        "fecha_max_52s": f_max.isoformat(),
        "caida_desde_max_52s": round(caida, 4),
        "max_3_previo": redondear(max_3_previo),
        "senal_entrada": giro,
        "rebote_desde_minimo_20": round(cierre / min(cierres[-20:]) - 1, 4),
        "stop_orientativo": redondear(stop),
        "distancia_stop": round(stop / cierre - 1, 4),
        "media_200": redondear(media_200),
        "distancia_media_200": round(cierre / media_200 - 1, 4),
    }


def escanear_universo():
    """Revisa todo universo.json con la regla de compra en caída (cada 6 horas)."""
    universo = leer_json("universo.json", {})
    simbolos = {}
    for mercado, datos in universo.get("mercados", {}).items():
        for simbolo, nombre in datos.get("valores", {}).items():
            simbolos[simbolo] = (nombre, mercado, datos.get("zona", "America/New_York"), datos.get("divisa"))
    if not simbolos:
        return None
    firma = hashlib.md5(",".join(sorted(simbolos)).encode()).hexdigest()[:12]
    previo = leer_json("escaner.json", {})
    if previo.get("firma") == firma and previo.get("actualizado"):
        try:
            hace = ahora() - datetime.fromisoformat(previo["actualizado"])
        except ValueError:
            hace = timedelta(days=1)
        if hace < timedelta(hours=ESCANER_HORAS):
            return None

    lista = list(simbolos)
    en_caida, fallos, analizados = [], [], 0
    for inicio in range(0, len(lista), 40):
        trozo = lista[inicio:inicio + 40]
        try:
            tabla = yf().download(
                trozo, period="14mo", interval="1d", group_by="ticker",
                auto_adjust=False, threads=True, progress=False,
            )
        except Exception as error:  # noqa: BLE001
            fallos.extend(f"{simbolo}: {str(error)[:120]}" for simbolo in trozo)
            continue
        varios = getattr(tabla.columns, "nlevels", 1) > 1
        presentes = set(tabla.columns.get_level_values(0)) if varios else set(trozo)
        for simbolo in trozo:
            try:
                if simbolo not in presentes:
                    raise ValueError("sin datos")
                datos = analisis_escaner(simbolo, tabla[simbolo] if varios else tabla, *simbolos[simbolo])
                analizados += 1
                if datos:
                    en_caida.append(datos)
            except Exception as error:  # noqa: BLE001
                fallos.append(f"{simbolo}: {str(error)[:120]}")
        time.sleep(2)

    en_caida.sort(key=lambda d: (not d["senal_entrada"], -d["caida_desde_max_52s"]))
    return {
        "actualizado": ahora().isoformat(),
        "firma": firma,
        "regla": REGLA_ENTRADA,
        "nota": NOTA_ESCANER,
        "total": len(lista),
        "analizados": analizados,
        "con_senal": sum(1 for d in en_caida if d["senal_entrada"]),
        "en_caida": en_caida,
        "fallos": fallos,
    }


# ---------------------------------------------------------------- principal

def main():
    activos = leer_json("activos.json", [])
    anteriores = {fila["id"]: fila for fila in leer_json("precios.json", [])}
    estado_previo = leer_json("estado.json", {})
    estado = {"actualizado": None, "activos": {}, "errores": []}

    filas = actualizar_activos(activos, anteriores, estado)
    escribir_json("precios.json", filas)

    try:
        historial = actualizar_historial(filas, leer_json("historial.json", {}))
        escribir_json("historial.json", historial)
        escribir_json("cambios.json", datos_cambios(filas, historial, estado))
    except Exception as error:  # noqa: BLE001
        estado["errores"].append(f"Cambios: {error}")

    graficos_previo = estado_previo.get("graficos") if isinstance(estado_previo, dict) else None
    try:
        graficos = actualizar_graficos(activos, filas, graficos_previo)
    except Exception as error:  # noqa: BLE001
        graficos = None
        estado["errores"].append(f"Gráficos: {error}")
    if graficos is not None:
        estado["graficos"] = graficos
        estado["errores"].extend(
            f"Gráficos: {id_activo}: {graficos['activos'][id_activo]['fallo']}"
            for id_activo in graficos["intentados"]
            if not graficos["activos"][id_activo].get("ok")
        )
    elif graficos_previo:
        estado["graficos"] = graficos_previo

    try:
        escribir_json("msci.json", datos_msci())
        estado["msci"] = {"ok": True}
    except Exception as error:  # noqa: BLE001
        estado["msci"] = {"ok": False, "fallo": str(error)[:300]}
        estado["errores"].append(f"MSCI: {error}")

    try:
        vigilancia = datos_vigilancia()
        escribir_json("vigilancia.json", vigilancia)
        nuevos_vigilancia = sum(1 for v in vigilancia["valores"] if not v.get("conservado"))
        estado["vigilancia"] = {"ok": nuevos_vigilancia, "fallos": vigilancia["fallos"]}
        estado["errores"].extend(f"Vigilancia: {fallo}" for fallo in vigilancia["fallos"])
    except Exception as error:  # noqa: BLE001
        estado["vigilancia"] = {"ok": 0, "fallo": str(error)[:300]}
        estado["errores"].append(f"Vigilancia: {error}")

    try:
        escaner = escanear_universo()
        if escaner is not None:
            escribir_json("escaner.json", escaner)
            estado["escaner"] = {
                "analizados": escaner["analizados"],
                "total": escaner["total"],
                "en_caida": len(escaner["en_caida"]),
                "con_senal": escaner["con_senal"],
                "fallos": len(escaner["fallos"]),
            }
    except Exception as error:  # noqa: BLE001
        estado["errores"].append(f"Escáner: {error}")

    estado["actualizado"] = ahora().isoformat()
    escribir_json("estado.json", estado)

    nuevos = sum(1 for info in estado["activos"].values() if info.get("ok"))
    print(f"Precios nuevos: {nuevos} de {len(activos)}")
    for error in estado["errores"]:
        print(f"  - {error}")
    if nuevos == 0:
        sys.exit("Ninguna fuente ha funcionado")


if __name__ == "__main__":
    main()
