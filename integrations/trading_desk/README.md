# Grok Bot — desk de inversión con dinero real en Wallbit

Un desk de seis agentes que maneja una cuenta real de Wallbit con reglas de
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
| Sin apalancamiento | Una compra nunca supera la caja disponible. Se rechazan los ETFs 2x/3x (TQQQ, SQQQ, SOXL, etc.). Los inversos 1x (SH, PSQ) sí se permiten como cobertura. |
| Stop desde el día uno | Toda compra exige `stop_loss` por debajo de la entrada. |
| El stop nunca se baja | `desk_raise_stop` y las compras adicionales rechazan cualquier stop más bajo que el vigente. |
| Riesgo por posición | Por defecto, máximo 2% del equity entre la entrada y el stop. Techo duro: 5%. |
| Tamaño por posición | Por defecto, máximo 25% del equity por ticker. Techo duro: 50%. |
| Nunca se retira plata | El cliente no tiene ninguna función de transferencia ni de retiro. |
| Límite de órdenes | Máximo 10 órdenes por día. |

Las reglas se pueden **endurecer** en `data/trading_desk_rules.json`. Si ponés
valores más laxos que el techo duro, se recortan al techo:

```json
{ "live": false, "max_risk_per_trade_pct": 1.5, "max_position_pct": 20, "min_cash_reserve_usd": 10 }
```

## 1. Crear la clave del agente en Wallbit

1. Entrá con tu cuenta a la web de developer de Wallbit → **Agents** → **Create agent**.
2. Ponele un nombre (por ejemplo `grok-bot`).
3. Tildá **lectura** y **trading**. **Nada de transferencias.**
4. Wallbit muestra la clave **una sola vez**. Copiala.

## 2. Pasarle la clave al agente por un campo seguro (nunca por el chat)

En la máquina donde corre Odysseus:

```bash
python scripts/wallbit_set_key.py          # pide la clave con el input oculto
python scripts/wallbit_set_key.py --check  # verifica que lea el saldo
```

La clave queda cifrada en `data/wallbit.json` (permisos 600, `data/` está en
el `.gitignore`). Como alternativa, podés usar la variable de entorno
`WALLBIT_API_KEY` en `.env`. Reiniciá Odysseus para que el servidor MCP
**Built-in: Wallbit trading desk** tome la clave.

Si la clave se filtra, revocala desde Wallbit y creá otra.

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

Elegí Grok como modelo en **Settings** (por ejemplo vía OpenRouter, o un
endpoint compatible con OpenAI que apunte a xAI). Cualquier modelo con
soporte de tools también sirve.

## 4. Programar las tareas (Notes & Tasks → tarea programada)

Los horarios están en hora de Nueva York (ET). Ajustalos a tu zona.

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
2. Con `desk_raw` (`stocks` y `checking`) confirmá que la caja y las
   posiciones que muestra `desk_account` coinciden con la app de Wallbit.
   La API pública no documenta el formato de las respuestas, así que el
   parser es tolerante; este paso es la verificación real.
3. Cuando coincidan, activá el modo vivo con `{"live": true}` en
   `data/trading_desk_rules.json` o con `WALLBIT_LIVE=1`, y reiniciá.

## Notas y limitaciones

- **Stops gestionados por el desk.** La API pública no tiene endpoints para
  listar ni cancelar órdenes, y un stop puesto en el broker no se podría subir
  después. Por eso el stop vive en el journal: el Vigía lo controla dos veces
  por día y vende a mercado si se tocó (`desk_execute_stops`). Un gap de
  apertura puede ejecutarse por debajo del stop. Si querés más protección,
  sumá corridas del Vigía.
- **TWR.** En cada depósito nuevo se toma la valuación previa
  (equity − depósito) y se encadenan los subperíodos. La primera corrida de
  `desk_sync_deposits` fija el capital inicial con lo que haya en la cuenta.
- **Depósitos.** El desk no puede mover plata entre cuentas: la clave no tiene
  permiso de transferencias. Si en Wallbit el depósito entra a la cuenta
  corriente y para operar hace falta pasarlo a inversión, ese paso lo hacés
  vos.
- Datos en `data/trading_desk.db` (SQLite): depósitos, órdenes, stops,
  snapshots, planes y notas.

## Herramientas MCP

`desk_account`, `desk_asset`, `desk_search_assets`, `desk_transactions`,
`desk_place_order`, `desk_raise_stop`, `desk_watch`, `desk_execute_stops`,
`desk_sync_deposits`, `desk_snapshot`, `desk_performance`, `desk_save_plan`,
`desk_get_plan`, `desk_add_note`, `desk_notes`, `desk_trades`,
`desk_weekly_report`, `desk_raw`.
