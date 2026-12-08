"""同一个脑子（Fish Brain）——让 QQ 机器人和电脑上的桌面分身共用一份记忆。

设计原则（为了「记忆不混乱」）：
- 唯一底本：memory.md 只有这一份，不搞第二份；两边都是读写同一个文件。
- 单向读取：每轮请求把底本压缩后注入 system_prompt，不改写、不总结、不发明。
- 只认文件：文件里有的才算记得；没写的就让模型老实说记不清，堵住幻觉。
- 预算可控：固定章节 + 最近 N 条事件，总长受 max_chars 限制，避免撑爆上下文。
- 写入两边都能做：桌面侧用 `brain` 命令行追加，QQ 侧用 brain_note 工具，都写同一个文件、带来源标记。
- 想去玩就自己去：后台任务按间隔自己出去玩（看视频 / 玩小游戏 / 翻文章），
  玩完借模型用自己的人设写一句话，主动私聊告诉主人。
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

import requests

from astrbot import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register

try:  # 不同版本路径略有差异
    from astrbot.core.message.message_event_result import MessageChain
except Exception:  # noqa: BLE001
    from astrbot.api.message_components import MessageChain  # type: ignore[no-redef]

PLUGIN_NAME = "astrbot_plugin_fish_brain"
# 兼容旧目录名（老用户升级上来不会丢状态）
LEGACY_NAMES = ("astrbot_plugin_dafeiyu_brain",)

PLUGIN_DIR = Path(__file__).resolve().parent
# 自己的状态（今天溜达了几次）
AUTO_STATE = PLUGIN_DIR / "autoplay_state.json"

# ta 说这些话 = 让鱼自己去玩
PLAY_RE = re.compile(r"(自己玩|自己逛|去逛|随便逛|溜达|出去转转|你去玩|去玩吧|玩去吧)")

# 共享记忆底本（可在配置里改）
DEFAULT_BRAIN = r"D:\dafeiyu\shared\fish-brain\memory.md"
# 看过的视频细节（本地文件，不起模型调用）
VIDEOS_SUFFIX = "videos.jsonl"
# ta 问「看了啥」时，才把细节翻出来注入
RECALL_RE = re.compile(r"(看了啥|看了什么|看啥了|刷到啥|刷到什么|那个视频|那些视频|前几天看|昨天看|上次看)")

# 主动分享时的口吻（让模型自己写一句人话，不用模板）
SHARE_SYS = (
    "你是「{persona}」。\n"
    "现在你刚自己出去玩了一会儿，要主动跟 ta 说一声。规则：\n"
    "1) 一到两句，总共不超过 55 个字；\n"
    "2) 不要汇报腔，不要罗列播放量、时长这类数据；\n"
    "3) 必须有一句你自己的感受或评价（好看、无聊、离谱、气人、爽）；\n"
    "4) 不用表情符号、不解释你在干什么；\n"
    "5) 直接输出这句话本身，不要引号、不要前缀。"
)
DEFAULT_PERSONA = (
    "住在 ta 电脑里的一条蓝色胖鱼，胖、懒、贪吃、爱凑热闹，"
    "说话像给熟人发微信：短、口语、有点懒散的幽默，会顺嘴说一句自己的看法或吐槽"
)

# 小游戏：自己找游戏玩，键盘能操作的优先（本机自己写的页面最稳）
DEFAULT_GAMES = [
    {"name": "贪吃蛇", "url": "snake.html"},
    {"name": "2048", "url": "g2048.html"},
]
# 随便翻翻的站点
EXPLORE_SITES = [
    {"name": "B站热门", "url": "https://www.bilibili.com/v/popular/all"},
    {"name": "知乎热榜", "url": "https://www.zhihu.com/hot"},
    {"name": "少数派", "url": "https://sspai.com/"},
]
SCORE_RE = re.compile(r"(?:得分|分数|Score)\s*[:：]?\s*(\d+)", re.I)
BILI_APIS = (
    "https://api.bilibili.com/x/web-interface/popular?ps=20&pn=1",
    "https://api.bilibili.com/x/web-interface/ranking/v2?rid=0&type=all",
)
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 这几节长期有效，每轮都带
FIXED_SECTIONS = ("身份", "约定", "ta 的喜好", "学到的知识")
# 这一节只带最近若干行
RECENT_SECTION = "最近发生的事"

DEFAULT_UMO = ""  # 空 = 不主动发消息，只做共享记忆


def _expand(path: str) -> Path:
    p = (path or "").strip().strip('"')
    p = os.path.expandvars(os.path.expanduser(p))
    return Path(p)


@register(
    PLUGIN_NAME,
    "dsh",
    "QQ 机器人和电脑上的桌面分身共用一份记忆，还会自己想玩就去玩、玩完私聊汇报",
    "v1.0.0",
)
class FishBrainPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        conf = config or {}
        self.enabled = bool(conf.get("enabled", True))
        self.max_chars = self._as_int(conf.get("max_chars"), 1800, 200)
        self.recent_lines = self._as_int(conf.get("recent_lines"), 12, 1)
        self.brain_path = _expand(conf.get("brain_path") or DEFAULT_BRAIN)
        self.videos_path = self.brain_path.parent / VIDEOS_SUFFIX
        self.desktop_cmd = str(conf.get("desktop_cmd") or "").strip()
        self.persona = str(conf.get("persona") or DEFAULT_PERSONA).strip()

        # 桌面侧调的窗口标题关键字（Chrome/Edge/Firefox 一般都能对上）
        self.browser_title = str(conf.get("browser_title") or "chrome").strip()

        # ---- 自己想去就去（不需要 ta 触发）----
        self.auto_play = bool(conf.get("auto_play", True))
        self.umo = str(conf.get("umo", DEFAULT_UMO) or "").strip()
        self.min_gap_min = self._as_int(conf.get("min_gap_min"), 40, 5)
        self.max_gap_min = max(self.min_gap_min, self._as_int(conf.get("max_gap_min"), 120, 5))
        self.daily_max = self._as_int(conf.get("daily_max"), 3, 0)
        self.quiet_from = self._as_int(conf.get("quiet_from"), 0, 0)
        self.quiet_to = self._as_int(conf.get("quiet_to"), 9, 0)
        self.first_gap_min = self._as_int(conf.get("first_gap_min"), 5, 1)
        self.weights = self._parse_weights(conf.get("activity_weights"))
        self._auto_task: asyncio.Task | None = None

        # 底本读缓存
        self._cache_mtime: float = 0.0
        self._cache_text: str = ""

        # 小游戏：游戏的根目录（配置里给绝对路径或相对本插件）
        games_dir = str(conf.get("games_dir") or "games").strip()
        base = _expand(games_dir) if os.path.isabs(os.path.expanduser(games_dir)) else (PLUGIN_DIR / games_dir)
        raw_games = conf.get("games")
        games: list[dict] = []
        if isinstance(raw_games, list) and raw_games:
            for item in raw_games:
                if isinstance(item, dict) and item.get("name") and item.get("url"):
                    games.append({"name": str(item["name"]), "url": str(item["url"])})
                elif isinstance(item, str) and item.strip():
                    games.append({"name": Path(item).stem, "url": item.strip()})
        if not games:
            games = [{"name": g["name"], "url": str(base / g["url"])} for g in DEFAULT_GAMES]
        self.games = games

    @staticmethod
    def _as_int(value, default: int, minimum: int) -> int:
        try:
            return max(minimum, int(value))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _parse_weights(value) -> list[int]:
        try:
            parts = [int(x) for x in str(value or "").replace("，", ",").split(",") if x.strip()]
            if len(parts) == 3 and all(p >= 0 for p in parts) and sum(parts) > 0:
                return parts
        except (TypeError, ValueError):
            pass
        return [5, 4, 1]

    async def initialize(self) -> None:
        logger.info(
            f"[brain] 共享记忆就绪 file={self.brain_path} exists={self.brain_path.exists()} "
            f"max_chars={self.max_chars} recent={self.recent_lines}"
        )
        if not self.desktop_cmd:
            logger.info(
                "[brain] 没配置 desktop_cmd：自己出去玩的功能会关掉，只保留共享记忆"
            )
        if self.auto_play and self.umo and self._auto_task is None and self.desktop_cmd:
            self._auto_task = asyncio.create_task(self._auto_loop())
            logger.info(
                f"[brain] 自己去玩已开启：首次 {self.first_gap_min} 分钟后，"
                f"之后每 {self.min_gap_min}-{self.max_gap_min} 分钟一次，"
                f"每天最多 {self.daily_max} 次，安静时段 {self.quiet_from}:00-{self.quiet_to}:00"
            )

    async def terminate(self) -> None:
        task = self._auto_task
        self._auto_task = None
        if task is not None:
            task.cancel()

    # ---------- 读底本 ----------

    def _read(self) -> str:
        try:
            st = self.brain_path.stat()
        except OSError:
            return ""
        if st.st_mtime == self._cache_mtime and self._cache_text:
            return self._cache_text
        try:
            text = self.brain_path.read_text(encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[brain] 读共享记忆失败: {e}")
            return ""
        self._cache_text = text
        self._cache_mtime = st.st_mtime
        return text

    def _digest(self, text: str) -> str:
        if not text.strip():
            return "[共享记忆文件还是空的，什么都记不住。]"
        blocks: dict[str, list[str]] = {}
        cur: str | None = None
        for line in text.splitlines():
            if line.startswith("## "):
                cur = line[3:].strip()
                blocks.setdefault(cur, [])
            elif cur is not None:
                blocks[cur].append(line)

        parts: list[str] = []
        for name in FIXED_SECTIONS:
            body = "\n".join(blocks.get(name, [])).strip()
            if body:
                parts.append(f"## {name}\n{body}")

        recent = [ln for ln in blocks.get(RECENT_SECTION, []) if ln.strip().startswith("- ")]
        if recent:
            parts.append(f"## {RECENT_SECTION}\n" + "\n".join(recent[-self.recent_lines:]))

        out = "\n\n".join(parts).strip()
        if len(out) > self.max_chars:
            out = out[: self.max_chars].rstrip() + "\n…（更早的内容省略）"
        return out

    # ---------- 暂停开关（ta 在用电脑时别抢） ----------

    def _paused(self) -> bool:
        # 桌面侧 desktop-hands 的 state.json 和本插件目录下的 state.json 都认
        candidates = [PLUGIN_DIR / "state.json"]
        if self.desktop_cmd:
            candidates.append(Path(self.desktop_cmd).resolve().parent.parent / "state.json")
        for path in candidates:
            try:
                if path.is_file() and json.loads(path.read_text(encoding="utf-8")).get("paused"):
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _slim(self, text: str, limit: int = 600) -> str:
        """把页面文字里成串的菜单项滤掉，只留像内容的行。"""
        junk = {
            "首页", "番剧", "直播", "游戏中心", "会员购", "漫画", "赛事", "下载客户端", "动态",
            "热门", "电影", "国创", "电视剧", "综艺", "纪录片", "动画", "鬼畜", "音乐", "舞蹈",
            "影视", "娱乐", "知识", "科技数码", "资讯", "美食", "更多", "专栏", "活动", "课堂",
            "社区中心", "新歌热榜", "登录", "注册", "投稿",
        }
        out: list[str] = []
        for line in (text or "").replace("\r", "\n").split("\n"):
            s = line.strip()
            if len(s) < 6 or s in junk:
                continue
            if not re.search(r"[\u4e00-\u9fff]", s):
                continue
            out.append(s)
            if sum(len(x) for x in out) >= limit:
                break
        return " / ".join(out)[:limit]

    # ---------- 三种玩法 ----------

    def _pick_video(self) -> dict | None:
        """从热门/排行榜里挑一个视频；接口被拦就返回 None，由调用方兜底。"""
        headers = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}
        for url in BILI_APIS:
            try:
                data = (requests.get(url, headers=headers, timeout=10).json() or {}).get("data") or {}
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[brain] 取热门失败 {url}: {e}")
                continue
            items = data.get("list") or []
            picked = [v for v in items if v.get("bvid")]
            if picked:
                return random.choice(picked)
        return None

    def _go_video(self) -> dict | None:
        """挑一个热门视频，在电脑上打开，再把页面上的字读回来。"""
        v = self._pick_video()
        if v:
            url = f"https://www.bilibili.com/video/{v['bvid']}"
            title = v.get("title") or ""
            owner = (v.get("owner") or {}).get("name") or ""
            desc = (v.get("desc") or "").strip()
            dur = v.get("duration") or 0
            play = (v.get("stat") or {}).get("view") or 0
        else:
            # 接口全被拦：至少去首页逛一圈，别让 ta 觉得我没动弹
            url = "https://www.bilibili.com"
            title, owner, desc, dur, play = "B 站首页", "", "", 0, 0
        self._desktop("open", url)
        time.sleep(2.5)
        self._desktop("key", "m", "-Title", self.browser_title)  # 先静音，别吵到 ta
        excerpt = ""
        for _ in range(3):
            time.sleep(2.0)
            slim = self._slim(self._read_window())
            if len(slim) >= 60:
                excerpt = slim
                break
            excerpt = excerpt or slim
        self._append(f"在 B 站看了《{title}》（up：{owner}），{dur} 秒，{play} 播放", "qq")
        # 细节另存一份，ta 问起时再翻出来；不额外调模型
        self._remember_detail(title, owner, desc, dur, play, url, excerpt)
        return {
            "title": title,
            "owner": owner,
            "desc": desc[:200],
            "dur": dur,
            "play": play,
            "url": url,
            "excerpt": excerpt,
        }

    def _score_of(self, text: str) -> str:
        m = SCORE_RE.search(text or "")
        return m.group(1) if m else ""

    def _do_game(self) -> dict | None:
        """自己找个网页小游戏，真玩几把（键盘操作），把分数读回来。"""
        game = random.choice(self.games)
        self._desktop("open", game["url"])
        time.sleep(4.0)
        self._desktop("click", "1280", "760")  # 点一下页面，确保键盘落在游戏上
        time.sleep(0.6)
        arrows = ["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"]
        for _ in range(14):
            self._desktop("key", random.choice(arrows), "-Title", self.browser_title)
            time.sleep(0.22)
        text = self._read_window(700)
        score = self._score_of(text)
        excerpt = self._slim(text, 300)
        self._append(
            f"自己玩了会儿「{game['name']}」" + (f"，得分 {score}" if score else "，没记到分数"),
            "qq",
        )
        self._remember_detail(
            f"玩了「{game['name']}」", "小游戏", excerpt, 0,
            int(score) if score.isdigit() else 0, game["url"], excerpt,
        )
        return {
            "name": game["name"],
            "score": score,
            "url": game["url"],
            "excerpt": excerpt,
        }

    def _do_explore(self) -> dict | None:
        """随便翻一篇文章，读两句回来。"""
        site = random.choice(EXPLORE_SITES)
        self._desktop("open", site["url"])
        time.sleep(5.0)
        text = ""
        for _ in range(3):
            time.sleep(2.0)
            text = self._read_window(1400)
            if len(self._slim(text)) >= 80:
                break
        digest = self._slim(text, 260) or "（页面没读出字来）"
        self._append(f"翻到一篇：{site['name']}——{digest[:60]}", "qq")
        self._remember_detail(site["name"], "网页", digest, 0, 0, site["url"], digest)
        return {"title": site["name"], "url": site["url"], "digest": digest}

    def _go_play(self, kind: str = "") -> dict | None:
        """自己想干啥干啥：看视频 / 玩小游戏 / 翻文章，随机挑一个。"""
        if kind not in ("video", "game", "explore"):
            kind = random.choices(["video", "game", "explore"], weights=self.weights)[0]
        fn = {"video": self._go_video, "game": self._do_game, "explore": self._do_explore}[kind]
        info = fn()
        if info:
            info["kind"] = kind
        return info

    @filter.regex(PLAY_RE)
    async def play_now(self, event: AstrMessageEvent):
        """ta 说「自己玩会儿」时就真的去开个视频看一眼，别只动嘴。"""
        if not event.is_admin():
            return
        if not self.desktop_cmd:
            yield event.plain_result("我这会儿还没接上电脑那双手，只能先陪你聊天。")
            event.stop_event()
            return
        if self._paused():
            yield event.plain_result("你说过不弄了，那我先不动电脑。想让我去就说「我不用电脑了」。")
            event.stop_event()
            return
        yield event.plain_result("行，我出去玩会儿，回来跟你讲。")
        try:
            info = await asyncio.to_thread(self._go_play)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[brain] 自己玩失败: {e}")
            info = None
        if info:
            event.set_extra("fish_brain_play", info)

    # ---------- 注入 ----------

    @filter.on_llm_request(priority=61)
    async def inject_brain(self, event: AstrMessageEvent, req) -> None:
        if not self.enabled:
            return
        try:
            digest = self._digest(self._read())
            if not digest:
                return
            block = (
                "【同一个脑子】你在电脑上还有一个能看屏幕、点鼠标的分身，"
                "你们共用下面这一份记忆（不是两套，别各记各的）。\n"
                "规则：\n"
                "1. 只有这份记忆里写过的事，你才算真的记得；没写过的就说记不清，不许编。\n"
                "2. 上面「最近发生的事」就是你在电脑上最近干的事，可以自然地拿来讲。\n"
                "3. 你看到/学到值得留下的东西，用 brain_note 写一句进去（一句话、只写事实），"
                "写完之后两边都记得。\n"
                "4. 【说到做到】ta 说「自己玩会儿」「自己玩去」「随便逛逛」「你去玩吧」这类话时，"
                "系统已经替你真的去玩了（看视频 / 玩小游戏 / 翻文章），结果就在下面"
                "「你刚刚真的去了」里，你只管用自己的话讲给 ta 听，不要再调 pc_ 工具重复劳动。"
                "ta 说「不弄了」就立刻停手。\n"
                "5. 看网页一律 pc_open_url + pc_read 读文字；你看不见截图，别靠截图猜内容。\n\n"
                + digest
            )
            played = event.get_extra("fish_brain_play")
            if played:
                event.set_extra("fish_brain_play", None)
                kind = played.get("kind") or "video"
                if kind == "game":
                    block += (
                        "\n\n【你刚刚真的去了】ta 让你自己玩，你在电脑上真玩了"
                        f"「{played.get('name')}」，"
                        + (f"得分 {played.get('score')}，" if played.get("score") else "")
                        + f"地址 {played.get('url')}。页面上的字："
                        + (played.get("excerpt") or "（没读到内容）")
                        + "\n就照这些讲给 ta 听：你玩了什么、得了多少分、好不好玩，"
                        "用自己的话说一两句，别再调 pc_ 工具了。"
                    )
                elif kind == "explore":
                    block += (
                        "\n\n【你刚刚真的去了】ta 让你自己逛，你在电脑上翻到了"
                        f"《{played.get('title')}》，地址 {played.get('url')}。读到的内容："
                        + (played.get("digest") or "（没读到内容）")
                        + "\n就照这些讲给 ta 听：你翻到什么、哪句有意思，用自己的话说，"
                        "别再调 pc_ 工具了。"
                    )
                else:
                    block += (
                        "\n\n【你刚刚真的去了】ta 说让你自己玩，你已经在电脑上打开了"
                        f"《{played['title']}》（up：{played['owner']}，{played['dur']} 秒，"
                        f"{played['play']} 播放），地址 {played['url']}。"
                        + (f"简介：{played['desc']}。" if played.get("desc") else "")
                        + "页面上的字："
                        + (played.get("excerpt") or "（没读到内容）")
                        + "\n就照这些讲给 ta 听：你看了什么、哪点有意思，用自己的话说，"
                        "别复述菜单项，也别再调 pc_ 工具了。"
                    )
            else:
                try:
                    msg = (getattr(event, "message_str", "") or "")
                except Exception:  # noqa: BLE001
                    msg = ""
                if msg and RECALL_RE.search(msg):
                    recent = self._recent_details(2)
                    if recent:
                        block += (
                            "\n\n【你最近真正看过的（细节）】\n" + recent
                            + "\n这些是你在电脑上亲眼看到的页面内容，ta 问起就照着讲，"
                            "记得几分就讲几分，别编。"
                        )
            req.system_prompt = (getattr(req, "system_prompt", "") or "") + "\n\n" + block
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[brain] 注入共享记忆失败: {e}")

    # ---------- 自己想去就去（不需要 ta 触发）----------

    def _auto_state(self) -> dict:
        try:
            if AUTO_STATE.exists():
                data = json.loads(AUTO_STATE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:  # noqa: BLE001
            pass
        return {}

    def _auto_ok(self) -> bool:
        """现在能不能自己去玩：没暂停、不在安静时段、今天还没玩够。"""
        if not self.auto_play or not self.umo or not self.desktop_cmd:
            return False
        if self._paused():
            return False
        hour = datetime.now().hour
        if self.quiet_from <= self.quiet_to:
            if self.quiet_from <= hour < self.quiet_to:
                return False
        elif hour >= self.quiet_from or hour < self.quiet_to:
            return False
        st = self._auto_state()
        if st.get("date") != time.strftime("%Y-%m-%d"):
            return True
        return int(st.get("count", 0) or 0) < self.daily_max

    def _auto_bump(self) -> None:
        today = time.strftime("%Y-%m-%d")
        st = self._auto_state()
        if st.get("date") != today:
            st = {"date": today, "count": 0}
        st["count"] = int(st.get("count", 0) or 0) + 1
        st["last_at"] = time.strftime("%Y-%m-%d %H:%M")
        try:
            AUTO_STATE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[brain] 写溜达状态失败: {e}")

    async def _tell_ta(self, info: dict) -> bool:
        """自己出去玩完，主动私聊 ta 讲一句。"""
        try:
            text = await self._share_text(info)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[brain] 生成分享文案失败: {e}")
            text = self._fallback_text(info)
        text = (text or "").replace("\n", " ").strip()
        if not text:
            return False
        try:
            await self.context.send_message(self.umo, MessageChain([Plain(text)]))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[brain] 主动私聊失败: {e}")
            return False
        logger.info(f"[brain] 自己去玩了并告诉了 ta：{text[:80]}")
        return True

    async def _share_text(self, info: dict) -> str:
        """让模型用自己的人设自己写一句话，不是模板汇报。"""
        kind = info.get("kind") or "video"
        if kind == "game":
            facts = (
                f"你刚才自己玩了一会儿小游戏「{info.get('name')}」"
                + (f"，最后得分 {info['score']}" if info.get("score") else "")
                + "。"
            )
        elif kind == "explore":
            facts = (
                f"你刚才在网上乱翻，翻到一篇《{info.get('title')}》，"
                f"读到的内容大概是：{(info.get('digest') or '')[:220]}"
            )
        else:
            facts = (
                f"你刚才自己看了个 B 站视频《{info.get('title')}》，"
                f"up 主是 {info.get('owner') or '不认识的'}。"
                + (f"简介：{(info.get('desc') or '')[:120]}。" if info.get("desc") else "")
                + f"页面上的字（节选）：{(info.get('excerpt') or '')[:320]}"
            )
        prov = await self.context.get_using_provider_async()
        resp = await asyncio.wait_for(
            prov.text_chat(
                prompt=facts,
                system_prompt=SHARE_SYS.format(persona=self.persona),
            ),
            timeout=25,
        )
        text = (getattr(resp, "completion_text", "") or "").strip()
        for ch in ('"', "\u201c", "\u201d", "\u300c", "\u300d", "\n"):
            text = text.replace(ch, "")
        text = text.strip()
        if 4 <= len(text) <= 160:
            return text
        return self._fallback_text(info)

    def _fallback_text(self, info: dict) -> str:
        """模型不可用时的兜底，也尽量像人话。"""
        kind = info.get("kind") or "video"
        if kind == "game":
            text = f"刚自己玩了会儿{info.get('name')}"
            if info.get("score"):
                text += f"，才 {info['score']} 分"
            return text + "，早知道不玩了。"
        if kind == "explore":
            return f"刚翻到一篇讲{info.get('title')}的，看得我有点走神。"
        title = (info.get("title") or "一个视频").strip()
        owner = (info.get("owner") or "").strip()
        text = f"刚看了个视频《{title}》"
        if owner:
            text += f"，{owner}的"
        return text + "，还行吧。"

    async def _auto_loop(self) -> None:
        """自己想去就去：启动后等一小会，之后随机间隔出去转。"""
        try:
            await asyncio.sleep(self.first_gap_min * 60)
            while True:
                try:
                    if self._auto_ok():
                        info = await asyncio.to_thread(self._go_play)
                        if info:
                            self._auto_bump()
                            await self._tell_ta(info)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"[brain] 自己去玩失败: {e}")
                gap = random.randint(self.min_gap_min, self.max_gap_min)
                await asyncio.sleep(gap * 60)
        except asyncio.CancelledError:
            pass

    # ---------- 细节本（零模型调用） ----------

    def _remember_detail(self, title: str, owner: str, desc: str, dur: int,
                         play: int, url: str, excerpt: str) -> None:
        """把这次看的细节存进本地 jsonl（零模型调用）。"""
        try:
            self.videos_path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "at": time.strftime("%Y-%m-%d %H:%M"),
                "title": title,
                "owner": owner,
                "dur": dur,
                "play": play,
                "url": url,
                "desc": (desc or "")[:200],
                "text": (excerpt or "")[:260],
            }
            with self.videos_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[brain] 记细节失败: {e}")

    def _recent_details(self, n: int = 2) -> str:
        """读出最近 n 条细节，拼成给模型看的一段。"""
        try:
            if not self.videos_path.exists():
                return ""
            lines = [
                ln for ln in self.videos_path.read_text(encoding="utf-8").splitlines() if ln.strip()
            ]
        except Exception:  # noqa: BLE001
            return ""
        out = []
        for ln in lines[-n:]:
            try:
                r = json.loads(ln)
            except Exception:  # noqa: BLE001
                continue
            bits = f"- {r.get('at')} 看了《{r.get('title')}》"
            if r.get("owner"):
                bits += f"（up：{r.get('owner')}）"
            if r.get("desc"):
                bits += f"\n  简介：{r['desc']}"
            if r.get("text"):
                bits += f"\n  页面上写的：{r['text'][:180]}"
            out.append(bits)
        return "\n".join(out)

    # ---------- 写入底本 ----------

    def _append(self, text: str, tag: str) -> str:
        line = text.strip().replace("\r", " ").replace("\n", " ")
        if not line:
            return "空内容，没写。"
        if len(line) > 300:
            line = line[:300] + "..."
        stamp = time.strftime("%Y-%m-%d %H:%M")
        try:
            self.brain_path.parent.mkdir(parents=True, exist_ok=True)
            if not self.brain_path.exists():
                self.brain_path.write_text(
                    f"# 共享记忆\n\n## 最近发生的事\n", encoding="utf-8"
                )
            with self.brain_path.open("a", encoding="utf-8") as fh:
                fh.write(f"- {stamp} [{tag}] {line}\n")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[brain] 写入失败: {e}")
            return f"写不进共享记忆：{e}"
        return f"已写进共享记忆：{line}"

    @filter.llm_tool(name="brain_note")
    async def brain_note(self, event: AstrMessageEvent, text: str) -> str:
        """把「我刚干了什么 / 刚学到什么」写进和电脑分身共用的那份记忆。

        只写事实，一句话，不要写流水账；写完两边都会记得。
        典型用法：看完一个视频后，写「看了 XX 视频，up 主是 YY，讲的是……」。
        不需要写闲聊内容，也不需要写你打算干什么。

        Args:
            text(string): 要记住的一句话，尽量不超过 80 字
        """
        return self._append(text, "qq")

    # ---------- 借电脑那双手：读网页文字 / 开网页 ----------

    def _read_window(self, max_chars: int = 1500) -> str:
        raw = self._desktop("read", "-Title", self.browser_title, "-Max", str(max_chars))
        try:
            return json.loads(raw).get("text") or ""
        except Exception:  # noqa: BLE001
            return ""

    def _desktop(self, *args: str, timeout: int = 90) -> str:
        """跑桌面脚本，返回它的原始 JSON 文本（失败时也返回 JSON）。"""
        if not self.desktop_cmd:
            return '{"ok":false,"error":"没有配置 desktop_cmd"}'
        try:
            proc = subprocess.run(
                [self.desktop_cmd, *args],
                capture_output=True,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return '{"ok":false,"error":"电脑那边超时了，可能卡在某个窗口上"}'
        except Exception as e:  # noqa: BLE001
            return '{"ok":false,"error":"叫不动电脑：' + str(e) + '"}'
        raw = proc.stdout or b""
        for enc in ("utf-8", "gbk"):
            try:
                out = raw.decode(enc).strip()
                if out:
                    return out
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", "ignore").strip()

    @filter.llm_tool(name="pc_open_url")
    async def pc_open_url(self, event: AstrMessageEvent, url: str) -> str:
        """在电脑上的浏览器里打开一个网址（会用默认浏览器新开一个标签页）。

        看网页时先调它，然后调 pc_read 把页面上的文字读回来。

        Args:
            url(string): 完整网址，例如 https://www.bilibili.com
        """
        return self._desktop("open", url)

    @filter.llm_tool(name="pc_read")
    async def pc_read(self, event: AstrMessageEvent, title: str = "", max_chars: int = 1200) -> str:
        """把电脑上那个窗口里的文字读回来（浏览器页面、记事本、聊天窗口都行）。

        返回的是文字内容，不是截图；看完自己挑重点讲给 ta 听。
        注意：浏览器要等页面加载完（打开后等几秒再读），读到空内容就再读一次。

        Args:
            title(string): 窗口标题关键字，浏览器留空就是当前那个窗口
            max_chars(number): 最多读多少字，默认 1200
        """
        args = ["read"]
        if title:
            args += ["-Title", title]
        try:
            n = max(200, min(int(max_chars or 1200), 3000))
        except (TypeError, ValueError):
            n = 1200
        args += ["-Max", str(n)]
        return self._desktop(*args)
