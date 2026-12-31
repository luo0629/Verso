"""Exercise private domain tool discovery, calls and permission checks over signed HTTP."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from test_agent_model import model_service as model_service
from test_collaboration import register
from test_director_workflow import script
from test_harness_tools import grant, invocation, settle_calls
from test_internal_harness_control import Control, prepare, signed
from test_visual_bible import edit

from app.application.agent_runtime_state import scope_for_run
from app.application.agent_tools import (
    AgentToolRegistry,
    available_agent_tools,
    grant_agent_tools,
)
from app.application.harness_tools import declaration
from app.application.shared_agent_reads import (
    grant_professional_agent_tools,
    with_project_reads,
)
from app.domain.agent_state import initial_agent_state, transition_agent_step
from app.domain.agent_tools import AgentToolGrantRequest
from app.persistence.models import (
    AgentToolInvocation,
    DependencyManifest,
    Episode,
    Project,
    Script,
    WorkflowRun,
)

READ_SCRIPT = "verso_read_content"
READ_VISUAL = "verso_read_visual_references"
PREVIEW_IMPACT = "verso_preview_change_impact"


def active_run(db, episode, workflow_type, stage):
    db_episode = db.get(Episode, UUID(episode["id"]))
    project = db.get(Project, db_episode.project_id)
    identity = uuid4().hex
    run = WorkflowRun(
        episode_id=db_episode.id,
        workflow_type=workflow_type,
        status="RUNNING",
        trace_id=identity,
        idempotency_key=identity,
        request_fingerprint=identity,
        input_json={},
    )
    db.add(run)
    db.flush()
    scope = scope_for_run(run, db_episode.project_id)
    run.agent_state_json = transition_agent_step(
        initial_agent_state(scope), scope, expected_revision=0, step_id=stage, target="RUNNING"
    ).model_dump(mode="json")
    return run, db_episode, project.owner_id


def test_removed_tool_routes(client):
    for method in ("GET", "POST", "DELETE"):
        assert client.request(method, "/internal/mcp").status_code == 404
    for method in ("GET", "POST"):
        assert client.request(method, "/api/mcp", headers={"Authorization": ""}).status_code == 404
    register(client)
    for method in ("GET", "POST"):
        assert client.request(method, "/api/mcp").status_code == 404


@pytest.mark.parametrize(
    ("role", "workflow_type", "stage", "expected"),
    [
        (
            "producer",
            "producer",
            "producer",
            {"read_production_status", "read_review_evidence", "preview_change_impact"},
        ),
        (
            "screenwriter",
            "story_outline",
            "outline",
            {"read_content", "query_story_facts"},
        ),
        (
            "screenwriter",
            "script_storyboard",
            "script",
            {"read_content", "query_story_facts", "preview_change_impact"},
        ),
        (
            "screenwriter",
            "script_rewrite",
            "rewrite",
            {"read_content", "query_story_facts", "preview_change_impact"},
        ),
        (
            "director",
            "storyboard",
            "storyboard",
            {
                "read_content",
                "query_story_facts",
                "read_shot_context",
                "read_visual_references",
                "preview_change_impact",
            },
        ),
        (
            "art_director",
            "art_proposal",
            "storyboard",
            {"read_content", "read_shot_context", "read_visual_references"},
        ),
        (
            "continuity_reviewer",
            "continuity_review",
            "storyboard",
            {
                "read_content",
                "query_story_facts",
                "read_shot_context",
                "read_visual_references",
                "read_review_evidence",
            },
        ),
    ],
)
def test_runtime_discovers_only_domain_tools_granted_to_role_and_stage(
    client, episode, role, workflow_type, stage, expected
):
    with client.app.state.session_factory.begin() as db:
        run, _, actor = active_run(db, episode, workflow_type, stage)
        registry = AgentToolRegistry()
        grant = AgentToolGrantRequest(run_id=run.id, agent_name=role, allowed_tools=[])
        grant_professional_agent_tools(db, grant, actor, registry)
        registry = with_project_reads(registry)
        definitions = available_agent_tools(db, registry, run.id, role, actor, stage)
        declarations = [declaration(t) for t in definitions]
        assert {tool["name"] for tool in declarations} == {f"verso_{name}" for name in expected}
        assert all(tool["inputSchema"]["additionalProperties"] is False for tool in declarations)

        for tool in declarations:
            assert (
                tool["kind"] == "project_read"
                and tool["outputSchema"]["additionalProperties"] is True
            )
            assert tool["deduplicateReads"] == (
                tool["name"] in {READ_SCRIPT, "verso_read_shot_context"}
            )
        kept = declarations[0]["name"]
        grant_agent_tools(db, grant.model_copy(update={"allowed_tools": [kept]}), actor, registry)
        definitions = available_agent_tools(db, registry, run.id, role, actor, stage)
        assert [declaration(t)["name"] for t in definitions] == [kept]


def test_private_tools_check_agent_scope_and_return_read_only_evidence(
    client, episode, model_service
):
    episode_id = episode["id"]
    project_id = episode["project_id"]
    prefix = f"/api/v1/episodes/{episode_id}"
    approved = script(client, prefix)
    draft = script(client, prefix, version=1, approve=False)
    other_episode = client.post(
        f"/api/v1/projects/{project_id}/episodes", json={"episode_no": 2, "title": "第二集"}
    )
    assert other_episode.status_code == 201, other_episode.text
    other_episode_id = other_episode.json()["id"]
    other_script = script(client, f"/api/v1/episodes/{other_episode_id}")
    bible = edit(client, {"id": project_id}, art_style="水彩")
    assert bible.status_code == 201, bible.text

    names = (READ_SCRIPT, READ_VISUAL, PREVIEW_IMPACT)
    request = {"episode_id": episode_id, "version_id": approved["id"], "scene_no": 1}
    scope = prepare(client, episode, tools=names)
    grant(client, scope, list(names))
    control = Control(client, scope)
    control.claim()

    turn = 0

    def call_tool(name, args):
        nonlocal turn
        call = invocation(name, args, f"call-{turn}")
        settle_calls(control, [call], turn)
        response = control.send("invoke-tool", **call)
        assert response.status_code == 200, response.text
        turn += 1
        assert (
            control.send("state", "PUT", state={"turn": turn, "binding": "a" * 64}).status_code
            == 204
        )
        return response.json()

    def counts():
        with client.app.state.session_factory() as db:
            return tuple(
                db.scalar(select(func.count()).select_from(m))
                for m in (Script, DependencyManifest, AgentToolInvocation)
            )

    tools = control.send("tool-catalog").json()["tools"]
    before = counts()
    denied = call_tool("verso_read_production_status", {})
    assert denied["isError"] and denied["details"]["code"] == "AGENT_NOT_ALLOWED"
    assert {t["name"] for t in tools} == set(names)
    assert all(
        t["kind"] == "project_read"
        and t["inputSchema"]["additionalProperties"] is False
        and t["outputSchema"]
        for t in tools
    )

    script_result = call_tool(READ_SCRIPT, request)
    assert not script_result["isError"]
    data = script_result["details"]["data"]
    assert data["version_id"] == approved["id"]
    assert [scene["scene_no"] for scene in data["content"]["scenes"]] == [1]
    assert len(data["content_sha256"]) == 64

    visual = call_tool(READ_VISUAL, {"project_id": project_id, "version_id": bible.json()["id"]})
    assert not visual["isError"]
    fields = visual["details"]["data"]["visual_bible"]["fields"]
    assert fields["art_style"] == "水彩"

    impact = call_tool(PREVIEW_IMPACT, {"project_id": project_id, "version_id": approved["id"]})
    assert not impact["isError"]
    assert impact["details"]["data"]["source_asset_version_id"] == approved["id"]

    for query, code in (
        ({**request, "version_id": draft["id"]}, "CONTENT_NOT_APPROVED"),
        ({**request, "actor": "service-owner"}, "INVALID_ARGUMENTS"),
        ({**request, "version_id": other_script["id"]}, "NOT_FOUND"),
        (
            {
                "episode_id": other_episode_id,
                "version_id": other_script["id"],
            },
            "NOT_FOUND",
        ),
    ):
        error = call_tool(READ_SCRIPT, query)
        assert error["isError"] and error["details"]["code"] == code

    for token in (
        "invalid",
        scope.model_copy(update={"agent_name": "producer"}),
        scope.model_copy(update={"stage": "script_review"}),
    ):
        assert signed(
            client,
            token,
            f"/internal/harness/loops/{control.loop}/tool-catalog",
            {"loopId": control.loop, "leaseId": control.lease},
            lease=control.lease,
        ).status_code in (401, 403)
    # Read-only calls leave assets and evidence untouched. Each admitted call has a durable audit.
    assert counts() == (*before[:2], before[2] + 7)
