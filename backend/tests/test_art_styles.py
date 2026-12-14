"""Isolated regressions for art direction and authorized image selection."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from test_asset_selection import choose, current
from test_assets import create
from test_generation_video_inputs import first_frame
from test_shot_production import create_shot, production
from test_storyboard_table import board_fixture

from app.agents.contracts import ShotContent
from app.application.shot_references import choose_references, style_source, visible_designs
from app.application.visual_bible import production_style
from app.domain.art_styles import STYLES, art_guidance, match_story
from app.domain.short_drama_prompts import frame_style, motion_prompt, opening
from app.domain.visual_bible import VisualFields
from app.persistence.models import Project, StoredFile, Storyboard


@pytest.mark.parametrize(
    ("brief", "summary", "expected"),
    [
        ({}, "旅人抵达小镇", "guoman"),
        ({"target_audience": "学龄前儿童"}, "小羊侦探的悬疑故事", "storybook"),
        ({"genre": "仙侠"}, "未来城市的失踪案", "fantasy"),
        ({}, "山水之间的江湖侠客", "ink"),
        ({}, "霓虹都市里的仿生人", "cyber"),
        ({}, "调查一桩诡异失踪案", "noir"),
        ({}, "职场甜宠", "urban"),
        ({}, "搞笑萌宠喜剧", "chibi"),
        ({}, "怀旧年代剧", "retro"),
        ({}, "青春校园社团", "cel"),
        ({}, "唯美梦境", "paint"),
        ({}, "3D 立体动画", "cinematic"),
    ],
)
def test_story_style(brief, summary, expected):
    assert match_story(brief, {"summary": summary}).key == expected


def test_style_catalog_and_project_creation(client):
    catalog = client.get("/api/v1/art-styles").json()
    assert len(catalog) == len({row["key"] for row in catalog}) == 12
    shot = ShotContent(shot_no=1, scene_no=1, duration_ms=4000, visual_description="雨巷里的人物")
    for style, row in zip(STYLES, catalog, strict=True):
        assert row["values"] == style.fields().model_dump() and all(row["values"].values())
        visual = {"fields": row["values"], "locked_fields": []}
        guidance = art_guidance(visual, {"genre": "仙侠"}, {})
        assert guidance["style"] == style.label and not guidance["suggested_fields"]
        assert style.movement in motion_prompt(shot, {}, guidance=guidance)
        assert frame_style(visual)[0]
    response = client.post(
        "/api/v1/projects", json={"name": "窗外", "visual_fields": catalog[4]["values"]}
    )
    assert response.status_code == 201, response.text
    project = response.json()
    saved = client.get(f"/api/v1/projects/{project['id']}/visual-bible").json()
    assert saved["version_no"] == 1 and saved["fields"] == catalog[4]["values"]
    assert "visual_fields" not in project
    before = client.get("/api/v1/projects").json()
    assert (
        client.post(
            "/api/v1/projects", json={"name": "无效", "visual_fields": {"art_style": ""}}
        ).status_code
        == 422
    )
    assert client.get("/api/v1/projects").json() == before


def test_custom_media_and_locked_blanks():
    for medium in ("绘本式厚涂漫剧", "水墨", "电影感 3D 动画", "木版手绘"):
        visual = {"fields": {"art_style": medium}, "locked_fields": []}
        drawn, prompt = frame_style(visual)
        assert drawn and "赛璐璐" not in prompt
        assert opening("实拍照片，四格漫画，树下的小鹿", drawn=drawn) == "树下的小鹿"
    assert not frame_style({"fields": {"art_style": "真人实拍"}, "locked_fields": []})[0]
    visual = {"fields": VisualFields(palette="赤金").model_dump(), "locked_fields": ["lighting"]}
    guidance = art_guidance(visual, {}, {"scenes": [{"action": "少侠御剑穿过秘境"}]})
    assert guidance["style"] == "国风玄幻"
    assert not {"lighting", "palette"}.intersection(guidance["suggested_fields"])
    visual["locked_fields"].append("art_style")
    assert not art_guidance(visual, {}, {})


def test_selected_style_scoped_frozen_and_bounded(client, episode):
    _, board, _ = board_fixture(client, episode)
    project_id = UUID(episode["project_id"])
    run_id = uuid4()

    def select_style(name):
        asset = create(client, str(project_id), "STYLE", name)
        _, version, _ = first_frame(client, str(project_id), asset=asset)
        response = choose(client, current(client, asset), version)
        assert response.status_code == 200, response.text
        return UUID(version["id"])

    chosen = select_style("雨天")
    _, page = production(client, episode, board)
    assert page["shots"][0]["request"]["inputs"][-1]["source_asset_version_id"] == str(chosen)
    factory = client.app.state.session_factory
    with factory.begin() as db:
        project = db.get(Project, project_id)
        target = db.get(Storyboard, UUID(board["id"]))
        frozen = production_style(db, project, run_id, board=target)
        assert frozen["style_reference"] == str(chosen)
    select_style("晴天")
    with factory.begin() as db:
        project = db.get(Project, project_id)
        target = db.get(Storyboard, UUID(board["id"]))
        assert production_style(db, project, None, board=target)["style_reference"] is None
        assert production_style(db, project, run_id, board=target) == frozen
        source = style_source(db, project_id, target, frozen)
        shot = ShotContent(shot_no=1, scene_no=1, duration_ms=4000, visual_description="雨巷")
        args = (db, project_id, target, shot, [source])
        assert choose_references(*args, 0) == []
        picked = choose_references(*args, 1)
        assert (
            picked[0].dependency_type == "REFERENCE_DEPENDENCY"
            and picked[0].source_asset_version_id == chosen
        )
        frame, tail = uuid4(), uuid4()
        refs = choose_references(*args, 2, frame, tail)
        assert refs[0].selectors == [f"motion-end:{tail}"] and refs[1] == picked[0]
        file = db.scalar(select(StoredFile).where(StoredFile.asset_version_id == chosen))
        with db.no_autoflush:
            file.rights_confirmed = False
            assert choose_references(*args, 1) == []
            db.expire(file)


@pytest.mark.parametrize("supported", [False, True])
def test_real_shot_style_delivery(client, settings, supported):
    from test_collaboration import create_episode, create_project
    from test_model_services import account
    from test_native_media_integration import body_for, configure

    from app.application.generation_video_inputs import load_video_images
    from app.persistence.models import DependencyManifest, GenerationJob, ModelService

    account(client)
    configure(client, settings, protocol="seedream")
    project = create_project(client)
    episode = create_episode(client, project)
    _, board, _ = board_fixture(client, episode)
    asset = create(client, project["id"], "STYLE", "青色水墨样张")
    _, version, data = first_frame(client, project["id"], asset=asset)
    assert choose(client, current(client, asset), version).status_code == 200
    factory = client.app.state.session_factory
    if supported:
        with factory.begin() as db:
            saved = db.scalar(select(ModelService).where(ModelService.kind == "image"))
            saved.verified_capabilities = {"max_reference_images": 1}
    _, page = production(client, episode, board)
    shot = page["shots"][0]
    spec = body_for(client, project["id"])["spec"]
    for field in ("model", "model_config_version", "provider"):
        shot["request"]["spec"][field] = spec[field]
    response = create_shot(client, project["id"], shot)
    assert response.status_code == 201, response.text
    with factory() as db:
        job = db.get(GenerationJob, UUID(response.json()["id"]))
        frozen = db.get(DependencyManifest, job.input_manifest_id).snapshot_json
        assert "青色水墨样张" in frozen["context"]["generation"]["prompt"]
        images = load_video_images(db, job, frozen)
        assert [image.data for image in images] == ([data] if supported else [])


def test_directory_designs_follow_the_shot():
    shot = ShotContent(
        shot_no=1,
        scene_no=2,
        duration_ms=4000,
        characters=["小安"],
        visual_description="小安握着红伞",
    )
    designs = [
        {"name": "小安", "kind": "CHARACTER"},
        {"name": "老林", "kind": "CHARACTER"},
        {"name": "老家", "kind": "SCENE", "scene_numbers": [1]},
        {"name": "小巷", "kind": "SCENE", "scene_numbers": [2]},
        {"name": "红伞", "kind": "PROP"},
        {"name": "折扇", "kind": "PROP"},
    ]
    assert [item["name"] for item in visible_designs(shot, designs)] == ["小安", "小巷", "红伞"]
