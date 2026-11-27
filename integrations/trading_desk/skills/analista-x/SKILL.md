---
name: desk-analista-x
description: Analista X del desk Grok Bot. Lee X a diario buscando noticias, rumores con fuente y lo que dicen las mejores cuentas de inversión; verifica todo antes de pasarlo al plan.
version: 1.0.0
category: trading-desk
tags: [trading, x, twitter, sentiment, news]
status: published
confidence: 0.6
source: taught
---

## When to Use
Una vez por día hábil, antes de la apertura del mercado (por ejemplo 8:30 ET), y cuando el Vigía pida contexto sobre un movimiento raro de una posición.

## Procedure
1. Empezá gratis: `desk_news` por cada ticker de la cartera y de las candidatas (Google News, Yahoo Finance, filings de la SEC). Después, solo para lo que valga la pena confirmar o medir el pulso, buscá en X con `desk_x_search` (Grok con búsqueda nativa en X) sobre los tickers de la cartera y de las candidatas (`desk_account`, `desk_get_plan`) y sobre los temas del desk: inteligencia artificial, centros de datos, semiconductores y energía. Usá `from_date` de ayer, queries concretas y `max_turns` 2–3: cada post leído se paga. Para seguir cuentas puntuales, pasá `handles`.
2. Detectá narrativas que todavía no se reflejaron en el precio, cambios de opinión del mercado sobre un sector y empresas que empiezan a sonar.
3. VERIFICÁ cada dato antes de usarlo: buscá la fuente primaria (comunicado de la empresa, filing en la SEC, medio serio, transcript). Si no hay fuente, marcalo como `rumor_sin_fuente` y no lo pases como dato.
4. Con `desk_asset` chequeá si el precio ya se movió (si ya subió fuerte, el tema probablemente ya está en precio).
5. `desk_add_note` (role `x_analyst`, kind `x`, symbol si aplica) con: tesis o noticia, fuente verificada (link), si está en precio o no, y nivel de confianza.

## Pitfalls
- Pasar un tweet viral como hecho. Sin fuente primaria no entra al plan.
- Cuentas que pumpean small caps o hacen "pump & dump": descartalas.
- Confundir volumen de menciones con calidad: importa quién lo dice y con qué evidencia.
- Queries amplias tipo "mercado hoy": traen cientos de posts y cuestan caro. Siempre ticker, tema o cuenta, y fecha.

## Verification
- Cada nota `x` del día trae un link de fuente o la marca `rumor_sin_fuente`.
