# -*- coding: utf-8 -*-
"""本地规则引擎：气象评分、预警评分、关键词打分、降级分析（模型不可用时仍能提醒）。"""
import re
from datetime import date, timedelta

CAT_WEATHER = "天气预警"
CAT_FORECAST = "天气预报"
CAT_HEALTH = "公共卫生"
CAT_LOCAL = "本地民生"
CAT_EXAM = "软考"
CAT_JOB = "教师招聘"
CAT_OTHER = "综合"

# ---------------------------------------------------------------------------
# 气象灾害预警信号评分
# ---------------------------------------------------------------------------
ALARM_COLOR_BASE = {"红色": 95, "橙色": 88, "黄色": 78, "蓝色": 70}
ALARM_TYPE_ADJ = {
    "暴雨": 3, "大暴雨": 4, "台风": 3, "暴雪": 3, "高温": 1, "寒潮": 2,
    "道路结冰": 0, "冰雹": 2, "雷雨大风": 1, "大风": 0, "雷电": -4,
    "干旱": -18, "森林火险": -25, "霜冻": -12, "大雾": -10, "霾": -15,
    "低温": 0, "重污染": -10, "地质灾害": 2, "山洪": 3,
}


def alarm_level(title):
    """根据预警标题估算重要度，返回 (score, reason)。解除信号给低分。"""
    t = title or ""
    if "解除" in t:
        return 15, "预警解除，无需行动"
    color = None
    for c in ("红色", "橙色", "黄色", "蓝色"):
        if c in t:
            color = c
            break
    adj = 0
    typ = ""
    for k, v in sorted(ALARM_TYPE_ADJ.items(), key=lambda x: -len(x[0])):
        if k in t:
            adj = v
            typ = k
            break
    if color:
        score = ALARM_COLOR_BASE[color] + adj
        reason = "%s%s预警信号" % (typ, color)
    else:
        score = (78 if typ else 70) + adj
        reason = ("%s预警信号" % typ) if typ else "气象预警信号"
    score = max(35, min(98, score))
    if typ == "森林火险":
        score = min(score, 55)
    return score, reason


# ---------------------------------------------------------------------------
# 天气预报评分
# ---------------------------------------------------------------------------
_SEVERE_WORDS = [
    ("特大暴雨", 92), ("大暴雨", 88), ("暴雨", 82), ("暴雪", 85), ("强台风", 92),
    ("超强台风", 95), ("台风", 86), ("冻雨", 72), ("冰雹", 76), ("雷暴", 64),
    ("大雪", 68), ("雨夹雪", 55), ("中雨", 38), ("小雨", 0), ("阵雨", 0),
    ("雷阵雨", 48), ("大雨", 58), ("多云", 0), ("晴", 0), ("阴", 0), ("雾", 30), ("霾", 34),
]


def _to_num(v):
    try:
        return float(v)
    except Exception:
        return None


def _wind_force_max(wind_text):
    t = wind_text or ""
    nums = [int(x) for x in re.findall(r"\d+", t)]
    return max(nums) if nums else 0


def weather_day_score(day):
    """对 nmc 的单日预报打分。day: date/high/low/precip/day_info/night_info/day_wind/night_wind。"""
    score = 20
    reasons = []
    info = "%s %s" % (day.get("day_info") or "", day.get("night_info") or "")
    for w, s in _SEVERE_WORDS:
        if w in info and s > score:
            score = s
            reasons.append("天气：%s" % w)
    precip = _to_num(day.get("precip")) or 0.0
    if precip >= 100:
        score = max(score, 95); reasons.append("降水量 %.0fmm（特大暴雨量级）" % precip)
    elif precip >= 50:
        score = max(score, 86); reasons.append("降水量 %.0fmm（暴雨量级）" % precip)
    elif precip >= 25:
        score = max(score, 70); reasons.append("降水量 %.0fmm（大雨量级）" % precip)
    elif precip >= 10:
        score = max(score, 52); reasons.append("降水量 %.0fmm（中雨量级）" % precip)
    elif precip >= 5:
        score = max(score, 36); reasons.append("降水量 %.0fmm" % precip)
    high = _to_num(day.get("high"))
    low = _to_num(day.get("low"))
    if high is not None:
        if high >= 40:
            score = max(score, 92); reasons.append("最高气温 %.0f℃（极端高温）" % high)
        elif high >= 38:
            score = max(score, 84); reasons.append("最高气温 %.0f℃（高温）" % high)
        elif high >= 35:
            score = max(score, 70); reasons.append("最高气温 %.0f℃（高温）" % high)
    if low is not None:
        if low <= -10:
            score = max(score, 86); reasons.append("最低气温 %.0f℃（严寒）" % low)
        elif low <= -5:
            score = max(score, 76); reasons.append("最低气温 %.0f℃（冰冻）" % low)
        elif low <= -2:
            score = max(score, 64); reasons.append("最低气温 %.0f℃（道路易结冰）" % low)
        elif low <= 0:
            score = max(score, 48); reasons.append("最低气温 %.0f℃（霜冻）" % low)
    if high is not None and low is not None and high - low >= 15:
        score = max(score, 45); reasons.append("昼夜温差 %.0f℃" % (high - low))
    wind = max(_wind_force_max(day.get("day_wind")), _wind_force_max(day.get("night_wind")))
    if wind >= 8:
        score = max(score, 78); reasons.append("风力达 %d 级" % wind)
    elif wind >= 6:
        score = max(score, 62); reasons.append("风力达 %d 级" % wind)
    elif wind >= 5:
        score = max(score, 48); reasons.append("风力 %d 级" % wind)
    score = max(10, min(98, score))
    if not reasons:
        reasons.append("天气平稳")
    return score, "；".join(reasons)


# ---------------------------------------------------------------------------
# 关键词分类打分
# ---------------------------------------------------------------------------
CATEGORY_KEYWORDS = {
    CAT_WEATHER: {
        "特大暴雨": 92, "大暴雨": 88, "暴雨红色": 96, "暴雨橙色": 88, "暴雨黄色": 78,
        "暴雨": 74, "台风红色": 96, "超强台风": 95, "强台风": 90, "台风橙色": 90,
        "台风": 78, "暴雪": 82, "道路结冰": 74, "寒潮": 72, "高温红色": 94,
        "高温橙色": 86, "高温": 58, "热浪": 60, "冰雹": 70, "雷暴": 58, "雷电": 52,
        "大风": 56, "洪水": 85, "内涝": 80, "山洪": 86, "泥石流": 86, "山体滑坡": 84,
        "积水": 58, "橙色预警": 86, "红色预警": 94, "黄色预警": 74, "蓝色预警": 66,
        "强对流": 78, "雷雨大风": 72, "雷阵雨": 48, "冻雨": 70, "低温": 60, "霜冻": 52,
        "积雪": 46, "降温": 50, "冷空气": 46, "大雾": 52, "霾": 48, "重污染": 55,
    },
    CAT_HEALTH: {
        "新型冠状病毒": 72, "新冠": 68, "甲流": 64, "乙流": 60, "流感": 56,
        "手足口": 62, "诺如": 62, "水痘": 56, "麻疹": 68, "登革热": 68, "猴痘": 60,
        "支原体": 55, "呼吸道": 44, "传染病": 58, "疫情": 62, "暴发": 66,
        "疫苗": 50, "接种": 42, "疾控": 46, "健康提示": 46, "健康风险提示": 56,
        "风险提示": 40, "发热": 44, "退烧": 36, "对乙酰氨基酚": 40, "布洛芬": 36,
        "口罩": 36, "幼儿园": 28, "儿童": 22, "老人": 16, "重症": 46, "药品": 36,
        "食品安全": 45, "食物中毒": 78, "一氧化碳": 66, "中毒": 55,
        "腺病毒": 55, "合胞病毒": 55, "疱疹性咽峡炎": 58, "猩红热": 58, "流感样病例": 55,
        "疫苗到货": 50, "到苗": 50, "预防接种": 45, "停诊": 60, "发热门诊": 48,
        "支原体肺炎": 58, "霍乱": 66,
    },
    CAT_LOCAL: {
        "停水": 78, "停电": 72, "停气": 76, "燃气泄漏": 90, "燃气": 44,
        "交通管制": 72, "封路": 64, "限行": 40, "停课": 78, "学校": 26,
        "幼儿园停课": 82, "放假": 30, "调休": 22, "医保": 44, "社保": 40,
        "养老金": 40, "长护险": 36, "物价": 34, "菜价": 30, "诈骗": 46, "反诈": 42,
        "应急": 38, "演练": 20, "通告": 24, "公告": 20,
        "抢修": 70, "爆管": 78, "管网": 55, "降压供水": 70, "供水": 50, "供电": 45,
        "供气": 45, "封道": 70, "塌方": 78, "滑坡": 80, "道路施工": 45, "公交": 40,
        "线路调整": 42, "开学": 45, "调课": 48, "延迟开学": 65, "封闭": 50, "施工": 35,
        "城乡居民医保": 55, "医保缴费": 55, "缴费截止": 55, "消费券": 45, "补贴": 40,
        "申领": 35, "便民": 25, "提醒": 22, "试乘": 55, "抢票": 58, "预约": 40, "亲子活动": 45, "免费开放": 45, "体验活动": 45, "开放日": 40, "市域铁路": 40, "文化馆": 30, "博物馆": 30, "科技馆": 30, "文旅活动": 36, "大桥": 30, "隧道": 35,
        "羽毛球": 55, "羽毛球比赛": 62, "羽毛球赛": 60, "羽毛球联赛": 62, "羽毛球俱乐部": 46, "羽毛球培训": 36, "球馆": 30, "约球": 32,
    },
    CAT_EXAM: {
        "软考": 70, "计算机技术与软件专业技术资格": 80, "计算机软件资格考试": 76,
        "软件资格考试": 72, "准考证": 70, "报名时间": 74, "报名入口": 72,
        "报名开始": 76, "缴费": 46, "考试时间": 68, "考试安排": 64,
        "考试工作计划": 66, "成绩查询": 56, "合格标准": 50, "考试大纲": 46,
        "机考": 46, "模拟练习": 40, "证书领取": 40, "单独划线": 50, "资格审核": 50,
        "考区": 40, "报名缴费": 60,
    },
    CAT_JOB: {
        "英语教师": 84, "教师招聘公告": 84, "教师招聘简章": 82, "公开招聘教师": 82,
        "教师招聘": 80, "招聘教师": 78, "英语老师": 78, "中小学教师": 70,
        "幼儿园教师": 66, "教师编制": 60, "事业编制": 55, "特岗教师": 60,
        "教师资格": 46, "教育局": 36, "教师": 42, "招聘公告": 62,
        "公开招聘": 55, "招聘": 46, "选调": 42, "事业单位": 42,
        "笔试": 36, "面试": 36, "资格复审": 40, "考编": 56, "报名": 32,
        "公开选聘": 58, "选聘": 45, "岗位表": 62, "招聘岗位": 58, "教职工": 45,
        "招聘会": 40, "编外": 40,
    },
}
CATEGORY_PRIORITY = [CAT_JOB, CAT_EXAM, CAT_HEALTH, CAT_WEATHER, CAT_LOCAL]

# 公示/名单/递补等“无行动价值”的公告特征（真正的招聘公告/报名类除外）
LOW_VALUE_HINTS = ("拟聘", "拟选调", "拟录用", "公示", "名单", "递补", "入围", "体检", "考察",
                   "成绩公布", "收费清单", "收费目录", "涉企收费")
HIGH_VALUE_HINTS = ("招聘公告", "招聘简章", "简章", "招聘工作人员公告", "公开招聘教师", "招聘教师",
                    "报名", "笔试", "面试公告", "资格复审公告")


def keyword_score(text, default_category=None):
    """返回 (score, hits, category)。"""
    # “违停电子抓拍”里含“停电”子串，先消歧避免误判为停电通知
    t = (text or "").replace("违停", "违规停放")
    best_score = 0
    best_hits = []
    best_cat = default_category or CAT_OTHER
    for cat, table in CATEGORY_KEYWORDS.items():
        hits = []
        top = 0
        for kw, s in table.items():
            if kw in t:
                hits.append((kw, s))
                if s > top:
                    top = s
        if not hits:
            continue
        hits.sort(key=lambda x: -x[1])
        score = top + 3 * (len(hits) - 1)
        score = min(98, score)
        if score > best_score:
            best_score = score
            best_hits = [h[0] for h in hits[:6]]
            best_cat = cat
    if best_score == 0 and default_category:
        best_cat = default_category
    return best_score, best_hits, best_cat


def search_prescreen(text):
    """搜索线索预筛：命中任一主题关键词才进入分析队列。"""
    score, hits, cat = keyword_score(text)
    if score < 22:
        return False, score, cat, hits
    return True, score, cat, hits


# ---------------------------------------------------------------------------
# 语义/主题去重：最近 30 天内“意思相近”的信息只保留一条代表，不重复提醒
# ---------------------------------------------------------------------------
_WEATHER_CATS = (CAT_WEATHER, CAT_FORECAST)


def _norm_topic_title(t):
    s = str(t or "")
    s = re.sub(r"^\[[^\]]{1,16}\]\s*", "", s)
    s = re.sub(r"^【[^】]{1,16}】\s*", "", s)
    s = re.sub(r"【[^】]{1,16}】", "", s)
    s = re.sub(r"20\d{2}\s*[-/年.]\s*\d{1,2}\s*[-/月.]\s*\d{1,2}\s*日?", "", s)
    s = re.sub(r"(?<!\d)\d{1,2}\s*[-/月]\s*\d{1,2}\s*日?", "", s)
    s = re.sub(r"-?\d+(?:\.\d+)?\s*(?:℃|°C|mm|毫米|厘米|级|度)", "", s)
    s = re.sub(r"-?\d+\s*[~～至到-]\s*-?\d+\s*℃", "", s)
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "", s)
    return s.lower()


def title_similarity(a, b):
    """标题相似度（0~1）：忽略日期/数字/标点后的字符二元组 Jaccard，加包含关系加权。"""
    na, nb = _norm_topic_title(a), _norm_topic_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    A = {na[i:i + 2] for i in range(len(na) - 1)} or {na}
    B = {nb[i:i + 2] for i in range(len(nb) - 1)} or {nb}
    j = len(A & B) / float(len(A | B))
    contain = 0.0
    if na in nb or nb in na:
        contain = min(len(na), len(nb)) / float(max(len(na), len(nb)))
    return max(j, contain * 0.9)


def weather_topic_key(text):
    t = text or ""
    if any(k in t for k in ("寒潮", "冷空气", "降温", "低温", "冰冻", "结冰", "霜冻", "雨雪",
                            "降雪", "暴雪", "雨夹雪", "积雪", "严寒", "冻雨", "冷")):
        return "weather_cold"
    if any(k in t for k in ("暴雨", "大暴雨", "强降雨", "大雨", "中雨", "小雨", "降雨", "强对流",
                            "雷雨", "雷阵雨", "雷电", "内涝", "积涝", "积水", "洪水", "山洪", "台风",
                            "冰雹", "雨")):
        return "weather_rain"
    if any(k in t for k in ("高温", "热浪", "中暑")):
        return "weather_heat"
    if any(k in t for k in ("大风", "沙尘", "大雾", "霾", "重污染", "雾")):
        return "weather_wind"
    return "weather_other"


def topic_key(category, title, source=""):
    """把“同一件事的重复表述”归到同一主题；返回 None 表示只按标题相似度判断。"""
    t = title or ""
    cat = category or ""
    if cat in _WEATHER_CATS or source in ("nmc_weather", "nmc_alarm"):
        return weather_topic_key(t)
    if cat == CAT_HEALTH:
        for k, key in (("新冠", "health_covid"), ("甲流", "health_flu"), ("乙流", "health_flu"),
                       ("流感", "health_flu"), ("手足口", "health_hfmd"), ("诺如", "health_noro"),
                       ("水痘", "health_varicella"), ("麻疹", "health_measles"),
                       ("疫苗", "health_vaccine"), ("接种", "health_vaccine"),
                       ("支原体", "health_mycoplasma"), ("腺病毒", "health_adeno"),
                       ("合胞病毒", "health_rsv"), ("呼吸道", "health_respiratory"),
                       ("传染病", "health_infectious"), ("疫情", "health_infectious")):
            if k in t:
                return key
        return None
    if cat == CAT_EXAM:
        if "报名" in t or "缴费" in t:
            return "ruankao_signup"
        if "准考证" in t:
            return "ruankao_ticket"
        if "成绩" in t or "合格标准" in t or "单独划线" in t:
            return "ruankao_score"
        if "大纲" in t:
            return "ruankao_syllabus"
        if "证书" in t:
            return "ruankao_cert"
        if any(k in t for k in ("工作安排", "考试安排", "工作计划", "考试时间", "考试计划")):
            return "ruankao_plan"
        return None
    if cat == CAT_LOCAL:
        if "停水" in t or "降压供水" in t or ("抢修" in t and "水" in t):
            return "local_water"
        if "停电" in t:
            return "local_power"
        if "停气" in t or "燃气" in t:
            return "local_gas"
        if "停课" in t or "开学" in t or "放假" in t or "调课" in t or "延迟开学" in t:
            return "local_school"
        if "交通管制" in t or "封道" in t or "封路" in t or "限行" in t:
            return "local_traffic"
        if "医保" in t or "社保" in t:
            return "local_insurance"
        return None
    return None


def find_duplicate(title, category, level, recent, source=""):
    """在 recent（近 30 天代表提醒）里找与当前信息“意思相近”的一条，返回该条或 None。

    - 同主题（如寒潮/低温/道路结冰都归 weather_cold）或标题高度相似 → 视为重复；
    - 如果新信息级别比已提醒的最高级别高 10 分及以上（升级，如黄色→橙色/红色），不算重复。
    """
    lvl = int(level or 0)
    key = topic_key(category, title, source)
    best = None
    best_lvl = -1
    for a in recent or []:
        atitle = a.get("title") or ""
        acat = a.get("category") or ""
        asrc = a.get("source") or ""
        akey = topic_key(acat, atitle, asrc)
        sim = title_similarity(title, atitle)
        dup = False
        if key is not None and akey == key:
            dup = True
        else:
            same_cat_thr = 0.88 if category == CAT_JOB else (0.80 if category == CAT_EXAM else 0.62)
            global_thr = 0.90 if category in (CAT_JOB, CAT_EXAM) else 0.78
            if acat == (category or "") and sim >= same_cat_thr:
                dup = True
            elif sim >= global_thr:
                dup = True
        if not dup:
            continue
        alvl = int(a.get("level") or 0)
        if alvl > best_lvl:
            best = a
            best_lvl = alvl
    if best is None:
        return None
    if lvl >= best_lvl + 10:
        return None  # 级别明显升级，允许再次提醒
    return best


# ---------------------------------------------------------------------------
# 行动建议模板
# ---------------------------------------------------------------------------
ACTIONS = {
    "rain": [
        "关注“德清气象”“湖州气象”最新预警和学校/单位通知，留意是否升级为橙色/红色预警",
        "今天尽量减少外出；必须开车时提前规划路线，避开低洼路段、隧道、下穿立交、地下车库和山区道路，不冒险涉水",
        "把车停到地势较高处；如车辆在水中熄火，果断离车到高处，不要二次点火",
        "检查门窗、阳台排水口，收好室外物品；备好 2-3 天的饮用水、食品、常用药、手电和充电宝",
        "提醒老人和孩子不要靠近河道、水库、积水区和山边；积水进屋先断电再撤离",
        "遇紧急情况拨打 110 / 119 / 120，老人儿童优先转移到安全楼层",
    ],
    "heat": [
        "老人和 4 岁以下孩子避免在 11:00-15:00 户外活动，外出戴帽、穿透气浅色衣服",
        "多次少量补水；家中和车内常备水，孩子出汗多时可补充口服补液盐",
        "绝不要把小孩或老人单独留在车内；家中空调/风扇注意通风，预防中暑",
        "备好体温计、退热贴和儿童退热药；出现头晕、恶心、高热、意识模糊立即到阴凉处降温并就医",
    ],
    "cold": [
        "给老人和孩子添衣保暖，重点护住头颈、手脚，避免早晚在低温时段外出",
        "检查取暖设备、电热毯、空调，注意用气/用煤安全，保持通风，防止一氧化碳中毒",
        "出行防滑防摔，老人尽量少出门；开车前清理车窗冰雪、减速慢行，避开结冰桥面和背阴路段",
        "给水管、水表做防冻包裹；备好手电、常用药和几天食物，防止停电停水",
    ],
    "wind": [
        "收回阳台、窗台上的花盆和杂物，关紧门窗，远离广告牌、大树和临时搭建物",
        "尽量不在大风/雷电/冰雹天气外出；必须外出时避开高空坠物风险区，带孩子时抱好或牵手",
        "雷雨时拔掉非必要电器插头，减少使用有线电话；不要在大树、电线杆下避雨",
        "固定好车棚、太阳能热水器等设施；停好车辆，避免停在树下和低洼处",
    ],
    "health": [
        "到药店配齐家庭防护物资：儿童剂型退热药（对乙酰氨基酚或布洛芬混悬液，按体重给药、遵医嘱/说明书）、体温计、口服补液盐、医用/N95 口罩、免洗手消毒液",
        "近期尽量少带老人和孩子去人多、密闭的场所；外出戴口罩、勤洗手、多通风",
        "关注学校和幼儿园的健康/停课通知，孩子出现发热、呕吐、腹泻等症状及时就医并告知接触史，痊愈后再返校",
        "家中老人如出现持续高热、呼吸困难、精神萎靡、胸痛等情况，不要拖延，尽快就医并避免自行乱用药",
        "核实家中老人和孩子可以接种的疫苗（流感、肺炎、手足口、水痘等），到社区卫生服务中心咨询",
        "照护家人后注意手卫生，家中分餐、常通风，有症状者尽量戴口罩并单独房间休息",
    ],
    "utility": [
        "提前用水桶/浴缸/干净容器储水，备好饮用水和必要生活用水",
        "给手机、充电宝、应急灯充满电，备好手电、蜡烛、常用药和几天的食物",
        "停水时关闭热水器、洗衣机等怕空转的电器；恢复供水初期先放掉浑浊水",
        "停电时减少开冰箱次数；使用燃气/炭火取暖或做饭时保持通风，防止一氧化碳中毒",
        "用气异常时先关阀门、开窗通风，不要开关电器和使用明火；如需撤离听从社区/物业安排",
        "关注恢复时间公告，照顾好家中老人和孩子的照明、饮水与如厕安排",
    ],
    "exam": [
        "打开软考官网（www.ruankao.org.cn）或报名平台（bm.ruankao.org.cn）阅读原文，核对报名起止时间",
        "准备好报名照片、身份证、学历证明等材料，在截止前完成注册、报名与缴费（缴费成功才算报名成功）",
        "记录准考证打印时间和考试时间，提前设置日历提醒；考前熟悉机考模拟练习系统",
        "按考试大纲安排复习计划，重点攻克上午综合知识与下午案例分析",
        "成绩查询、证书领取等节点也留意官网通知",
    ],
    "job": [
        "打开公告原文，核对英语教师岗位的学历、专业、教师资格证、普通话等级、年龄等要求",
        "准备报名材料：身份证、学历学位证书、教师资格证、普通话证书、简历及公告要求的其他证明",
        "记下报名方式（网上/现场）、报名截止时间、笔试/面试/资格复审时间和地点，设置日历提醒",
        "按公告要求备考：教育综合知识、学科专业知识、英语试讲/说课与结构化面试",
        "持续关注德清县教育局、湖州市教育局、湖州市人社局网站和公众号，避免错过新公告",
    ],
    "general": [
        "查看官方原文核实细节，确认是否影响到自己和家人",
        "根据家中 80 岁老人和 4 岁以下儿童的实际需要，安排采购、出行或照护",
        "把这条提醒告诉家人，落实到具体的时间和行动上",
    ],
}


def pick_action_kind(category, text):
    t = text or ""
    if category in (CAT_WEATHER, CAT_FORECAST):
        if any(k in t for k in ("暴雨", "大暴雨", "特大暴雨", "台风", "内涝", "洪水", "山洪", "泥石流", "山体滑坡", "积水")):
            return "rain"
        if any(k in t for k in ("高温", "热浪", "中暑")):
            return "heat"
        if any(k in t for k in ("寒潮", "暴雪", "道路结冰", "低温", "冰冻", "霜冻", "降雪", "雨夹雪", "严寒")):
            return "cold"
        if any(k in t for k in ("大风", "冰雹", "雷电", "雷暴")):
            return "wind"
        return "general"
    return {
        CAT_HEALTH: "health",
        CAT_LOCAL: "utility",
        CAT_EXAM: "exam",
        CAT_JOB: "job",
    }.get(category, "general")


def suggest_actions(category, text, kind=None):
    k = kind or pick_action_kind(category, text)
    if k == "general" and category == CAT_LOCAL:
        if any(w in (text or "") for w in ("停水", "停电", "停气", "燃气", "供水", "供电")):
            k = "utility"
    return list(ACTIONS.get(k) or ACTIONS["general"])


def _why_template(category, title):
    if category in (CAT_WEATHER, CAT_FORECAST):
        return ("气象信息：%s。家中两位 80 岁老人和两个 4 岁以下孩子对极端天气更敏感，"
                "出行和居家都需要提前防范。") % title
    if category == CAT_HEALTH:
        return ("公共卫生信息：%s。与家中高龄老人和幼儿的健康安全直接相关，"
                "需要提前准备药品、防护用品并安排就医/接种。") % title
    if category == CAT_LOCAL:
        return ("本地民生信息：%s。可能影响一家人的用水、用电、出行或学校安排，"
                "建议确认具体范围和恢复时间。") % title
    if category == CAT_EXAM:
        return ("全国软考信息：%s。与您的软考计划直接相关，错过报名、缴费、准考证打印或考试时间会耽误考试。") % title
    if category == CAT_JOB:
        return ("求职信息：%s。与您的英语教师求职目标直接相关，需要尽快核对条件、准备材料并在截止前报名。") % title
    return ("信息提示：%s。可能影响您和家人在德清的生活安排，建议核实后按需行动。") % title


def extract_deadline(text):
    """从文本中提取 YYYY-MM-DD / YYYY年M月D日 日期（取今天起 400 天内最早的一个）。"""
    t = text or ""
    cands = []
    for m in re.finditer(r"(20\d{2})[-/\.年](\d{1,2})[-/\.月](\d{1,2})日?", t):
        try:
            cands.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except Exception:
            pass
    if not cands:
        return ""
    today = date.today()
    cands = sorted(d for d in cands if today <= d <= today + timedelta(days=400))
    return cands[0].strftime("%Y-%m-%d") if cands else ""


def rule_analyze(item):
    """规则引擎生成一条分析结果（LLM 不可用或未配置时的降级方案）。"""
    title = item.get("title") or ""
    summary = item.get("summary") or ""
    text = title + " " + summary
    cat_hint = item.get("category") or CAT_OTHER
    kw_score, hits, kw_cat = keyword_score(text, default_category=cat_hint)
    rule_level = int(item.get("rule_level") or 0)
    if item.get("source") == "ruankao_signup":
        # 报名窗口状态已在抓取时评估（未开始/进行中/已结束），避免被固定文案里的关键词抬高
        level = rule_level
    else:
        level = max(rule_level, kw_score)
    # 天气类按关键词重新挑选类别
    category = cat_hint
    if cat_hint == CAT_FORECAST:
        category = CAT_FORECAST
    elif kw_score >= 22 and kw_cat and cat_hint in (CAT_OTHER, "", None):
        category = kw_cat
    elif kw_score >= 40 and kw_cat in (CAT_JOB, CAT_EXAM, CAT_HEALTH, CAT_WEATHER, CAT_LOCAL):
        # 例如政府采购公告里出现“教师招聘”，以命中类别为准
        category = kw_cat
    if category == CAT_JOB:
        level = min(level, 92)
    elif category == CAT_EXAM:
        level = min(level, 90)
    if any(k in text for k in LOW_VALUE_HINTS) and not any(k in text for k in HIGH_VALUE_HINTS):
        level = min(level, 30)  # 公示/名单/递补/收费清单等，不值得提醒
    # 明显过期的标题：只提到往年，或“今年上半年”的事项在下半年已过期
    years = [int(y) for y in re.findall(r"(20\d{2})\s*年", title)]
    today = date.today()
    if years and max(years) < today.year:
        level = min(level, 25)
    if "上半年" in title and today.month >= 7 and (not years or max(years) <= today.year):
        level = min(level, 25)
    if level >= 85:
        urgency = "立即处理"
    elif level >= 60:
        urgency = "今天内处理"
    elif level >= 40:
        urgency = "近期留意"
    else:
        urgency = "仅供参考"
    reason = item.get("rule_reason") or ""
    if hits and reason:
        why = "%s（命中关键词：%s）" % (reason, "、".join(hits[:5]))
    elif hits:
        why = "规则引擎命中关键词：%s。%s" % ("、".join(hits[:5]), _why_template(category, title))
    elif reason:
        why = "%s。%s" % (reason, _why_template(category, title))
    else:
        why = _why_template(category, title)
    actions = suggest_actions(category, text)
    deadline = extract_deadline(text)
    return {
        "item_id": item.get("id"),
        "level": max(0, min(100, int(level))),
        "category": category,
        "title": title,
        "why": why,
        "actions": actions,
        "urgency": urgency,
        "deadline": deadline,
        "analyzed_by": "rule",
    }
