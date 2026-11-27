# Grok Bot — desk de inversión con dinero real

Un desk de seis agentes que maneja una cuenta real de **Wallbit** (acciones
de EE. UU. en USD) o de **InvertirOnline** (CEDEARs en ARS) con reglas de
riesgo **escritas en código**: un prompt no las puede saltear.

- Capital inicial: 200 USD, más 100 USD por semana que decide el propio desk.
- Métrica: **TWR** (time-weighted return), que mide el rendimiento sin contar
  los depósitos, comparado contra el S&P 500 (SPY).
- Seguimiento semanal con un resumen generado por el Cronista.

> Es un experimento con dinero real. Nada de esto es asesoramiento financiero.

## Reglas (forzadas por `src/trading_desk/guardrails.py`)

| Regla | Cómo se hace cumplir |
|---|---|
| Solo spot, sin cortos | Una venta nunca puede superar las acciones que tenés. |
| Sin apalancamiento | Una compra nunca supera la caja disponible (en IOL no cuenta el `margenDescubierto`). Se rechazan los ETFs 2x/3x (TQQQ, SQQQ, SOXL, etc.). Los inversos 1x (SH, PSQ) sí se permiten como cobertura. |
| Stop desde el día uno | Toda compra exige `stop_loss` por debajo de la entrada. |
| El stop nunca se baja | `desk_raise_stop` y las compras adicionales rechazan cualquier stop más bajo que el vigente. |
| Riesgo por posición | Por defecto, máximo 2% del equity entre la entrada y el stop. Techo duro: 5%. |
| Tamaño por posición | Por defecto, máximo 25% del equity por ticker. Techo duro: 50%. |
| Nunca se retira plata | Ningún cliente tiene funciones de transferencia, retiro, rescate de FCI ni MEP. |
| Límite de órdenes | Máximo 10 órdenes por día. |

Las reglas se pueden **endurecer** en `data/trading_desk_rules.json`. Si ponés
valores más laxos que el techo duro, se recortan al techo:

```json
{ "broker": "wallbit", "live": false, "max_risk_per_trade_pct": 1.5, "max_position_pct": 20, "min_cash_reserve_usd": 10 }
```

## 1. Elegir broker

`"broker": "wallbit"` (por defecto) o `"broker": "iol"` en
`data/trading_desk_rules.json`, o la variable `TRADING_DESK_BROKER`. Cada
broker tiene su propio journal (`trading_desk.db` / `trading_desk_iol.db`).

## 2a. Wallbit: crear la clave del agente

1. Entrá con tu cuenta a la web de developer de Wallbit → **Agents** → **Create agent**.
2. Ponele un nombre (por ejemplo `grok-bot`).
3. Tildá **lectura** y **trading**. **Nada de transferencias.**
4. Wallbit muestra la clave **una sola vez**. Copiala.

### Pasarle la clave al agente por un campo seguro (nunca por el chat)

En la máquina donde corre Odysseus:

```bash
python scripts/wallbit_set_key.py          # pide la clave con el input oculto
python scripts/wallbit_set_key.py --check  # verifica que lea el saldo
```

La clave queda cifrada en `data/wallbit.json` (permisos 600, `data/` está en
el `.gitignore`). Como alternativa, podés usar la variable de entorno
`WALLBIT_API_KEY` en `.env`. Reiniciá Odysseus para que el servidor MCP
**Built-in: Trading desk** tome la clave.

Si la clave se filtra, revocala desde Wallbit y creá otra.

## 2b. InvertirOnline (IOL)

1. Activá el acceso a la API desde tu cuenta de IOL.
2. Guardá usuario y contraseña con el input oculto (nunca por el chat):

```bash
python scripts/iol_set_credentials.py          # usuario + contraseña (oculta)
python scripts/iol_set_credentials.py --check  # login y saldo disponible en pesos
```

**Ojo:** IOL no tiene claves con permisos limitados. La API usa tu login
completo. El desk solo llama a endpoints de lectura y de compra/venta, pero
si podés, usá una cuenta dedicada al experimento. Quedan cifradas en
`data/iol.json` (o en `IOL_USERNAME` / `IOL_PASSWORD`).

Cómo opera con IOL:

- **CEDEARs en BYMA** (`bCBA`), plazo `t1` (`IOL_MERCADO` / `IOL_PLAZO` para cambiarlos).
- **Unidades enteras**: un monto se redondea hacia abajo a CEDEARs enteros.
- **Solo MARKET y LIMIT**: IOL no tiene órdenes stop. Los stops los maneja el
  desk, igual que con Wallbit. Validez: hasta el cierre del día.
- **Todo se mide en USD**: equity, TWR y depósitos se convierten al dólar CCL
  implícito de AL30 / AL30C (`IOL_CCL` fija una cotización manual). El
  benchmark es el CEDEAR de SPY pasado a dólares.
- **Depósitos a mano**: IOL no los informa por la API. Cuando llegue la plata,
  decile al agente que lo registre con `desk_record_deposit` (monto en USD).
- **Extras**: `desk_history` (velas diarias ajustadas, la base del
  backtesting), `desk_orders` y `desk_cancel_order`.

## 3. Instalar los seis roles

```bash
python scripts/trading_desk_install_skills.py --owner <tu-usuario-de-odysseus>
```

| Rol | Skill | Tarea |
|---|---|---|
| Portfolio Manager | `desk-portfolio-manager` | Arma el plan semanal, asigna los 100 USD, define entradas, stops y objetivos, y manda las órdenes. |
| Analista Macro | `desk-analista-macro` | Fed, tasas, dólar, petróleo, geopolítica y calendario. Dice cuándo ser prudente o cubrirse. |
| Analista X | `desk-analista-x` | Noticias y narrativas en X, siempre verificadas con fuente primaria. |
| Analista de Gemas | `desk-analista-gemas` | Fichas fundamentales de empresas castigadas de más en IA, centros de datos y energía. |
| Vigía | `desk-vigia` | Dos controles por día: stops, objetivos, zonas de compra y noticias. Ejecuta los stops tocados. |
| Cronista | `desk-cronista` | Libro contable, TWR contra el S&P 500, aciertos, errores y resumen semanal. |

### Grok para el Analista X

Grok como modelo de chat **no** lee X solo. La búsqueda en X es una
herramienta del lado de xAI (`x_search`, Responses API). El desk la expone
como `desk_x_search`.

1. En **Settings → Models** agregá un endpoint de xAI: base URL
   `https://api.x.ai/v1` y tu API key de xAI (console.x.ai).
2. Creá los seis roles y sus tareas:

```bash
python scripts/trading_desk_setup_crew.py --owner <tu-usuario> [--paused]
```

Crea seis *crew members* (uno por rol) con zona horaria de Nueva York y siete
tareas programadas (el Vigía tiene dos). El **Analista X corre en
`grok-4.7`** sobre el endpoint de xAI; el resto usa el modelo por defecto
(`--default-model` para cambiarlo). Si lo volvés a correr, actualiza todo.

**Noticias gratis:** `desk_news` lee RSS de Google News (EE. UU. y Argentina),
Yahoo Finance y los filings de la SEC (EDGAR), sin clave y sin costo. Los
roles lo usan primero y dejan `desk_x_search` para confirmar. La SEC pide un
User-Agent descriptivo: podés definirlo en `SEC_USER_AGENT`.

Costo de X: tokens + USD 5 cada 1.000 posts leídos (ver precios de xAI). La
herramienta limita las rondas de búsqueda (`max_turns`) y devuelve el costo
de cada llamada, que también queda anotado en el journal.

## 4. Tareas programadas

`trading_desk_setup_crew.py` crea estas tareas (horario de Nueva York). Se pueden editar en Notes & Tasks.

| Cuándo (ET) | Cron | Prompt |
|---|---|---|
| Lun–Vie 08:30 | `30 8 * * 1-5` | "Usá la skill desk-analista-x y dejá las notas del día." |
| Lun 08:00 | `0 8 * * 1` | "Usá la skill desk-analista-macro para la semana." |
| Dom 12:00 | `0 12 * * 0` | "Usá la skill desk-analista-gemas y proponé hasta 3 candidatas." |
| Lun 10:15 | `15 10 * * 1` | "Usá la skill desk-portfolio-manager: armá el plan de la semana y ejecutalo." |
| Lun–Vie 10:00 y 15:30 | `0 10 * * 1-5` / `30 15 * * 1-5` | "Usá la skill desk-vigia." |
| Vie 17:00 | `0 17 * * 5` | "Usá la skill desk-cronista y publicá el resumen semanal." |

## 5. Ensayo en dry-run → pasar a vivo

Por defecto todo corre en **dry-run**: las órdenes pasan por las mismas reglas
y quedan en el journal como `simulated`, pero no llegan a Wallbit.

1. Corré el desk una semana en dry-run.
2. Con `desk_raw` confirmá que la caja y las posiciones que muestra
   `desk_account` coinciden con la app del broker (Wallbit: `stocks` y
   `checking`; IOL: `estadocuenta` y `portafolio`). Wallbit no documenta el
   formato de sus respuestas, así que ese parser es tolerante; el de IOL
   sigue su swagger oficial.
3. Cuando coincidan, activá el modo vivo con `{"live": true}` en
   `data/trading_desk_rules.json` o con `TRADING_DESK_LIVE=1`, y reiniciá.
4. Con IOL, revisá la primera orden real en la app (cantidad, precio y
   validez): el formato de `validez` no está documentado en el swagger.

## 6. Backtesting de las reglas

El backtest prueba la **parte de reglas fijas** (entradas, stops, salidas) con
las mismas restricciones que el desk en vivo: riesgo y tamaño por posición,
sin apalancamiento, stop que solo sube, unidades enteras y comisiones. **No**
prueba la elección de empresas del LLM, porque el modelo ya conoce el pasado.

```bash
# CEDEARs desde IOL, en USD a CCL, 200 USD + 100 por semana, costos tipo IOL
python scripts/backtest.py --strategy trend_pullback --symbols NVDA,MSFT,VST,CEG \
    --start 2021-01-01 --capital 200 --weekly-deposit 100 --fee-pct 0.6 --whole-shares

# CSVs propios (por ejemplo exportados de Yahoo Finance: NVDA.csv, SPY.csv...)
python scripts/backtest.py --source csv --csv-dir csv --symbols NVDA,MSFT --start 2019-01-01

# Optimizar en 2019-2023 y juzgar en 2024+ (fuera de muestra)
python scripts/backtest.py --symbols NVDA,MSFT --start 2019-01-01 --split 2024-01-01 \
    --optimize "fast=10,20,30;slow=50,100,200;atr_stop=1.5,2,3"
```

- **Estrategias incluidas:** `trend_pullback` (tendencia sobre la media lenta y
  vuelta arriba de la media rápida, stop y trailing por ATR) y
  `donchian_breakout` (ruptura de máximos de N días). Para agregar una, se
  hereda de `Strategy` en `src/trading_desk/backtest.py`.
- **Sin mirar el futuro:** la señal se calcula al cierre y se ejecuta en la
  apertura siguiente. Si hay un gap a través del stop, la venta sale al precio
  de apertura.
- **Benchmark:** el mismo capital y los mismos depósitos, todo a SPY. Sale el
  TWR y el valor final en dólares.
- **Optimización:** se busca en la ventana de entrenamiento y se mide fuera de
  muestra. Fiate de la columna `out_of_sample`, no de la `in_sample`.
- **Sesgo de universo:** si los tickers los eligió hoy un LLM (o vos), el
  resultado sale inflado. Validá las reglas sobre un universo amplio y fijo,
  por ejemplo todos los CEDEARs líquidos de un sector.
- El agente también lo puede correr con la herramienta `desk_backtest`.
- Los datos de IOL quedan cacheados en `data/backtest_cache/`.

## Notas y limitaciones

- **Stops gestionados por el desk.** Wallbit no tiene endpoints para listar
  ni cancelar órdenes (un stop puesto en el broker no se podría subir
  después) e IOL no tiene órdenes stop. Por eso el stop vive en el journal: el Vigía lo controla dos veces
  por día y vende a mercado si se tocó (`desk_execute_stops`). Un gap de
  apertura puede ejecutarse por debajo del stop. Si querés más protección,
  sumá corridas del Vigía.
- **TWR.** En cada depósito nuevo se toma la valuación previa
  (equity − depósito) y se encadenan los subperíodos. La primera corrida de
  `desk_sync_deposits` fija el capital inicial con lo que haya en la cuenta.
- **Depósitos.** El desk no puede mover plata entre cuentas. Si en Wallbit el depósito entra a la cuenta
  corriente y para operar hace falta pasarlo a inversión, ese paso lo hacés
  vos.
- Datos en `data/trading_desk.db` / `data/trading_desk_iol.db` (SQLite):
  depósitos, órdenes, stops, snapshots, planes y notas.

## Herramientas MCP

`desk_account`, `desk_asset`, `desk_search_assets`, `desk_history`, `desk_backtest`,
`desk_orders`, `desk_cancel_order`, `desk_record_deposit`,
`desk_place_order`, `desk_raise_stop`, `desk_watch`, `desk_execute_stops`,
`desk_sync_deposits`, `desk_snapshot`, `desk_performance`, `desk_save_plan`,
`desk_get_plan`, `desk_add_note`, `desk_notes`, `desk_trades`,
`desk_weekly_report`, `desk_news`, `desk_x_search`, `desk_raw`.
