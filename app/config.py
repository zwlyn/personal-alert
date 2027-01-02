# -*- coding: utf-8 -*-
"""配置管理：默认配置、深度合并、原子保存、对外脱敏。"""
import copy
import json
import os
import threading

from .radar import DEFAULTS as RADAR_DEFAULTS

APP_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(APP_DIR)
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "alert.db")
LOG_DIR = os.path.join(DATA_DIR, "logs")
TMP_DIR = os.path.join(DATA_DIR, "tmp")
STATIC_DIR = os.path.join(APP_DIR, "static")

DEFAULT_SEARCH_QUERIES = [
    "德清 暴雨 预警",
    "德清 台风 预警",
    "德清 停水 停电 通知",
    "德清 停气 燃气 通知",
    "德清 道路 封道 施工 绕行",
    "德清 公交 线路 调整",
    "德清 医院 停诊 疫苗 接种",
    "德清 学校 开学 放假 调课",
    "德清 天气 预警",
    "湖州 暴雨 台风 预警",
    "湖州 气象 预警",
    "浙江 流感 疫情 预警",
    "浙江疾控 健康提示",
    "软考 报名 时间 浙江",
    "浙江 软考 2027",
    "德清 教师 招聘 公告",
    "德清 教育局 教师 招聘",
    "湖州 教师 招聘 公告",
    "湖州 事业单位 招聘 公告",
    "浙江 英语教师 招聘",
    # 个人与家庭数字安全（手机/账号/反诈/漏洞/设备）
    "德清 电信网络诈骗 预警 提醒",
    "湖州 反诈 典型案例 提醒",
    "浙江 反诈 预警 诈骗新手法",
    "工信部 侵害用户权益 APP 通报 下架",
    "手机 恶意软件 木马 预警",
    "iOS 安全更新 高危漏洞",
    "安卓 安全补丁 高危漏洞",
    "路由器 固件 高危漏洞 更新",
    "个人信息泄露 数据泄露 事件",
    "儿童 电话手表 安全 通报",
    "特斯拉 召回 OTA 升级",
    "充电宝 电动车 起火 召回",
]

FAMILY_OPPORTUNITY_QUERIES = [
    "德清 杭德市域铁路 地铁 试乘 预约",
    "德清 湖州 节假日 亲子 活动 报名",
    "德清 博物馆 科技馆 免费开放 预约",
    "德清 本地 文旅 公园 活动 预约",
    "德清 体验 券 申领 限量",
    "德清 文化馆 公益活动 亲子 老人",
]

NEWS_FEEDS = [
    {"name": "中国新闻网·滚动", "url": "https://www.chinanews.com.cn/rss/scroll-news.xml", "limit": 30},
    {"name": "中国新闻网·国际", "url": "https://www.chinanews.com.cn/rss/world.xml", "limit": 30},
    {"name": "IT之家", "url": "https://www.ithome.com/rss/", "limit": 60},
    {"name": "国务院政策", "url": "http://www.gov.cn/pushinfo/v150203/rss.xml", "limit": 40},
    {"name": "少数派", "url": "https://sspai.com/feed", "limit": 10},
    {"name": "FreeBuf 安全", "url": "https://www.freebuf.com/feed", "limit": 12, "security": True},
    {"name": "安全客", "url": "https://api.anquanke.com/data/v1/rss", "limit": 12, "security": True},
]

# 全国/国际新闻源的关键词预筛（命中任一才送模型，控制算力）
NEWS_INTEREST_KEYWORDS = [
    # AI / 开源 / 软硬件
    "AI", "人工智能", "大模型", "模型", "开源", "芯片", "半导体", "英伟达", "NVIDIA", "显卡", "GPU",
    "处理器", "Linux", "Ubuntu", "Windows", "macOS", "鸿蒙", "安卓", "iOS",
    "机器人", "自动驾驶", "智能驾驶", "编程", "开发者", "GitHub", "Python", "Rust", "开源软件",
    "漏洞", "网络安全", "隐私", "数据中心", "服务器", "量子", "卫星", "航天", "新能源",
    # 个人/手机/账号/反诈安全
    "恶意软件", "木马", "病毒", "勒索", "钓鱼", "诈骗", "反诈", "冒充", "泄露", "数据泄露", "个人信息",
    "安全更新", "安全补丁", "补丁", "CVE", "固件", "账号安全", "密码", "盗号", "摄像头", "路由器",
    "智能家居", "儿童手表", "电话手表", "充电宝", "召回", "OTA", "下架", "违规收集", "工信部",
    "网信办", "通报名单", "App 通报", "APP 通报",
    # 教育 / 考试 / 工作
    "教育部", "教育厅", "教育局", "教师", "招聘", "考试", "软考", "职称", "学校", "幼儿园",
    "双减", "课间", "教材", "寒假", "暑假",
    # 健康 / 家庭 / 儿童 / 养老
    "医保", "社保", "养老金", "生育", "疫苗", "流感", "新冠", "支原体", "手足口", "诺如",
    "儿童", "未成年人", "学生", "老人", "养老", "食品安全", "药品", "医院", "疾控", "卫健委",
    "门诊", "医疗",
    # 政策 / 生活 / 出行
    "国务院", "新规", "条例", "节假日", "放假", "假期", "元旦", "春节", "调休", "个税", "退税",
    "利率", "存款", "房贷", "公积金", "消费券", "补贴", "燃气", "电价", "油价", "高铁", "铁路",
    "地铁", "航班", "出行", "驾考", "新能源车", "电动车", "特斯拉", "充电桩", "反诈", "诈骗",
    "台风", "暴雨", "寒潮", "高温", "地震", "洪水",
    # 个人爱好
    "羽毛球",
]


DEFAULT_CONFIG = {
    "policy": {"enabled": True, "family_opportunity_queries": FAMILY_OPPORTUNITY_QUERIES, "hot_radar": RADAR_DEFAULTS},
    "api_key": "",
    "llm": {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "qwen4-35b-a3b-ud-iq4_xs",
        "verify_ssl": False,
        "timeout": 120,
        "temperature": 0.2,
        "max_tokens": 2600,
        "disable_thinking": True,
        "batch_size": 5,
        "max_per_loop": 20,
        "prescreen_min_level": 50,
        "daily_budget": 120,
        "enabled": True,
    },
    "profile": {
        "location": "示例省·示例市·示例县",
        "family": [
            {"role": "老人", "count": 2, "age": "约80岁",
             "note": "高龄，重点关注心脑血管、呼吸道感染、跌倒、极端天气防护与就医"},
            {"role": "儿童", "count": 2, "age": "4岁以下",
             "note": "幼儿，重点关注发热与用药安全、传染病、疫苗、看护与出行安全"},
            {"role": "父母（本人）", "count": 2, "age": "成年人",
             "note": "需要通勤、开车，负责照护老人小孩及采购药品物资"},
        ],
        "has_car": True,
        "concerns": [
            "突发公共卫生事件与传染病（如新冠、流感、手足口病、诺如病毒）：儿童退热药（对乙酰氨基酚/布洛芬混悬液）、口罩、消毒用品、老人重症防护、疫苗接种",
            "极端天气（暴雨、台风、高温、寒潮、暴雪、大风、冰雹、雷电）：出行安全（开车避开低洼路段、隧道、下穿立交、地下车库，不涉水）、停水停电停气、老人小孩防暑防寒防跌倒",
            "本地民生与家庭生活：停水停电停气、交通管制、学校/幼儿园停课、食品药品安全、医保社保、物价、治安",
            "英语教师求职：德清县/湖州市/浙江省英语教师招聘公告、报名条件、笔试面试与资格复审时间",
            "全国计算机技术与软件专业技术资格（水平）考试（软考）：报名时间、缴费、准考证打印、考试时间、成绩查询",
            "个人与家庭数字安全：手机/电脑系统安全更新与高危漏洞、恶意 App 与木马、电信网络诈骗与反诈预警（冒充客服/公检法/退税补贴/刷单/AI 换脸）、个人信息泄露、账号与密码安全、路由器/摄像头/儿童手表/智能家居/车机 OTA 与产品召回",
        ],
    },
    "thresholds": {
        "notify": 60,
        "silent_start": "23:00",
        "silent_end": "07:00",
        "silent_min_level": 85,
        "daily_brief": "08:00",
    },
    "schedule": {
        "poll_minutes": 10,
        "search_queries_per_loop": 4,
    },
    "filters": {
        "max_age_days": 30,
    },
    "sources": {
        "nmc_weather": {"enabled": True, "interval": 1800, "title": "德清天气预报（中央气象台）"},
        "nmc_alarm": {"enabled": True, "interval": 300, "title": "气象灾害预警（德清/湖州/浙江）"},
        "openmeteo": {"enabled": False, "interval": 3600, "title": "德清天气预报（Open-Meteo 备用）"},
        "ruankao": {"enabled": True, "interval": 1800, "title": "软考官网公告与考试安排"},
        "ruankao_signup": {"enabled": True, "interval": 1800, "title": "软考报名平台（浙江考区时间）"},
        "deqing_gov": {"enabled": True, "interval": 1800, "title": "德清县人民政府公告公示"},
        "huzhou_hrss": {"enabled": True, "interval": 1800, "title": "湖州市人社局事业单位考录"},
        "huzhou_gov": {"enabled": True, "interval": 3600, "title": "湖州市人民政府门户"},
        "chinacdc": {"enabled": True, "interval": 3600, "title": "中国疾控中心健康提示"},
        "dqnews": {"enabled": True, "interval": 3600, "title": "德清新闻网"},
        "bing_search": {"enabled": True, "interval": 1800, "title": "网页搜索线索（必应+360）"},
        "news_rss": {"enabled": True, "interval": 1800, "title": "全国/国际新闻与政策资讯",
                      "feeds": NEWS_FEEDS, "keywords": NEWS_INTEREST_KEYWORDS},
        "weibo_hot": {"enabled": True, "interval": 1800, "title": "微博热搜（大众热点）"},
        "hot_boards": {"enabled": True, "interval": 1800, "title": "大众热榜（百度/头条/抖音）"},
        "hzhr": {"enabled": True, "interval": 1800, "title": "湖州人才网招聘公告"},
        "wjw_hz": {"enabled": True, "interval": 3600, "title": "湖州市卫健委（疫苗/门诊/健康）"},
    },
    "search_queries": DEFAULT_SEARCH_QUERIES,
    "notify": {
        "desktop_popup": True,
        "sound": True,
        "popup_seconds": 12,
        "serverchan_key": "",
        "webhook_url": "",
        "email": {
            "enabled": False,
            "smtp_host": "smtp.example.com",
            "smtp_port": 465,
            "use_ssl": True,
            "username": "",
            "password": "",
            "to": "",
            "digest_mode": True,
            "digest_hours": 4,
            "min_level": 60,
            "knowledge_enabled": True, "knowledge_time": "18:00", "knowledge_limit": 5,
            "urgent_immediate": True,
            # 邮件回复评价闭环（IMAP 读取回复）与早安简报合并重要事项
            "feedback_enabled": True, "imap_host": "", "imap_port": 993,
            "brief_digest_limit": 3,
        },
    },
    "web": {"host": "127.0.0.1", "port": 8765, "open_browser": True},
}

MASK = "********"


def deep_merge(base, patch):
    """把 patch 深度合并进 base（返回新对象，不修改入参）。列表整体替换。"""
    out = copy.deepcopy(base)
    if not isinstance(patch, dict):
        return out
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _normalize(cfg):
    """修正类型/范围，防止界面误操作把配置弄坏。"""
    if not isinstance(cfg, dict):
        cfg = {}
    # V1.1 defaulted both hot sources off. Upgrade that specific configuration
    # once; existing V1 settings and subsequent explicit switches are preserved.
    old_policy=cfg.get("policy")
    old_sources=cfg.get("sources") if isinstance(cfg.get("sources"),dict) else {}
    restore_hot=isinstance(old_policy,dict) and old_policy.get("enabled",True) and "hot_radar" not in old_policy and all(
        isinstance(old_sources.get(k),dict) and old_sources[k].get("enabled") is False for k in ("weibo_hot","hot_boards"))
    cfg = deep_merge(DEFAULT_CONFIG, cfg)
    if restore_hot:
        for key in ("weibo_hot","hot_boards"):
            cfg["sources"][key]["enabled"]=True
    # 兼容列表被整体替换为空的情况
    if not cfg.get("search_queries"):
        cfg["search_queries"] = list(DEFAULT_SEARCH_QUERIES)
    if not isinstance(cfg.get("policy"),dict):
        cfg["policy"] = copy.deepcopy(DEFAULT_CONFIG["policy"])
    cfg["policy"]["enabled"] = bool(cfg["policy"].get("enabled", True))
    if not isinstance(cfg["policy"].get("family_opportunity_queries"),list):
        cfg["policy"]["family_opportunity_queries"] = list(FAMILY_OPPORTUNITY_QUERIES)
    if not isinstance(cfg["policy"].get("hot_radar"),dict):
        cfg["policy"]["hot_radar"]=copy.deepcopy(RADAR_DEFAULTS)
    r=cfg["policy"]["hot_radar"]
    r["enabled"]=bool(r.get("enabled",True))
    if not isinstance(r.get("interests"),list):
        r["interests"]=list(RADAR_DEFAULTS["interests"])
    r["interests"]=[str(v).strip()[:200] for v in r["interests"] if str(v).strip()][:20]
    llm = cfg["llm"]
    try:
        llm["timeout"] = max(10, min(600, int(llm.get("timeout", 120))))
    except Exception:
        llm["timeout"] = 120
    try:
        llm["batch_size"] = max(1, min(12, int(llm.get("batch_size", 5))))
    except Exception:
        llm["batch_size"] = 5
    try:
        llm["max_per_loop"] = max(1, min(100, int(llm.get("max_per_loop", 20))))
    except Exception:
        llm["max_per_loop"] = 20
    try:
        llm["prescreen_min_level"] = max(0, min(100, int(llm.get("prescreen_min_level", 50))))
    except Exception:
        llm["prescreen_min_level"] = 50
    try:
        llm["daily_budget"] = max(10, min(5000, int(llm.get("daily_budget", 120))))
    except Exception:
        llm["daily_budget"] = 120
    try:
        llm["max_tokens"] = max(200, min(8000, int(llm.get("max_tokens", 1400))))
    except Exception:
        llm["max_tokens"] = 1400
    try:
        llm["temperature"] = max(0.0, min(1.5, float(llm.get("temperature", 0.2))))
    except Exception:
        llm["temperature"] = 0.2
    th = cfg["thresholds"]
    for k in ("notify", "silent_min_level"):
        try:
            th[k] = max(0, min(100, int(th.get(k, 60))))
        except Exception:
            th[k] = 60
    try:
        cfg["schedule"]["poll_minutes"] = max(2, min(240, int(cfg["schedule"].get("poll_minutes", 10))))
    except Exception:
        cfg["schedule"]["poll_minutes"] = 10
    flt = cfg.get("filters")
    if not isinstance(flt, dict):
        flt = {"max_age_days": 30}
        cfg["filters"] = flt
    try:
        flt["max_age_days"] = max(1, min(365, int(flt.get("max_age_days", 30))))
    except Exception:
        flt["max_age_days"] = 30
    llm["disable_thinking"] = bool(llm.get("disable_thinking", True))
    em = (cfg.get("notify") or {}).get("email")
    if not isinstance(em, dict):
        em = {}
        cfg["notify"]["email"] = em
    if not isinstance(em.get("enabled"), bool):
        em["enabled"] = False
    try:
        em["smtp_port"] = max(1, min(65535, int(em.get("smtp_port") or 465)))
    except Exception:
        em["smtp_port"] = 465
    try:
        em["digest_hours"] = max(1, min(48, int(em.get("digest_hours") or 4)))
    except Exception:
        em["digest_hours"] = 4
    try:
        em["min_level"] = max(0, min(100, int(em.get("min_level", th.get("notify", 60)))))
    except Exception:
        em["min_level"] = int(th.get("notify", 60))
    em["digest_mode"] = bool(em.get("digest_mode", True))
    em["knowledge_enabled"] = bool(em.get("knowledge_enabled",True))
    em["urgent_immediate"] = bool(em.get("urgent_immediate",True))
    em["feedback_enabled"] = bool(em.get("feedback_enabled", True))
    em["imap_host"] = str(em.get("imap_host") or "").strip()
    try:
        em["imap_port"] = max(1, min(65535, int(em.get("imap_port") or 993)))
    except (TypeError, ValueError):
        em["imap_port"] = 993
    try:
        em["brief_digest_limit"] = max(0, min(5, int(em.get("brief_digest_limit", 3))))
    except (TypeError, ValueError):
        em["brief_digest_limit"] = 3
    try:
        em["knowledge_limit"]=max(1,min(20,int(em.get("knowledge_limit",5))))
    except (ValueError,TypeError):
        em["knowledge_limit"]=5
    try:
        em["knowledge_batch"]=max(1,min(20,int(em.get("knowledge_batch",8))))
    except (ValueError,TypeError):
        em["knowledge_batch"]=8
    try:
        em["knowledge_interval_hours"]=max(1,min(24,int(em.get("knowledge_interval_hours",3))))
    except (ValueError,TypeError):
        em["knowledge_interval_hours"]=3
    try:
        h,m=map(int,str(em.get("knowledge_time","18:00")).split(":"))
        assert 0<=h<24 and 0<=m<60
        em["knowledge_time"]=f"{h:02d}:{m:02d}"
    except (ValueError,TypeError,AssertionError):
        em["knowledge_time"]="18:00"
    em["use_ssl"] = bool(em.get("use_ssl", True))
    try:
        cfg["schedule"]["search_queries_per_loop"] = max(1, min(10, int(cfg["schedule"].get("search_queries_per_loop", 4))))
    except Exception:
        cfg["schedule"]["search_queries_per_loop"] = 4
    try:
        cfg["web"]["port"] = max(1024, min(65535, int(cfg["web"].get("port", 8765))))
    except Exception:
        cfg["web"]["port"] = 8765
    if not isinstance(cfg.get("search_queries"), list):
        cfg["search_queries"] = list(DEFAULT_SEARCH_QUERIES)
    cfg["search_queries"] = [str(q).strip() for q in cfg["search_queries"] if str(q).strip()]
    if not cfg["search_queries"]:
        cfg["search_queries"] = list(DEFAULT_SEARCH_QUERIES)
    return cfg


class Config:
    """线程安全的配置对象。"""

    def __init__(self, path=CONFIG_PATH):
        self.path = path
        self._lock = threading.RLock()
        self._data = None
        self.reload()

    def reload(self):
        with self._lock:
            raw = {}
            if os.path.exists(self.path):
                try:
                    with open(self.path, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                except Exception:
                    # 配置文件损坏时备份，避免丢失用户手改内容
                    try:
                        os.replace(self.path, self.path + ".broken")
                    except Exception:
                        pass
                    raw = {}
            self._data = _normalize(raw)
            return copy.deepcopy(self._data)

    def get(self):
        with self._lock:
            return copy.deepcopy(self._data)

    def save(self):
        with self._lock:
            data = json.dumps(self._data, ensure_ascii=False, indent=2)
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(data)
            os.replace(tmp, self.path)

    def update(self, patch):
        """深度合并更新配置；api_key 传空字符串或 MASK 时不覆盖原值。"""
        with self._lock:
            patch = copy.deepcopy(patch or {})
            if isinstance(patch, dict):
                if patch.get("api_key", None) in ("", MASK):
                    patch.pop("api_key", None)
                if "api_key_configured" in patch or "api_key_hint" in patch:
                    patch.pop("api_key_configured", None)
                    patch.pop("api_key_hint", None)
                if isinstance(patch.get("notify"), dict):
                    n = patch["notify"]
                    if n.get("clear_serverchan"):
                        self._data["notify"]["serverchan_key"] = ""
                    for k in ("clear_serverchan", "serverchan_configured", "serverchan_key",
                              "password_configured"):
                        if k in n and (k in ("clear_serverchan", "serverchan_configured",
                                             "password_configured") or n.get(k) in ("", MASK)):
                            n.pop(k, None)
                    em = n.get("email")
                    if isinstance(em, dict):
                        if em.get("password") in ("", MASK):
                            em.pop("password", None)
                        em.pop("password_configured", None)
                        em.pop("clear_password", None)
                if isinstance(patch.get("llm"), dict) and patch["llm"].get("api_key_clear"):
                    self._data["api_key"] = ""
                    patch["llm"].pop("api_key_clear", None)
            self._data = _normalize(deep_merge(self._data, patch))
            self.save()
            return copy.deepcopy(self._data)

    def public(self):
        """返回给前端的安全视图：隐藏密钥明文。"""
        with self._lock:
            d = copy.deepcopy(self._data)
        key = d.get("api_key", "")
        d["api_key"] = MASK if key else ""
        d["api_key_configured"] = bool(key)
        d["api_key_hint"] = (key[:3] + "…" + key[-2:]) if len(key) > 8 else ("已配置" if key else "")
        sc = d["notify"].get("serverchan_key", "")
        d["notify"]["serverchan_key"] = MASK if sc else ""
        d["notify"]["serverchan_configured"] = bool(sc)
        em = d["notify"].get("email", {})
        if em.get("password"):
            em["password"] = MASK
        em["password_configured"] = bool(self._data["notify"].get("email", {}).get("password"))
        return d

    def plain(self):
        with self._lock:
            return copy.deepcopy(self._data)
