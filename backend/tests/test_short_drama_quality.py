"""Synthetic samples for automatic single-frame and continuity decisions."""

from base64 import b64decode
from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from app.agents.contracts import ShotContentV3
from app.domain.short_drama_prompts import connects_motion, motion_prompt, opening_state
from app.media.frame_quality import frame_defect
from app.media.validation import probe_generated_media


def strips(count, size, vertical=False):
    width, height = size
    frame = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(frame)
    for i in range(count):
        y = i * height // count
        draw.rectangle((3, y + 4, width - 4, y + height // count - 4), fill="#6495b5")
        draw.ellipse(
            (width // 4 + i, y + 10, width * 3 // 4, y + height // count - 15), fill="#fad548"
        )
    if vertical:
        frame = frame.transpose(Image.Transpose.TRANSPOSE)
    buf = BytesIO()
    frame.save(buf, format="JPEG", quality=87)
    return buf.getvalue()


@pytest.mark.parametrize("vertical", [True, False])
@pytest.mark.parametrize("count", [2, 3, 5])
def test_repeated_strips_with_jpeg_edges(count, vertical):
    with Image.open(BytesIO(strips(count, (720, 1280), vertical))) as image:
        assert frame_defect(image) == "PANELS"


def test_window_sky_borders_and_wrong_orientation():
    image = Image.new("RGB", (640, 360), "skyblue")
    image.paste("navy", (0, 210, 640, 360))
    image.paste("black", (315, 0, 325, 360))
    image.paste("black", (0, 175, 640, 185))
    assert frame_defect(image, (1280, 720)) is None
    assert frame_defect(image, (720, 1280)) == "ASPECT"
    image.paste("white", (0, 0, 640, 85))
    image.paste("white", (0, 275, 640, 360))
    assert frame_defect(image) == "BORDER"


@pytest.mark.parametrize(
    ("subject", "place"), [("小鹿", "林间"), ("女主厨", "后厨"), ("机器人", "空间站")]
)
def test_opening_differs_from_motion_and_only_connects_adjacent_actions(subject, place):
    first = moving_shot(subject, place)
    opening = opening_state(first, {}, drawn=True)
    assert subject in opening and place in opening and "逆光" in opening and "抬头" in opening
    assert all(text not in opening for text in ("五格", "走入门内", "秘密", "惊喜"))
    assert "抬头 → 走入门内" in motion_prompt(first, {})
    second = first.model_copy(
        update={
            "shot_no": 2,
            "performance": first.performance.model_copy(update={"continuity_from_shot": 1}),
        }
    )
    assert connects_motion(first, second)
    assert not connects_motion(first, second.model_copy(update={"scene_no": 2}))
    assert not connects_motion(first.model_copy(update={"transition_out": "fade"}), second)
    second.performance.continuity_mode = "ellipsis"
    assert not connects_motion(first, second)


def moving_shot(subject, place):
    return ShotContentV3(
        shot_no=1,
        scene_no=1,
        duration_ms=3000,
        characters=[subject],
        visual_description=f"五格漫画，{place}的逆光，然后走入门内，旁白：秘密",
        performance={
            "scene_purpose": "寻找",
            "narrative_purpose": "发现",
            "emotion_rhythm": "缓慢",
            "space_start": place,
            "space_end": place,
            "motion_requirement": "dynamic_required",
            "characters": [
                {
                    "character": subject,
                    "objective": "寻找",
                    "emotion_start": "期待",
                    "emotion_end": "惊喜",
                    "action_start": "抬头",
                    "action_end": "走入门内",
                    "position_start": "左边",
                    "position_end": "中间",
                    "eyeline_start": "向右",
                    "eyeline_end": "向前",
                }
            ],
        },
    )


def test_sandbox_extracts_real_end_pose_only_on_request():
    from test_short_drama_visuals import moving_clip

    clip = moving_clip(seconds=1, width=640, height=360, rate=12)
    ordinary = probe_generated_media(clip, "video/mp4", shot_video=True)
    checked = probe_generated_media(clip, "video/mp4", shot_video=True, capture_tail=True)
    pose = checked.pop("end_pose")
    assert checked == ordinary and pose["time_ms"] == 917
    with Image.open(BytesIO(b64decode(pose["jpeg"]))) as image:
        assert image.size == (640, 360)
        assert image.getpixel((40, 120))[0] < 20 and image.getpixel((220, 120))[0] > 220
