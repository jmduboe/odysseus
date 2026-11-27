#!/usr/bin/env python3
"""Install the six trading-desk role skills into Odysseus.

    python scripts/trading_desk_install_skills.py --owner admin

Skills are owner-scoped, so pass the Odysseus username that will run the
desk (default: admin). Re-running skips skills that are already installed.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.constants import DATA_DIR  # noqa: E402
from services.memory.skills import SkillsManager  # noqa: E402
from services.memory.skill_format import Skill  # noqa: E402

SKILLS_SRC = ROOT / "integrations" / "trading_desk" / "skills"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--owner", default="admin", help="Odysseus username that owns the skills")
    args = ap.parse_args()

    mgr = SkillsManager(DATA_DIR)
    installed = {s["name"] for s in mgr.load(args.owner)}
    for md in sorted(SKILLS_SRC.glob("*/SKILL.md")):
        text = md.read_text(encoding="utf-8")
        name = Skill.from_markdown(text).name
        if name in installed:
            print(f"skip   {name} (already installed)")
            continue
        sk = mgr.import_bundle_from_files({"SKILL.md": text}, owner=args.owner, category="trading-desk")
        print(f"added  {sk['name']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
