# precios-cartera

Busca cada 30 minutos el último precio de los activos de la cartera y lo guarda
en este repositorio. La revisión diaria de Claude lee estos ficheros para
actualizar el panel de la cartera.

## Qué genera

| Fichero | Qué contiene |
|---|---|
| `precios.json` | Último precio de cada activo, con su fecha y su fuente. |
| `msci.json` | Cierres del iShares Core MSCI World (EUNL, Xetra) y su caída desde el cierre más alto de 52 semanas, para el aviso de recompra. |
| `vigilancia.json` | Para cada valor de `vigilancia_lista.json`: caída desde su máximo de 52 semanas, si ha dejado de caer (cierre por encima de los 3 anteriores), mínimo de 10 sesiones, stop orientativo, media de 200 sesiones y si cumple la regla de compra en caída del tramo a corto plazo. |
| `escaner.json` | Cada 6 horas, las empresas de `universo.json` (Nasdaq 100, grandes de NYSE, IBEX 35 y DAX 40) que están al menos un 20 % por debajo de su máximo de 52 semanas, con las que ya han dejado de caer primero. |
| `cambios.json` | Variación de cada activo: en 24 horas para las criptomonedas (CoinGecko) y frente al último precio del día anterior para el resto. |
| `historial.json` | Último precio de cada día de cada activo, de los últimos 15 días. Sirve para calcular `cambios.json`. |
| `graficos.json` | Precio de cada día del último año de cada activo de `activos.json`, en el formato `{"series": {id: [[fecha, precio], ...]}}`, para los gráficos del panel. Se descarga una vez al día y nunca borra días ya guardados. |
| `estado.json` | De dónde salió cada precio, a qué hora y qué fuentes fallaron. |

Solo hay precios: ninguna cantidad ni importe de la cartera.

## De dónde salen los precios

- **Fondos**: valor liquidativo de FT Markets; si falla, Yahoo Finance. Solo cambia una vez al día.
- **Plata física (ETC)**, **District Metals** y el **cambio euro/dólar canadiense**: Yahoo Finance (con unos 15 minutos de retraso).
- **Criptomonedas**: CoinGecko; si falla, Kraken.
- **Cambio euro/dólar canadiense**: si Yahoo falla, tipo de referencia del BCE.
- **Gráficos** (`graficos.json`): cierres diarios de Yahoo Finance para fondos, ETC,
  acciones y divisas (solo sesiones ya cerradas), y cierre diario en euros de CoinGecko
  para las criptomonedas (el precio de las 00:00 UTC, como cierre del día anterior). Se
  usan las fuentes de Yahoo y
  CoinGecko de `activos.json`, en su orden; si la primera no cubre el año entero, se
  prueban las demás y se usa la que empieza antes. Se descargan en la primera
  ejecución de cada día; los precios nuevos sustituyen a los de la misma fecha y los
  demás días se conservan. Si un activo falla, se reintenta cada 3 horas ese mismo día
  (en `estado.json`, apartado `graficos`, se ve de dónde salió cada serie y qué falló).

Si todas las fuentes de un activo fallan, se conserva el precio anterior. Nunca se
sustituye un precio por otro más antiguo, y un salto de más del 50 % frente a un
precio reciente se descarta como error de la fuente.

## Cómo se usa

- Se ejecuta solo cada 30 minutos (GitHub Actions, pestaña **Actions** → **Precios**).
- Para lanzarlo a mano: **Actions** → **Precios** → **Run workflow**.
- Para añadir o quitar un activo, edita `activos.json`.
- Para añadir o quitar un valor vigilado, edita `vigilancia_lista.json` (con su símbolo de Yahoo Finance, por ejemplo `NVDA` o `IDR.MC`).
- Para probarlo en tu ordenador: `pip install -r requirements.txt` y `python precios.py`.
