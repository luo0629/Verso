"""Project a shot's opening state and motion into two distinct media requests."""

import re

from app.agents.contracts import ShotContent, ShotPerformance

STYLE_DEFAULTS = {
    "art_style": "高品质二维国漫动画，手绘角色造型与分层绘制的环境，轮廓和比例鲜明稳定",
    "line_style": "干净流畅的手绘线条，轮廓粗细随远近变化",
    "render_style": "赛璐璐平涂，清晰的明暗分区与克制高光，统一环境色",
    "composition": "一个视点下的连续空间，背景延伸至四边，主体按景别自然取景",
}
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
    r"(?:写实摄影|实拍照片|手机实拍|真人实拍|照片级写实|纪录片质感|摄影级|电影剧照|photorealistic|live.action)",
    re.I,
)
NEXT_BEAT = re.compile(
    r"然后|随后|接着|紧接着|继而|最终|最后再|直到|转而|[，,；;。]\s*(?:再|又|并|走进|走到|拿起|看到|转身|露出)|\b(?:then|afterwards|finally)\b",
    re.I,
)


def clean(text: str, *, drawn: bool = True) -> str:
    text = SPEECH.sub("", QUOTED.sub("", text))
    text = LAYOUT.sub("", LABEL.sub("", text))
    if drawn:
        text = PHOTO.sub("", text)
    return " ".join(text.split()).strip(" ，。；、：,;:-")


def opening(text: str, *, drawn: bool = True) -> str:
    value = clean(text, drawn=drawn)
    return NEXT_BEAT.split(value, maxsplit=1)[0].strip(" ，。；、,;")


def connects_motion(previous: ShotContent, current: ShotContent) -> bool:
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
    else:
        if content.characters:
            lines.append("出场：" + "、".join(content.characters))
        for detail in content.character_details:
            details = (detail.action, detail.expression, detail.gaze)
            lines.append(
                detail.character + "：" + "，".join(opening(v, drawn=drawn) for v in details if v)
            )
    description = opening(content.visual_description, drawn=drawn)
    if performance:
        # Older boards can describe an entire action in the opening sentence.
        endings = [(actor.action_start, actor.action_end) for actor in performance.characters]
        endings.extend((prop.position_start, prop.position_end) for prop in performance.props)
        endings.append((performance.space_start, performance.space_end))
        if any(start != end and end in description for start, end in endings):
            description = ""
    lines.insert(0, description)
    return "\n".join(line for line in lines if line)[:4200]


def motion_prompt(content: ShotContent, prop_names: dict[str, str]) -> str:
    lines = [
        "从输入画面自然延续，保持角色造型、光照、背景布局和物件身份。单一连续拍摄。",
        f"{SIZES[content.shot_size]}，{MOVES[content.camera_movement]}。",
    ]
    performance: ShotPerformance | None = getattr(content, "performance", None)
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
    if not performance or not performance.characters:
        lines.append(content.visual_description)
    if not performance:
        lines.extend(
            f"{detail.character}：{detail.action}，{detail.expression}，{detail.gaze}"
            for detail in content.character_details
        )
        lines.append(content.notes)
    return "\n".join(clean(line, drawn=False) for line in lines if line)[:5000]
