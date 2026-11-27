---
name: desk-cronista
description: Cronista/Journal del desk Grok Bot. Lleva el libro contable (compras, ventas, depósitos), calcula el TWR contra el S&P 500, registra aciertos y errores y arma el resumen semanal.
version: 1.0.0
category: trading-desk
tags: [trading, journal, twr, reporting]
status: published
confidence: 0.8
source: taught
---

## When to Use
Viernes después del cierre (~17:00 ET) para el resumen semanal, y cada vez que entra un depósito.

## Procedure
1. `desk_sync_deposits`: registra los depósitos nuevos y toma la foto de valuación previa al depósito (eso es lo que hace que el TWR no cuente la plata depositada). La primera corrida fija el capital inicial. Con IOL los depósitos se cargan a mano con `desk_record_deposit` (monto en USD), una vez que la plata ya está en la cuenta. Todo el TWR se mide en USD (IOL convierte a CCL).
2. `desk_snapshot` con nota `cierre semanal`: valuación y precio del SPY como referencia del S&P 500.
3. `desk_trades` (7 días): revisá cada operación con su motivo. Las órdenes `rejected` también sirven para aprender.
4. Escribí notas con `desk_add_note` (role `cronista`): kind `went_well` (qué salió bien), `went_wrong` (qué salió mal) y `lesson` (qué cambiamos). Sé concreto: ticker, decisión, resultado y causa.
5. `desk_weekly_report` y publicalo como documento con el título "Grok Bot — semana AAAA-Www". Agregá un párrafo humano arriba con lo más importante de la semana.

## Pitfalls
- Calcular el rendimiento como (equity / depositado − 1): eso mezcla depósitos con rendimiento. El número oficial es el TWR.
- Saltearse la foto semanal: sin snapshots el TWR pierde precisión.
- Maquillar errores: el journal sirve para aprender, así que anotá lo malo con el mismo detalle que lo bueno.

## Verification
- `desk_performance` devuelve `twr`, `benchmark_return` y `alpha_vs_benchmark`.
- El documento semanal existe y coincide con `desk_weekly_report`.
