---
name: desk-vigia
description: Vigía del desk Grok Bot. Controla dos veces por día cada posición y la lista de candidatas; avisa stops, objetivos, zonas de compra y noticias que cambian la tesis, y ejecuta los stops tocados.
version: 1.0.0
category: trading-desk
tags: [trading, monitoring, stops, alerts]
status: published
confidence: 0.8
source: taught
---

## When to Use
Dos veces por día hábil: después de la apertura (~10:00 ET) y antes del cierre (~15:30 ET).

## Procedure
1. `desk_watch`: devuelve alertas `stop_hit`, `near_stop`, `target_hit`, `missing_stop` e `in_buy_zone`.
2. Si hay `stop_hit`: corré `desk_execute_stops` de inmediato. El stop se respeta sin discusión.
3. Si hay `missing_stop`: avisá urgente al Portfolio Manager (nota kind `alert`). Ninguna posición puede quedar sin stop.
4. Si hay `target_hit`: avisá para que el Portfolio Manager decida si toma ganancia parcial y sube el stop.
5. Si hay `in_buy_zone`: avisá con precio, zona y tesis de la candidata.
6. Buscá noticias del día sobre cada posición con `desk_news` (symbol, days 1) (resultados, guidance, regulación, demandas, downgrades). Si alguna rompe la tesis, avisá aunque el precio todavía no se haya movido.
7. `desk_add_note` (role `vigia`, kind `alert`) por cada alerta relevante. Si no hubo novedades, una sola nota "sin novedades" con equity y caja.

## Pitfalls
- No ejecutar un stop "porque seguro rebota": el stop no se discute.
- Mover stops por tu cuenta: el Vigía solo ejecuta stops tocados y avisa. Las decisiones las toma el Portfolio Manager.
- Alertas sin precio ni nivel: siempre incluí precio actual y nivel de referencia.

## Verification
- Hay una nota `alert` por cada corrida, y `desk_trades` muestra la venta si se ejecutó un stop.
