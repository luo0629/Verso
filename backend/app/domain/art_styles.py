"""Shared art direction for the Visual Bible, storyboarding and shot production."""

from dataclasses import dataclass

from app.domain.visual_bible import VisualFields


@dataclass(frozen=True, kw_only=True)
class ArtStyle:
    key: str
    label: str
    cues: tuple[str, ...]
    medium: str
    lines: str
    people: str
    animals: str
    expression: str
    rendering: str
    palette: str
    lighting: str
    background: str
    composition: str
    movement: str
    prohibited: str

    def fields(self) -> VisualFields:
        return VisualFields(
            art_style=f"{self.medium}，{self.background}",
            line_style=self.lines,
            render_style=self.rendering,
            palette=self.palette,
            lighting=self.lighting,
            composition=self.composition,
            prohibited=self.prohibited,
            negative_prompt="禁止画面内出现任何文字、对白气泡、漫画分格边框、字幕、水印、Logo、重复主体或实拍照片",
        )


STYLES = (
    ArtStyle(
        key="guoman",
        label="国漫 2D 精致动画",
        cues=("国漫", "二维动画"),
        medium="精品二维国漫动画",
        lines="清晰细腻的二次元动漫线稿，轮廓干净利落",
        people="按年龄定头身比，眉眼间距与发束轮廓固定",
        animals="保留物种骨架、口鼻和爪形，花纹落在固定关节",
        expression="眉弓、眼睑和嘴角配合，情绪先从视线起",
        rendering="统一赛璐璐动画平涂结合细腻光影层次，色彩干净通透",
        palette="青灰环境色配暖赭中间色，强调色留给叙事焦点",
        lighting="主光方向随场景固定，反光压低一档，轮廓光克制",
        background="手绘环境按近中远景降低细节密度",
        composition="电影级动画分镜构图，主体完整清晰居中偏黄金分割，避免主体被边缘裁切",
        movement="以清晰关键姿势衔接，发梢和衣摆稍后落定，阴影贴合体块",
        prohibited="避免塑胶皮肤、过曝光晕和无动机换色",
    ),
    ArtStyle(
        key="cel",
        label="日系赛璐璐动漫",
        cues=("日系", "赛璐璐", "青春校园", "校园青春", "社团", "青春热血"),
        medium="日系手绘赛璐璐动画",
        lines="外轮廓稍重，五官用收尖细线",
        people="修长身形，眼鼻位置以侧脸轮廓校准",
        animals="用大色面概括毛束，耳尾剪影清楚",
        expression="瞳孔高光和眉峰变化带动反应",
        rendering="两级平涂，阴影边界明确，发束留成片高光",
        palette="天空蓝、杏白与少量珊瑚红",
        lighting="通透天光，投影有清楚的形状",
        background="空气透视简化远处建筑",
        composition="顺视线留出动作空间，前景引向表情",
        movement="蓄势短停后干脆发力，发束整体跟随，明暗分界稳定",
        prohibited="避免油画肌理、碎发噪点和过度柔焦",
    ),
    ArtStyle(
        key="ink",
        label="东方水墨",
        cues=("水墨", "写意", "山水", "古诗", "禅意", "江湖", "武侠"),
        medium="东方水墨动画",
        lines="中锋勾形，转折处飞白，近浓远淡",
        people="身形修长，衣袍用长线定势",
        animals="用几笔浓墨固定物种剪影和眼部留白",
        expression="以眼锋和头部倾角传情",
        rendering="宣纸渗化与干笔皴擦，浓淡墨分层",
        palette="墨黑与纸白为主，石青或朱砂只点一处",
        lighting="薄雾漫射，受光处保留纸色",
        background="远山淡墨，水雾留白贯穿景深",
        composition="虚实相生，山势与视线贯通整幅",
        movement="运笔般一气呵成，墨色边缘稳定，雾气缓移而主体不溶解",
        prohibited="避免硬边平涂、霓虹、高亮金属和题字印章",
    ),
    ArtStyle(
        key="fantasy",
        label="国风玄幻",
        cues=("仙侠", "玄幻", "修仙", "修真", "灵兽", "秘境", "御剑", "渡劫"),
        medium="国风玄幻工笔动画",
        lines="衣纹细密流畅，硬质饰物用棱线",
        people="挺拔长身，发冠、衣襟层次与纹样位置固定",
        animals="灵兽按真实骨架设计，角与鳞片分区稳定",
        expression="眉压和眼神蓄势，口型克制",
        rendering="矿物色分染，丝绸与金属分开塑形",
        palette="黛青、月白与少量赤金",
        lighting="云隙侧逆光，法术局部照亮接触面",
        background="层叠云海与山门保持尺度关系",
        composition="以斜向山势引导视线，关键动作避开特效遮挡",
        movement="动作先于飘带，特效沿明确轨迹收束，纹饰随衣褶转动",
        prohibited="避免满屏粒子、随意增添法器与现代标牌",
    ),
    ArtStyle(
        key="paint",
        label="厚涂唯美漫剧",
        cues=("厚涂", "唯美", "浪漫奇幻", "梦境", "童话爱情"),
        medium="绘本式厚涂漫剧",
        lines="轮廓以色块衔接，五官和道具边缘保留清晰细节",
        people="自然比例，以鼻梁和颧骨受光面定脸型",
        animals="按毛发生长方向分组，保留眼鼻质感",
        expression="用眼下微光与唇角细小变化传情",
        rendering="分层厚涂，焦点保留清晰笔触，暗部柔和交融",
        palette="灰紫、暖玫瑰和象牙白，冷暖过渡细腻",
        lighting="柔和侧逆光，反射光带环境色",
        background="远景用宽笔触合并色块",
        composition="前后景虚实衬托清晰焦点",
        movement="笔触附着在物体表面，明暗随体积平滑移动，面部轮廓稳定",
        prohibited="避免平涂硬阴影、锐化毛孔和笔触闪烁",
    ),
    ArtStyle(
        key="urban",
        label="韩系都市条漫",
        cues=("韩系", "条漫", "都市情感", "都市爱情", "职场", "总裁", "甜宠", "都市恋爱"),
        medium="韩系都市单幅动画",
        lines="细窄匀净的描线，发梢收尖",
        people="修长比例，肩颈轮廓与服装剪裁明确",
        animals="圆润简洁，固定毛色分区与项圈",
        expression="眼神停顿与嘴角微动表现关系变化",
        rendering="平滑柔阶上色，局部发丝和金属高光",
        palette="低饱和奶油色、雾蓝与藕粉",
        lighting="大面积窗光，面部柔亮，阴影轻薄",
        background="都市室内保持透视，陈设疏密有序",
        composition="一个连续视点，以人物目光串联纵深",
        movement="微表情先行，重心平稳转移，服装廓形和眼距恒定",
        prohibited="避免长页排版、格线、气泡、拟声字和重复人物",
    ),
    ArtStyle(
        key="noir",
        label="暗调悬疑漫剧",
        cues=("悬疑", "推理", "侦探", "探案", "失踪案", "惊悚", "诡异", "压抑", "凶案"),
        medium="暗调悬疑动画漫剧",
        lines="简明硬朗的轮廓，用少量细线定出表情与线索",
        people="自然头身，靠肩线与鼻梁区分剪影",
        animals="保留物种比例与暗部可辨的眼鼻轮廓",
        expression="眼睑收紧与下颌变化传递戒备",
        rendering="大块深色阴影中保留暗部层次",
        palette="蓝黑与铅灰，少量琥珀色强调线索",
        lighting="有明确来源的窄侧光，保持暗处可读",
        background="门框与长廊形成纵深，线索位置固定",
        composition="偏心构图和负空间制造悬念，线索可辨",
        movement="谨慎重心变化和短暂停顿，光影边缘与环境光源同步",
        prohibited="避免死黑、随机闪光和无来源的红色渲染",
    ),
    ArtStyle(
        key="storybook",
        label="儿童绘本",
        cues=("儿童", "低幼", "幼儿", "亲子", "学龄前", "绘本", "寓言", "童话", "睡前", "启蒙"),
        medium="手绘儿童绘本动画",
        lines="温和蜡笔轮廓，转角圆润",
        people="简洁圆润，按年龄区分头身与手掌比例",
        animals="突出耳、喙、尾等识别点，足肢数量清楚",
        expression="用眼睛开合、眉形和身体倾斜直接传情",
        rendering="纸纹干刷，叠色轻柔，形体概括",
        palette="奶黄、草绿、橘红，色块彼此分明",
        lighting="柔暖散射光，接触阴影轻而明确",
        background="用少量大形交代地点与距离",
        composition="清楚展示动作与物件的因果关系，留出手部空间",
        movement="动作幅度清晰，节奏舒缓，落点停稳，纸张纹理不闪动",
        prohibited="避免惊悚变形、复杂花纹、书页边缘和印刷文字",
    ),
    ArtStyle(
        key="chibi",
        label="Q 版喜剧",
        cues=("q版", "q 版", "搞笑", "爆笑", "喜剧", "萌宠", "搞怪", "滑稽"),
        medium="Q版喜剧动画",
        lines="弹性粗轮廓，关节处线条简化",
        people="二至三头身，四肢短而清晰",
        animals="大头小身，耳尾夸张，保留物种步态",
        expression="眼眉与嘴型同步夸张，反应前留短停",
        rendering="大块纯色搭配一层简洁投影",
        palette="明黄、薄荷绿与番茄红",
        lighting="均匀亮光，脚下短投影",
        background="简洁几何背景交代空间",
        composition="全身动作留足边界，笑点物件清楚可见",
        movement="预备、弹起、回弹后恢复原比例，五官始终跟随面部",
        prohibited="避免表情符号、速度线盖脸和无动机变形",
    ),
    ArtStyle(
        key="retro",
        label="复古动画",
        cues=("复古", "怀旧", "老上海", "年代剧", "八十年代", "九十年代"),
        medium="复古手绘胶片动画",
        lines="略有手感的深褐描边，轮廓简练",
        people="简练匀称，发型和服饰廓形符合年代",
        animals="圆弧造型，毛色概括成少量平面",
        expression="眉眼和手势配合，表情清爽",
        rendering="有限色平涂与细腻固定颗粒",
        palette="砖红、芥黄、褪色湖蓝",
        lighting="暖色斜阳，阴影偏褐而透明",
        background="水粉布景保留时代器物",
        composition="稳定水平线，利用前景形成舞台纵深",
        movement="分明的动作节拍与短暂定姿，颗粒均匀，画面稳定",
        prohibited="避免现代设施混入、划痕跳动和仿旧画框",
    ),
    ArtStyle(
        key="cyber",
        label="赛博科幻",
        cues=("赛博", "科幻", "星际", "太空", "霓虹都市", "仿生人", "机甲", "未来城市"),
        medium="赛博科幻概念动画",
        lines="硬表面精确切线，人物外轮廓清晰",
        people="真实重心，义体关节与接口位置固定",
        animals="机械结构顺应物种骨架，关节轴明确",
        expression="面部微动清晰，反光不遮瞳孔",
        rendering="金属冷反射与哑光材质分区",
        palette="深靛与青蓝，品红作局部点色",
        lighting="实景光源形成边缘光，反射方向一致",
        background="多层建筑透视和稀疏空气雾",
        composition="透视线通往动作焦点，亮部控制在主体附近",
        movement="关节依固定轴转动，灯带与反射随视角平稳移动",
        prohibited="避免霓虹糊成一片、乱码界面和结构漂移",
    ),
    ArtStyle(
        key="cinematic",
        label="电影感 3D 动画",
        cues=("3d", "三维动画", "立体动画", "三维电影"),
        medium="电影感风格化三维动画",
        lines="以体积、倒角和轮廓光塑形",
        people="稳定立体头模和骨骼比例，五官有明确体积",
        animals="保留骨架重心，毛发成束随形",
        expression="面部肌肉协调牵动，眼球聚焦明确",
        rendering="风格化体积着色，材质粗糙度分明",
        palette="暖琥珀中间调与青灰阴影",
        lighting="柔和主光、环境反弹光和轻微景深",
        background="布景尺度与透视稳定，接触阴影清楚",
        composition="利用前中后景遮挡和景深突出主体",
        movement="保持体积、落脚接触与真实惯性，镜头移动产生连续视差",
        prohibited="避免二维硬描边、蜡像皮肤、穿模和脚底滑动",
    ),
)


BY_MEDIUM = {style.fields().art_style: style for style in STYLES}


def match_story(brief: dict, script: dict) -> ArtStyle:
    """Explicit genre and audience outweigh incidental scenery and repeated keywords."""
    focus = f"{brief.get('genre', '')} {brief.get('target_audience', '')}".lower()
    story = " ".join(
        str(value or "")
        for value in (script.get("title"), script.get("summary"), brief.get("description"))
    ).lower()
    scenes = " ".join(
        f"{s.get('title', '')} {s.get('action', '')}" for s in script.get("scenes", [])
    ).lower()

    def score(style: ArtStyle) -> int:
        return sum(
            weight * min(3, sum(cue in text for cue in style.cues))
            for weight, text in ((16, focus), (4, story), (1, scenes))
        )

    return max(STYLES, key=score)


def art_guidance(visual: dict, brief: dict, script: dict) -> dict:
    """Suggest only unset, editable fields. Custom media never inherit a conflicting preset."""
    fields = visual["fields"]
    locked = visual["locked_fields"]
    medium = fields.get("art_style", "").strip()
    preset = BY_MEDIUM.get(medium)
    if not medium and "art_style" not in locked:
        preset = match_story(brief, script)
    if not preset:
        return {}
    return {
        "style": preset.label,
        "suggested_fields": {
            key: value
            for key, value in preset.fields().model_dump().items()
            if not fields.get(key, "").strip() and key not in locked
        },
        "people": preset.people,
        "animals": preset.animals,
        "expression": preset.expression,
        "movement": preset.movement,
    }
