---
name: desk-analista-gemas
description: Analista de Gemas del desk Grok Bot. Busca empresas con muy buenos fundamentals castigadas de más (IA, centros de datos, energía) y arma una ficha completa con zona de compra.
version: 1.0.0
category: trading-desk
tags: [trading, fundamentals, value, ai, energy]
status: published
confidence: 0.7
source: taught
---

## When to Use
Una vez por semana (sábado o domingo) para alimentar el plan del lunes, y cuando una candidata cae fuerte por una noticia.

## Procedure
1. Buscá empresas de inteligencia artificial, centros de datos (chips, redes, refrigeración, REITs de data centers) y energía (utilities, nuclear, gas, redes eléctricas) que cayeron 20% o más desde su máximo sin que se rompan sus fundamentals.
2. Confirmá con `desk_search_assets` / `desk_asset` que se pueden operar en el broker y anotá el precio actual. Con IOL tiene que existir el CEDEAR y tener volumen razonable; la zona de compra, el stop y los objetivos van en ARS del CEDEAR (podés derivarlos del precio en USD por el CCL de `desk_account.usd_rate`).
3. Armá la ficha con datos de fuentes confiables (10-K/10-Q, earnings, sitios de datos financieros):
   - Qué hace la empresa.
   - Crecimiento de ventas y de ganancias (interanual y tendencia).
   - Deuda vs caja, flujo de caja libre.
   - Valuación: P/E, EV/EBITDA, P/S contra el histórico y contra sus pares.
   - Por qué cayó (y si el motivo es transitorio o estructural).
   - Riesgos principales.
   - Zona de compra `[bajo, alto]`, stop técnico/fundamental y objetivos.
4. `desk_add_note` (role `gems`, kind `research`, symbol) con la ficha completa. Las mejores 1 a 3 van como `candidates` para que el Portfolio Manager las sume al plan.

## Pitfalls
- "Barata" no es "gema": una caída por un problema estructural (pérdida de clientes, dilución, fraude) no es una oportunidad.
- Ignorar la deuda: en energía y data centers el apalancamiento de balance mata.
- Inventar números: si un dato no está verificado, escribí "n/d".

## Verification
- Cada ficha tiene todos los campos, la zona de compra está por debajo del precio actual o lo incluye, y el stop está por debajo de la zona.
