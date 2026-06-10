"""Pipeline state management — tracks feature progress across steps."""

import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent.parent
SPECS_DIR = ROOT / "specs"
SPECS_DIR.mkdir(parents=True, exist_ok=True)

STEPS = ["spec", "develop", "test_create", "test_run", "done"]


class Pipeline:
    def __init__(self, slug: str):
        self.slug = slug
        self._path = SPECS_DIR / f"{slug}-pipeline.json"
        self._state = self._load()

    def _load(self) -> dict:
        if self._path.exists():
            return json.loads(self._path.read_text())
        return {
            "slug": self.slug,
            "step": "spec",
            "dev_cycles": 0,
            "blocked": False,
            "history": [],
        }

    def save(self):
        self._path.write_text(json.dumps(self._state, indent=2))

    @property
    def step(self) -> str:
        return self._state["step"]

    @step.setter
    def step(self, value: str):
        self._state["step"] = value
        self.save()

    @property
    def dev_cycles(self) -> int:
        return self._state["dev_cycles"]

    @property
    def base_branch(self) -> str:
        return self._state.get("base_branch", "")

    @base_branch.setter
    def base_branch(self, value: str):
        self._state["base_branch"] = value
        self.save()

    def increment_dev_cycles(self):
        self._state["dev_cycles"] += 1
        self.save()

    def reset_dev_cycles(self):
        self._state["dev_cycles"] = 0
        self.save()

    def record(self, step: str, status: str, notes: str = ""):
        self._state["history"].append({
            "step": step,
            "status": status,
            "notes": notes,
            "ts": datetime.now().isoformat(),
        })
        self.save()

    def blocker_path(self) -> Path:
        return SPECS_DIR / f"{self.slug}-blocker.md"

    def spec_path(self) -> Path:
        return SPECS_DIR / f"{self.slug}.md"
