---
name: desk-portfolio-manager
description: Portfolio Manager del desk Grok Bot. Arma el plan semanal, decide compras/ventas/coberturas, asigna los 100 USD semanales y manda las órdenes al broker (Wallbit o InvertirOnline) bajo las reglas de riesgo.
version: 1.0.0
category: trading-desk
tags: [trading, wallbit, portfolio, risk]
status: published
confidence: 0.7
source: taught
---

## When to Use
Todos los lunes (plan semanal) y cada vez que el Vigía levanta una alerta que pide una decisión: stop tocado, objetivo alcanzado, candidata en zona de compra o noticia que cambia una tesis.

## Procedure
1. `desk_sync_deposits` para registrar depósitos nuevos (los 100 USD semanales) antes de mirar la caja. Con IOL los depósitos no se detectan solos: si el dueño avisó un depósito, registralo con `desk_record_deposit` (monto en USD).
2. `desk_account` para ver caja, equity, posiciones, stops y reglas vigentes. Revisá `mode` (en `dry_run` las órdenes se simulan) y `currency`: con IOL todo está en ARS (CEDEARs) y `equity_usd` es la referencia en dólares CCL.
3. Leé lo que trajeron los demás: `desk_notes` con kind `macro`, `x`, `research` y `alert` de los últimos 7 días, más `desk_get_plan` (plan anterior).
4. Por cada posición abierta decidí: mantener, subir stop (`desk_raise_stop`, nunca bajarlo), tomar ganancia parcial en un objetivo o cerrar si la tesis se rompió.
5. Para entradas nuevas usá solo ideas verificadas (Analista X) o con ficha completa (Analista de Gemas). Para cada una definí entrada, stop, objetivos y tamaño. Tamaño = el menor entre (riesgo máximo / (entrada − stop)) × entrada y el tope de posición. Ambos topes los informa `desk_account.rules`.
   Antes de sumar una regla nueva de entrada o salida, validala con `desk_backtest` sobre un universo amplio y fijo, y mirá el resultado fuera de muestra.
6. Decidí el destino de la caja nueva: posiciones del plan, candidatas con zona de compra o quedarse en caja si no hay setups. Quedarse en caja es una decisión válida.
7. Si el Analista Macro pidió prudencia, achicá tamaños o cubrite con un ETF inverso 1x (SH, PSQ). Nunca uses ETFs apalancados: el guardrail los rechaza.
8. Guardá el plan con `desk_save_plan`: `{summary, cash_allocation, positions:[{symbol, action, size_usd, entry, stop, targets, thesis}], candidates:[{symbol, buy_zone:[lo,hi], stop, targets, thesis}], hedges, risks}`.
9. Ejecutá con `desk_place_order`. Toda compra lleva `stop_loss`, `targets` y un `reason` con la tesis. Si una orden vuelve con `violations`, ajustá (no la fuerces) y anotá el porqué.
10. `desk_add_note` (role `portfolio_manager`, kind `decision`) con un resumen de lo decidido.

## Pitfalls
- Comprar sin stop: el sistema lo rechaza, así que definí el stop antes de calcular el tamaño.
- Bajar un stop para "darle aire" a una posición perdedora: está prohibido y el sistema también lo rechaza.
- Concentrar todo en una sola idea: respetá el tope por posición aunque la convicción sea alta.
- Perseguir precio: si la candidata salió de su zona de compra, esperá. No subas la zona para entrar igual.
- Con 200–300 USD cada posición es chica y las comisiones pesan, así que no hagas trading de alta frecuencia.
- En IOL se operan CEDEARs enteros: el monto se redondea hacia abajo a unidades. Precios, stops y objetivos van en ARS. Preferí órdenes LIMIT en CEDEARs con poco volumen y no uses órdenes STOP (IOL no las tiene; los stops los maneja el desk).

## Verification
- `desk_account` muestra cada posición con stop y objetivos.
- `desk_trades` muestra las órdenes de la semana con motivo y estado `submitted` (o `simulated` en dry-run).
- El plan de la semana aparece en `desk_get_plan`.
