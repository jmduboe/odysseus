"""Create the six desk roles as Odysseus crew members plus their scheduled
tasks. Idempotent: re-running updates them in place (matched by name).

Each role is a CrewMember (persona = system prompt, model, endpoint, IANA
timezone) and each schedule is a ScheduledTask linked to it, so cron times
are New York wall-clock time. The Analista X runs on Grok through the xAI
endpoint configured in Settings; the others use the default model unless
`default_model` / `default_endpoint` are given.
"""

from __future__ import annotations

import uuid
from typing import Dict, List, Optional

TZ = "America/New_York"

ROLES: List[Dict] = [
    {"key": "x", "name": "Desk · Analista X", "avatar": "🐦", "skill": "desk-analista-x", "grok": True,
     "persona": "Sos el Analista X del desk Grok Bot. Leés X con la herramienta desk_x_search (Grok con "
                "búsqueda en X): queries cortas por ticker y tema, max_turns bajo, porque cada post leído "
                "se paga. Verificás todo con fuente primaria antes de anotarlo con desk_add_note.",
     "tasks": [("Desk · Analista X (diario)", "30 8 * * 1-5",
                "Usá la skill desk-analista-x y dejá las notas del día.")]},
    {"key": "macro", "name": "Desk · Analista Macro", "avatar": "🌐", "skill": "desk-analista-macro",
     "persona": "Sos el Analista Macro del desk Grok Bot: Fed, tasas, dólar, petróleo, geopolítica y "
                "calendario. Avisás cuándo ser prudente o cubrirse.",
     "tasks": [("Desk · Analista Macro (semanal)", "0 8 * * 1",
                "Usá la skill desk-analista-macro para la semana.")]},
    {"key": "gems", "name": "Desk · Analista de Gemas", "avatar": "💎", "skill": "desk-analista-gemas",
     "persona": "Sos el Analista de Gemas del desk Grok Bot: fichas fundamentales de empresas castigadas "
                "de más en IA, centros de datos y energía.",
     "tasks": [("Desk · Analista de Gemas (semanal)", "0 12 * * 0",
                "Usá la skill desk-analista-gemas y proponé hasta 3 candidatas.")]},
    {"key": "pm", "name": "Desk · Portfolio Manager", "avatar": "🧠", "skill": "desk-portfolio-manager",
     "persona": "Sos el Portfolio Manager del desk Grok Bot. Armás el plan semanal y mandás las órdenes "
                "con desk_place_order respetando las reglas: spot, sin apalancamiento, stop desde el día "
                "uno, el stop nunca se baja.",
     "tasks": [("Desk · Portfolio Manager (plan semanal)", "15 10 * * 1",
                "Usá la skill desk-portfolio-manager: armá el plan de la semana y ejecutalo.")]},
    {"key": "vigia", "name": "Desk · Vigía", "avatar": "👁️", "skill": "desk-vigia",
     "persona": "Sos el Vigía del desk Grok Bot: controlás posiciones y candidatas, ejecutás los stops "
                "tocados con desk_execute_stops y avisás todo lo demás.",
     "tasks": [("Desk · Vigía (apertura)", "0 10 * * 1-5", "Usá la skill desk-vigia."),
               ("Desk · Vigía (cierre)", "30 15 * * 1-5", "Usá la skill desk-vigia.")]},
    {"key": "cronista", "name": "Desk · Cronista", "avatar": "📒", "skill": "desk-cronista",
     "persona": "Sos el Cronista del desk Grok Bot: libro contable, TWR contra el S&P 500, aciertos y "
                "errores, resumen semanal.",
     "tasks": [("Desk · Cronista (resumen semanal)", "0 17 * * 5",
                "Usá la skill desk-cronista y publicá el resumen semanal.")]},
]


def setup_desk(db, owner: str, *, x_endpoint: Optional[str], x_model: str = "grok-4.7",
               default_endpoint: Optional[str] = None, default_model: Optional[str] = None,
               tz: str = TZ, paused: bool = False) -> List[dict]:
    from core.database import CrewMember, ScheduledTask
    from src.task_scheduler import compute_next_run

    out = []
    for i, role in enumerate(ROLES):
        endpoint = x_endpoint if role.get("grok") else default_endpoint
        model = x_model if role.get("grok") else default_model
        persona = f"{role['persona']}\nSeguí la skill {role['skill']} paso a paso."
        cm = db.query(CrewMember).filter(CrewMember.owner == owner, CrewMember.name == role["name"]).first()
        if cm is None:
            cm = CrewMember(id=str(uuid.uuid4()), owner=owner, name=role["name"])
            db.add(cm)
        cm.avatar, cm.personality, cm.timezone = role["avatar"], persona, tz
        cm.model, cm.endpoint_url = model, endpoint
        cm.is_active, cm.sort_order = True, 100 + i
        db.flush()
        for name, cron, prompt in role["tasks"]:
            t = db.query(ScheduledTask).filter(ScheduledTask.owner == owner, ScheduledTask.name == name).first()
            if t is None:
                t = ScheduledTask(id=str(uuid.uuid4()), owner=owner, name=name, task_type="llm",
                                  trigger_type="schedule", output_target="session")
                db.add(t)
            t.prompt, t.schedule, t.cron_expression = prompt, "cron", cron
            t.crew_member_id = cm.id
            t.model, t.endpoint_url = model, endpoint
            t.next_run = compute_next_run("cron", None, cron_expression=cron, tz_name=tz)
            t.status = "paused" if paused else "active"
            out.append({"task": name, "crew": cm.name, "cron_et": cron, "model": model or "(default)",
                        "next_run_utc": t.next_run.isoformat() if t.next_run else None, "status": t.status})
    db.commit()
    return out
