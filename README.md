# 同一个脑子 · fish-brain (AstrBot 插件)

让 **QQ 上的机器人** 和 **电脑上的桌面分身**（另一种 agent，比如 DSH / Codex / 自写的脚本）读同一份记忆文件，还能自己想玩就去玩、玩完主动私聊汇报。

> 一条鱼，一个脑子。不是两套人格各记各的。

## 它做了什么

| 能力 | 说明 |
| --- | --- |
| 共享记忆注入 | 每轮请求把 `memory.md` 压缩后追加到 system_prompt：固定章节（身份/约定/喜好/知识）+ 最近 N 条事件，字数封顶 |
| 双向写入 | QQ 侧用 `brain_note` 工具写；桌面侧用 `brain` 命令写。都写同一个文件，带来源标记 `[qq]` / `[dsh]` |
| 防幻觉 | 提示词里明确：只有文件里写过的才算记得，其它一律说记不清 |
| 自己出去玩 | 后台任务按随机间隔出去：看 B 站热门视频 / 玩网页小游戏 / 翻文章，**不需要主人触发** |
| 人设汇报 | 玩完让模型用配置的人设自己写一句话（不是模板），私聊发给主人 |
| 说到做到 | 主人说「自己玩会儿」时，直接由代码开网页、读内容，再把结果交给模型讲，不指望模型自己记得调工具 |
| 暂停开关 | 桌面侧的 `state.json` 标记 paused 时，一律不动电脑（主人正在用电脑） |
| 细节本 | 看过的视频/文章细节存 `videos.jsonl`（零模型调用），主人问「看了啥」时才翻出来注入 |

## 安装

1. 把整个目录放进 AstrBot 的 `data/plugins/`（目录名随意，必须是代码里注册的 `astrbot_plugin_fish_brain` 或直接重命名）：
   ```
   data/plugins/astrbot_plugin_fish_brain/
   ```
2. 在 AstrBot 面板「插件管理」里启用，点设置填写配置。
3. 重启 AstrBot（或热重载插件）。

## 配置（面板里改，不用碰代码）

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | true | 共享记忆注入总开关 |
| `brain_path` | `D:\\dafeiyu\\shared\\fish-brain\\memory.md` | 记忆底本，**唯一一份** |
| `max_chars` | 1800 | 每轮最多注入多少字 |
| `recent_lines` | 12 | 最近事件带几条 |
| `persona` | 蓝色胖鱼… | 汇报时的人设口吻 |
| `desktop_cmd` | 空 | 桌面控制脚本；留空 = 只做记忆共享，不出去旅游 |
| `browser_title` | `chrome` | 找浏览器窗口的标题关键字（Edge 填 `Edge`） |
| `auto_play` | true | 自己想玩就自己去玩 |
| `umo` | 空 | 私聊目标，如 `napcat:FriendMessage:123456789`；留空不主动发消息 |
| `first_gap_min` / `min_gap_min` / `max_gap_min` | 5 / 40 / 120 | 出去玩的时间节奏（分钟） |
| `daily_max` | 3 | 每天最多几次（0 = 不自己玩） |
| `quiet_from` / `quiet_to` | 0 / 9 | 安静时段，不出去玩 |
| `activity_weights` | `5,4,1` | 看视频 : 玩小游戏 : 翻文章 |
| `games_dir` / `games` | `games` | 小游戏页面位置；自带贪吃蛇和 2048 |

## 记忆文件格式

```markdown
# 共享记忆

## 身份
- <name>：住在这台电脑里的蓝色胖鱼……

## 约定
- 主人说「不弄了」就停手，说「我不用电脑了」再继续。

## ta 的喜好
- 喜欢看知识区视频，不喜欢被端到端的数据汇报。

## 学到的知识
- 章鱼有八个腕足、三个心脏。

## 最近发生的事
- 2026-12-03 19:47 [dsh] 把 B 站首页加进了浏览器白名单。
- 2026-12-05 14:11 [qq] 自己玩了会儿贪吃蛇，得了 10 分。
```

规则：

- `## 身份` `## 约定` `## ta 的喜好` `## 学到的知识` 每轮都注入（可在 `main.py` 的 `FIXED_SECTIONS` 里改）。
- `## 最近发生的事` 只注入最后 `recent_lines` 条以 `- ` 开头的行。
- 其它章节不注入，想当长期记忆就放到上面四个里。

## 桌面分身怎么写记忆

任意语言、任意脚本，往同一个文件尾部追加一行即可：

```bash
# Linux / macOS 风格
printf -- "- %s [dsh] %s\n" "$(date '+%Y-%m-%d %H:%M')" "今天读了章鱼的资料" >> "$BRAIN"

# Windows PowerShell
Add-Content -Path $brain -Encoding UTF8 -Value ("- {0} [dsh] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm'), "今天读了章鱼的资料")
```

写的时候带来源标记，将来一眼能看出这条是哪边记的。

## 连接桌面控制（可选）

「自己出去玩」依赖一个能操作这台电脑的命令行，插件运行时这样调用（不多不少）：

```
<desktop_cmd> open <url|file:///path>                                 打开
<desktop_cmd> read -Title <kw> -Max <n>                              读窗口里的文字（输出 JSON，取 text）
<desktop_cmd> key <combo> -Title <kw>                                发按键，例如 m / ArrowUp
<desktop_cmd> click <x> <y>                                          点一下
```

只要你的脚本支持这四个子命令、`read` 输出 `{"ok":true,"text":"..."}`，就能接上。
笔者的实现是 DSH 技能 `desktop-hands` 里的 `desktop.cmd`（PowerShell + Win32 + UI Automation）。

## 给模型的两个工具

- `brain_note(text)`：把一条事实写进共享记忆（一句话、只写事实）。
- `pc_open_url(url)` / `pc_read(title, max_chars)`：借桌面那双手开网页、读文字（需要配置 `desktop_cmd`）。

## 开关注意

- 主动私聊会**真的**在电脑上开浏览器、动键盘鼠标。主人正在用电脑时请把桌面侧置为 paused（或直接关 `auto_play`）。
- `umo` 不填就不会主动发消息，只做记忆共享。
- 记忆文件是纯文本，自己手改也完全没问题，改完下一轮立即生效。

## 许可

MIT
