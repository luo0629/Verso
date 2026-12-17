"""Project a shot's opening state and motion into two distinct media requests."""

import re

from app.agents.contracts import ShotContent, ShotPerformance, motion_problem
from app.domain.art_styles import art_guidance
from app.domain.generation_prompts import fit_prompt_lines, format_visual_style_lines

FRAME_NEGATIVE = (
    "多格分镜，漫画分格边框，视频抽帧网格，画面文字，对白气泡，字幕，水印，Logo，"
    "纯白或纯色空白画面，构图残缺，主体仅露头顶"
)
DEFAULT_SHORT_DRAMA_NEGATIVE_PROMPT = (
    "写实摄影，实拍照片，纪录片质感，手机实拍，黑白摄影，" + FRAME_NEGATIVE
)
IMAGE_LEAD = "只绘制一个瞬间。一幅画占满整张画布，单一视点、一个连续背景，每个出场角色只出现一次。"
CORRECTIONS = {
    "FLAT": "以清晰的前景轮廓、中景主体与远景层次填满画布，保持可辨的色块对比。",
    "PANELS": "全画幅共用一条地平线、一个透视空间。只呈现起始姿态，背景连续延伸至四边。",
    "BORDER": "按指定画幅重新取景，场景延伸到画面四边，主体落在有效构图内。",
    "ASPECT": "按指定的画幅方向安排主体和背景，完整利用画布。",
    "STORYBOARD_INTENT": "严格采用项目规定的绘制技法、单幅构图、角色数量和起始动作。",
    "CHARACTER_APPEARANCE": "逐一还原角色标准轮廓、五官比例、体型与标志性配色。",
    "COSTUME": "严格复现本场角色服装的版型、配色及饰物。",
    "SCENE": "按场景设定重建固定布局、时段、光源和环境色。",
    "PROP": "还原关键物件的形状、材质、尺度和当前持有关系。",
    "ADJACENT_CONTINUITY": "严格按起始空间、朝向、视线和物件状态接续。",
}
SIZES = {"wide": "远景", "full": "全景", "medium": "中景", "close_up": "近景或细节特写"}
MOVES = {"static": "机位固定", "push_in": "缓慢推进", "pull_out": "缓慢拉远", "pan": "平稳摇摄"}
QUOTED = re.compile(r'“[^”]*”|"[^"]*"|「[^」]*」|『[^』]*』')
SPEECH = re.compile(r"(?:台词|对白|旁白|字幕|画外音|配音|独白|dialogue|voice.over)\s*[:：].*", re.I)
LABEL = re.compile(
    r"(?:第?\s*\d+\s*[场镜格]|(?:分镜|场次|镜头|画格|shot|scene|panel)\s*#?\d+)\s*[:：.、-]?", re.I
)
LAYOUT = re.compile(
    r"(?:[一二三四五六七八九十多\d]+格(?:漫画|图|分镜)?|九宫格|分镜(?:表|图)?|故事板"
    r"|抽帧网格|拼贴画|分屏|漫画页|连环画|对白气泡"
    r"|storyboard|comic strip|split.screen|collage|multi.panel)",
    re.I,
)
PHOTO = re.compile(
    r"(?:写实摄影|实拍照片|手机实拍|真人实拍|照片级写实|纪录片质感|摄影级|电影剧照|真人摄影|写实照片|photorealistic|live.action)",
    re.I,
)
NEXT_BEAT = re.compile(
    r"然后|随后|接着|紧接着|继而|最终|最后再|直到|转而|[，,；;。]\s*(?:再|又|并|走进|走到|拿起|看到|转身|露出)|\b(?:then|afterwards|finally)\b",
    re.I,
)


def frame_style(
    visual: dict, content: ShotContent | None = None, *, portrait: bool = False
) -> tuple[bool, str]:
    """Keep authored values in the composer and only project missing positive guidance."""
    fields = visual["fields"]
    medium = fields.get("art_style", "").strip().lower()
    guidance = visual.get("art_guidance")
    if guidance is None:
        guidance = art_guidance(visual, {}, {})
    drawn = (
        bool(guidance)
        or not medium
        or any(
            word in medium
            for word in (
                "动漫",
                "动画",
                "国漫",
                "手绘",
                "水墨",
                "赛璐璐",
                "插画",
                "漫画",
                "厚涂",
                "绘本",
                "漫剧",
                "条漫",
                "水彩",
                "油画",
                "卡通",
                "3d",
                "三维",
                "animation",
                "anime",
                "illustration",
            )
        )
    )
    missing = guidance.get("suggested_fields", {})
    if portrait:
        missing = {
            key: value
            for key, value in missing.items()
            if key in ("art_style", "line_style", "render_style")
        }
    lines = [LAYOUT.sub("", line) for line in format_visual_style_lines(missing)]
    if guidance and content and content.characters:
        lines.append(
            f"仅对本镜已有角色按类别应用：人物{guidance['people']}；动物{guidance['animals']}。"
            + guidance["expression"]
        )
    return drawn, "【统一绘制】\n" + "\n".join(lines) if lines else ""


def frame_negative(visual: dict, drawn: bool) -> str:
    missing = visual.get("art_guidance", {}).get("suggested_fields", {})
    base = DEFAULT_SHORT_DRAMA_NEGATIVE_PROMPT if drawn else FRAME_NEGATIVE
    return "\n".join(filter(None, (base, missing.get("prohibited"))))


def clean(text: str, *, drawn: bool = True) -> str:
    text = SPEECH.sub("", QUOTED.sub("", text))
    text = LAYOUT.sub("", LABEL.sub("", text))
    if drawn:
        text = PHOTO.sub("", text)
    return " ".join(text.split()).strip(" ，。；、：,;:-")


def clean_design(text: str, *, drawn: bool = True) -> str:
    """Keep character sheet fields and quoted names distinct from shot dialogue."""
    lines = []
    for line in text.splitlines():
        line = LAYOUT.sub("", LABEL.sub("", SPEECH.sub("", line)))
        if drawn:
            line = PHOTO.sub("", line)
        line = " ".join(line.split()).strip(" ，。；、：,;:-")
        if line:
            lines.append(line)
    return "\n".join(lines)


def opening(text: str, *, drawn: bool = True) -> str:
    value = clean(text, drawn=drawn)
    return NEXT_BEAT.split(value, maxsplit=1)[0].strip(" ，。；、,;")


def connects_motion(previous: ShotContent, current: ShotContent) -> bool:
    if current.shot_no != previous.shot_no + 1:
        return False
    if current.motion or previous.motion:
        return bool(
            current.motion
            and previous.motion
            and current.motion.continuity_mode == "continuous"
            and previous.motion.start != previous.motion.end
            and not motion_problem(previous, current)
        )
    prior = getattr(previous, "performance", None)
    now = getattr(current, "performance", None)
    if not (
        prior
        and now
        and previous.scene_no == current.scene_no
        and now.continuity_mode == "continuous"
        and now.continuity_from_shot == previous.shot_no
        and prior.motion_requirement == "dynamic_required"
        and previous.transition_out in {"cut", "none"}
    ):
        return False
    visible = set(current.characters)
    props = {item.asset.asset_id for item in now.props}
    return bool(
        prior.space_start != prior.space_end
        or any(
            actor.character in visible
            and (
                actor.action_start != actor.action_end or actor.position_start != actor.position_end
            )
            for actor in prior.characters
        )
        or any(
            prop.asset.asset_id in props
            and (prop.holder_start != prop.holder_end or prop.position_start != prop.position_end)
            for prop in prior.props
        )
    )


def opening_state(content: ShotContent, prop_names: dict[str, str], *, drawn: bool) -> str:
    performance: ShotPerformance | None = getattr(content, "performance", None)
    lines = []
    if performance:
        lines.append("空间：" + opening(performance.space_start, drawn=drawn))
        for actor in performance.characters:
            pose = (
                actor.position_start,
                actor.action_start,
                actor.emotion_start,
                actor.eyeline_start,
            )
            lines.append(
                actor.character + "：" + "，".join(opening(item, drawn=drawn) for item in pose)
            )
        for prop in performance.props:
            name = prop_names.get(prop.asset.asset_id) or "道具"
            lines.append(
                f"{name}：{prop.holder_start}，{opening(prop.position_start, drawn=drawn)}"
            )
    elif content.motion:
        lines.append("起点：" + opening(content.motion.start, drawn=drawn))
        if content.characters:
            lines.append("出场：" + "、".join(content.characters))
    else:
        if content.characters:
            lines.append("出场：" + "、".join(content.characters))
        for detail in content.character_details:
            details = (detail.action, detail.expression, detail.gaze)
            lines.append(
                detail.character + "：" + "，".join(opening(v, drawn=drawn) for v in details if v)
            )
    description = opening(content.visual_description, drawn=drawn)
    if (
        content.motion
        and content.motion.start != content.motion.end
        and content.motion.end in description
    ):
        description = ""
    if performance:
        # Older boards can describe an entire action in the opening sentence.
        endings = [(actor.action_start, actor.action_end) for actor in performance.characters]
        endings.extend((prop.position_start, prop.position_end) for prop in performance.props)
        endings.append((performance.space_start, performance.space_end))
        if any(start != end and end in description for start, end in endings):
            description = ""
    lines.insert(0, description)
    return fit_prompt_lines(lines, 4200)


def motion_prompt(
    content: ShotContent, prop_names: dict[str, str], *, guidance: dict | None = None
) -> str:
    lines = [
        "从首帧自然延续，保持原画风、线条与明暗、角色造型、光照、背景布局和物件身份。单一连续拍摄，动作落定后保持结束构图。",
        f"{SIZES[content.shot_size]}，{MOVES[content.camera_movement]}。",
    ]
    if guidance:
        lines.append(guidance["movement"])
    performance: ShotPerformance | None = getattr(content, "performance", None)
    if motion := content.motion:
        lines.extend(["起点：" + motion.start, "动作：" + motion.action, "落点：" + motion.end])
        if motion.continuity_mode == "continuous" and motion.continuity_notes:
            lines.append("接续：" + motion.continuity_notes)
    if performance:
        for actor in performance.characters:
            lines.append(
                f"{actor.character}：{actor.action_start} → {actor.action_end}；"
                f"位置 {actor.position_start} → {actor.position_end}；"
                f"视线 {actor.eyeline_start} → {actor.eyeline_end}；"
                f"神态 {actor.emotion_start} → {actor.emotion_end}"
            )
        for interaction in performance.interactions:
            lines.append(
                f"{interaction.actor}：{interaction.action}；{interaction.target}：{interaction.reaction}"
            )
        for prop in performance.props:
            name = prop_names.get(prop.asset.asset_id) or "道具"
            lines.append(
                f"{name}：{prop.holder_start}、{prop.position_start} → "
                f"{prop.holder_end}、{prop.position_end}"
            )
        lines.append(
            f"空间 {performance.space_start} → {performance.space_end}。"
            f"节奏：{performance.emotion_rhythm}"
        )
        if performance.continuity_mode == "continuous" and performance.continuity_notes:
            lines.append(performance.continuity_notes)
    if not content.motion and (not performance or not performance.characters):
        lines.append(content.visual_description)
    if not performance:
        lines.extend(
            f"{detail.character}：{detail.action}，{detail.expression}，{detail.gaze}"
            for detail in content.character_details
        )
        lines.append(content.notes)
    return fit_prompt_lines([clean(line, drawn=False) for line in lines if line], 5000)
