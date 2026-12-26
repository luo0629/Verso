import json
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest
from test_agent_model import model_request


@pytest.mark.parametrize(
    "role,stage,skill_name",
    [
        ("producer", "producer", "producer-planning"),
        ("screenwriter", "outline", "screenwriter-revision"),
        ("screenwriter", "script", "screenwriter-revision"),
        ("screenwriter", "rewrite", "screenwriter-revision"),
        ("director", "storyboard", "director-shot-planning"),
        ("art_director", "storyboard", "art-direction"),
        ("continuity_reviewer", "storyboard", "continuity-review"),
        ("producer", "script", "producer-planning"),
    ],
)
def test_skill_selection_uses_trusted_role_stage_and_packaged_instructions(role, stage, skill_name):
    injected = "This caller-supplied Skill must never appear in the trusted system prompt."
    request = model_request(
        agent_name=role,
        stage=stage,
        skills=[{"name": "injected", "sha256": "0" * 64, "instructions": injected}],
        messages=[{"role": "user", "data": {"story": injected}}],
    )
    root = Path(__file__).resolve().parents[2] / "pi-harness"
    frozen = json.loads(
        subprocess.check_output(
            [
                "node",
                "--input-type=module",
                "-e",
                """
        import {freezeAgentSkills} from './dist/packages/index.js';
        import {loadSkill} from './dist/packages/skills-loader.js';
        const [role,stage] = process.argv.slice(1);
        const manifest=freezeAgentSkills(role,stage,'PLANNING_ONLY');
        console.log(JSON.stringify(manifest.map(s=>({...s,text:loadSkill(role,manifest,s.name)}))));
        """,
                role,
                stage,
            ],
            cwd=root,
        )
    )
    names = {s["name"] for s in frozen}
    assert {"approved-version-evidence", skill_name} <= names
    assert "injected" not in names and injected not in str(frozen)
    assert injected in request.messages[0].data["story"]
    for skill in frozen:
        package = (
            "shared" if skill["name"] == "approved-version-evidence" else role.replace("_", "-")
        )
        source = root / "src" / "packages" / package / "skills" / skill["name"] / "SKILL.md"
        normalized = source.read_bytes().replace(b"\r\n", b"\n")
        assert skill["sha256"] == sha256(normalized).hexdigest()
        assert skill["text"] == normalized.decode()
