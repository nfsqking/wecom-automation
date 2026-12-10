# wecom-automation

基于 Windows UI Automation（UIA）的企业微信桌面端自动化 Python 包，提供会话查询、聊天记录读取、联系人查找、消息发送和企业切换。自 `0.2.0` 起，支持本地数据库读取聊天记录和深链打开群聊；界面定位、点击和输入继续使用 UIA。

## 运行要求与安装

- Windows、Python 3.9 或更新版本。
- 企业微信桌面客户端已启动并登录。首次连接会尝试激活 UIA 树；该过程会修改运行中的企业微信进程内存，需要相应权限。
- 安装时自动安装 `uiautomation`、`pefile` 和 `pywin32`。
- UIA 热激活补丁仅支持 x86（32 位）企业微信客户端；这是客户端架构要求，不代表必须使用 32 位 Python。已有可用 UIA 树时直接使用，无需安装补丁。

已发布的版本、wheel 和源码包见 [PyPI](https://pypi.org/project/wecom-automation/)。使用 pip 安装：

```powershell
python -m pip install wecom-automation
```

从旧版本升级：

```powershell
python -m pip install --upgrade wecom-automation
```

数据库读取可选安装 AES 解密加速依赖；不安装时仍可使用内置实现：

```powershell
python -m pip install --upgrade "wecom-automation[database]"
```

如需在本地修改源码，可在项目根目录以可编辑模式安装：

```powershell
python -m pip install -e .
```

## 快速开始

```python
from wecom_automation import find_contact, get_session_name, send_message

find_contact("测试群", find_type="群聊")
print(get_session_name())
send_message("测试群", "你好", "相等", "群聊")
```

通过深链打开当前账号的群聊并读取最近消息：

```python
from wecom_automation import get_chat_msg, open_group_chat

open_group_chat("测试群")
messages = get_chat_msg(sub_num=50)
# 只使用 UIA 读取，不访问数据库：
uia_messages = get_chat_msg(sub_num=50, use_elements=True)
```

## 0.2.1 更新说明

- 找不到足够容纳 65 字节补丁的代码洞时，改为分配独立进程内存；不再因为最长空隙只有 62 字节就直接失败。
- 增加补丁校验、入口写入失败回滚及独立内存释放，并修正 x86 跳转地址回绕。
- 优先使用已展开的 UIA 树；改善新版搜索窗口识别和标题读取。
- 同步扁平消息的引用、文件、图片、视频和“自己发送”识别，保留正文开头的换行。
- 包含匹配兼容界面中的表情占位符；精准匹配仍严格匹配。@成员时最多重试三次并确认文字已输入，失败则取消发送。
- 企业切换按完整名称匹配；UIA 历史记录解析异常时也会尝试恢复滚动位置。

本节描述 `0.2.1` 的更新；尚未实测验证企业微信 `5.0.2.6008` 的完整功能兼容性。

## 0.2.0 更新与升级说明

该版本已发布。需要固定版本时，可运行 `python -m pip install wecom-automation==0.2.0`。

- `get_chat_msg()` 默认尝试本地数据库读取，失败后回退 UIA；原有三个位置参数保持兼容。若需保持原来的 UIA 读取方式，增加 `use_elements=True`。
- 新增 `open_group_chat()`；`find_contact()` 精准查群时也会尝试深链，并在失败后回退 UIA 搜索。
- 数据库和深链会核对当前窗口所属账号；无法唯一确定账号或会话时，不直接使用候选结果。
- UIA 历史消息读取会合并滚动分页，并保留同页内重复发送的相同正文。
- `get_chat_msg()` 现在会拒绝负数条数、无效时间和起止时间倒置。
- 原数据库只读，数据库方式会在用户目录创建解密副本和密钥缓存，位置与配置见文末。

## 通用约定

- `find_type` 可用值为 `"联系人"`、`"群聊"`。
- `find_match="相等"` 为精确匹配，`"包含"` 为包含匹配。精确匹配还接受 `"等于"`、`"精确"`、`"相等匹配"`、`"精确匹配"`；其他值也会按包含匹配处理，建议只使用前两个值。
- `check_unique=True` 要求匹配结果唯一；`False` 使用第一个匹配结果。
- 这些函数会操作桌面界面，可能改变当前会话、前台窗口、滚动位置或系统剪贴板。窗口不存在、UIA 激活失败、元素未找到等情况会抛出异常。
- UIA 元素定位随企业微信客户端版本变化；实际使用前请在目标版本完成真实界面测试。

## 公开方法

| 方法 | 用途 |
| --- | --- |
| `get_session_name` | 读取当前会话名称。 |
| `get_session_list` | 读取指定分组的会话名称列表。 |
| `get_chat_msg` | 数据库优先或强制 UIA 读取当前会话消息。 |
| `find_contact` | 查找并打开联系人或群聊，支持 UIA 搜索回退。 |
| `open_group_chat` | 深链打开唯一匹配的群聊并用 UIA 确认。 |
| `send_clip` | 发送系统剪贴板内容。 |
| `send_message` | 发送文字，可提醒群成员。 |
| `switch_business` | 切换企业。 |

### `get_session_name()`：获取当前窗口名称

读取当前打开的聊天会话名称。无参数；返回名称字符串。名称元素未找到时返回 `None`，企业微信窗口不存在或 UIA 激活失败时会抛出异常。

```python
from wecom_automation import get_session_name

print(get_session_name())
```

### `get_session_list(session_tag, wheel_times=3)`：获取会话列表

选择指定会话分组，先向上滚动到列表顶部，再逐步向下读取不重复的会话名称。

| 参数 | 说明 |
| --- | --- |
| `session_tag` | 分组名称，例如 `"未读"`；需与界面中的分组名称一致。 |
| `wheel_times` | 每次向下滚动的滚轮次数，默认 `3`。 |

返回 `list[str]`，按读取顺序排列。名称后独立出现的“外部”“内部”“全员”“部门”及其后的描述会被去掉。找不到分组或会话列表时会抛出异常。调用后界面停留在所选分组；最多尝试 100 次滚动，因此不保证能读取尚未加载的所有会话。

```python
from wecom_automation import get_session_list

for name in get_session_list("未读", wheel_times=3):
    print(name)
```

### `get_chat_msg(sub_num=0, start_time=None, end_time=None, use_elements=False)`：获取聊天记录

默认读取当前会话所属账号的本地数据库，并合并已提交的 WAL 消息；数据库不可用、会话无法唯一匹配或遇到未知消息格式时，自动回退 UIA。数据库方式不滚动界面；UIA 方式会向上滚动历史记录，完成后尝试滚回。

| 参数 | 说明 |
| --- | --- |
| `sub_num` | 最近消息的数量；默认 `0`，表示尽量读取所有可访问消息。 |
| `start_time` | 可选起始时间，包含该时间点。 |
| `end_time` | 可选结束时间，包含该时间点。 |
| `use_elements` | 默认 `False`；设为 `True` 时跳过数据库，强制使用 UIA。 |

时间格式为 `YYYY-MM-DD HH:MM:SS` 或 `YYYY-MM-DD HH:MM`。负数 `sub_num`、无效时间或起始时间晚于结束时间会抛出 `ValueError`。只要指定任一时间参数，就不按 `sub_num` 截取，而是按时间筛选。UIA 最多向上滚动 100 次，时间无法识别的记录会保留。两种方式均按从旧到新返回；数据库只包含客户端本地已有的消息。

返回 `list[dict]`。每条记录包含以下字段：

| 字段 | 说明 |
| --- | --- |
| `sender` | 发送者名称；可能为 `None`。 |
| `business` | 发送者归属，例如 `"内部"`、`"个微"`、`"机器人"`、`"自己"`。 |
| `sender_time` | 消息时间字符串；无法识别时可能为 `None`。 |
| `message_type` | 消息类型，例如 `"消息"`、`"文件"`、`"图片"`、`"引用"`。 |
| `message` | 消息正文；多段文字用换行符连接。 |
| `quote_message_sender`、`quote_message` | 仅引用消息可能包含的被引用发送者和正文。 |

```python
from wecom_automation import get_chat_msg

recent = get_chat_msg(sub_num=20)
uia_records = get_chat_msg(sub_num=20, use_elements=True)
within_range = get_chat_msg(
    start_time="2026-10-08 09:00:00",
    end_time="2026-10-08 18:00:00",
)
print(recent[-1] if recent else "没有读取到消息")
```

### `find_contact(name, find_match="相等", find_type="群聊", check_unique=False)`：查找联系人

精准查找群聊时，先从当前窗口所属账号的数据库查询唯一 roomid，再通过深链打开并用 UIA 确认名称和群聊类型；失败或同名群不唯一时回退全局搜索。联系人和包含匹配通过 UIA 全局搜索打开。如果当前会话名称和类型已匹配目标，直接返回当前会话名称，不重复搜索。

| 参数 | 说明 |
| --- | --- |
| `name` | 名称；`None` 或空白字符串直接返回 `None`。查找联系人时，也可用手机号做精确匹配。 |
| `find_match` | `"相等"` 或 `"包含"`，默认精确匹配。 |
| `find_type` | `"联系人"` 或 `"群聊"`，默认群聊。 |
| `check_unique` | 是否要求结果唯一，默认 `False`。 |

返回打开的结果名称。没有匹配结果、要求唯一但匹配到多个结果，或搜索元素未找到时会抛出异常。模糊匹配且 `check_unique=False` 时会打开第一个匹配结果。

```python
from wecom_automation import find_contact

find_contact("测试群", find_type="群聊", check_unique=True)
find_contact("张三", find_match="包含", find_type="联系人")
```

### `send_clip(name=None, find_match="相等", find_type="群聊", check_unique=True)`：发送剪贴板内容

如传入 `name`，必要时查找并打开目标会话，发送前核对名称和会话类型；随后在消息输入框粘贴当前系统剪贴板内容并按回车发送。剪贴板内容需为企业微信聊天输入框支持粘贴的格式。

| 参数 | 说明 |
| --- | --- |
| `name` | 目标名称；默认 `None`，直接在当前会话发送。 |
| `find_match`、`find_type` | 查找目标时使用的匹配方式和类型。 |
| `check_unique` | 查找目标时是否要求唯一匹配，默认 `True`。 |

正常执行到发送步骤后返回 `True`，不代表消息最终送达。调用者需提前准备剪贴板内容；使用 `name=None` 前请确认当前会话。

```python
import uiautomation as auto
from wecom_automation import send_clip

auto.SetClipboardText("这段文字来自剪贴板")
send_clip("测试群", find_type="群聊")
```

### `send_message(name, text, find_match, find_type, send_by_clip=False, notify_all=False, nominee_list=None, check_unique=True)`：发送文字消息

必要时先查找目标会话，并在发送前核对当前会话名称和类型；然后输入文字、处理提醒人员并按回车发送。

| 参数 | 说明 |
| --- | --- |
| `name` | 目标名称；`None` 或空白字符串表示使用当前会话。 |
| `text` | 非空文字；连续换行会归一为单个换行。 |
| `find_match`、`find_type` | 目标会话的匹配方式和类型，调用时必填。 |
| `send_by_clip` | 兼容参数，默认 `False`。当前文字始终通过剪贴板粘贴，此参数不会改变发送方式。 |
| `notify_all` | 为 `True` 时尝试输入 `@` 并选择全体成员；优先于 `nominee_list`。 |
| `nominee_list` | 要提醒的成员名称列表，默认不提醒；必须是列表。 |
| `check_unique` | 查找目标时是否要求唯一匹配，默认 `True`。 |

正常执行到发送步骤后返回 `True`，不代表服务端确认送达。内容为空、目标会话与预期不符、输入框未找到等情况会抛出异常。发送文字会改写系统剪贴板。

```python
from wecom_automation import send_message

send_message("测试群", "今天的进度已更新", "相等", "群聊")
send_message(
    "测试群", "请查看消息", "相等", "群聊",
    nominee_list=["张三", "李四"],
)
```

### `switch_business(business)`：切换企业

打开企业列表并选择名称匹配的企业。

- `business`：企业名称，不能为空。
- 正常执行选择操作后返回 `True`；找不到切换按钮、企业列表或目标企业时会抛出异常。返回 `True` 不表示已经再次核对切换后的界面。

```python
from wecom_automation import switch_business

switch_business("示例企业")
```

### `open_group_chat(name, data_dir=None, timeout=6.0)`：深链打开群聊

按完整群名或群备注查询当前窗口所属账号的唯一群聊，通过 `wxwork://openconversation?roomid=...` 打开，并等待 UIA 确认名称和群聊类型。

| 参数 | 说明 |
| --- | --- |
| `name` | 完整群名或群备注，不能为空。 |
| `data_dir` | 可选账号 `Data` 目录，其中需包含 `session.db`；仍会核对是否属于当前窗口进程。 |
| `timeout` | 深链调用后等待 UIA 确认的秒数，默认 `6.0`，必须大于零；不含数据库首次解密耗时。 |

返回包含 `name`、`roomid`、`link`、`data_dir`、`database`、`opened=True` 的字典。无法确定账号、同名群不唯一、数据库不可用或 UIA 未确认切换时抛出异常；此接口自身不回退搜索，需自动回退时使用 `find_contact`。

```python
from wecom_automation import open_group_chat

info = open_group_chat("测试群")
print(info["roomid"])
```

## 数据库读取与缓存

数据库实现移植自影刀项目的 `wework_group_opener.py`，支持其企业微信 5.x、4096 字节页面的 wxSQLite3 AES-128 格式。自动发现账号目录，并通过 Windows 文件占用信息核对当前窗口进程；无法唯一确定时回退 UIA（直接调用 `open_group_chat` 则抛出异常）。界面定位、点击、输入和发送仍使用 UIA。

原数据库只读，解密副本与密钥默认保存到 `%LOCALAPPDATA%\wecom-automation`。缓存包含明文聊天数据和密钥，请按私人数据保管；客户端退出后可删除整个缓存目录，下次调用会重新生成。首次读取需要从运行中的企业微信进程提取密钥，通常比后续调用慢。

可通过环境变量 `WEWORK_GROUP_CACHE` 指定缓存目录、`WEWORK_DATA_ROOT` 指定包含账号子目录的 WXWork 根目录、`WEWORK_KEY_SCAN_TIMEOUT` 指定密钥扫描秒数（默认 `25`）。这些变量沿用参考实现的名称。可选安装 `pycryptodome` 加速 AES 解密，未安装时使用内置实现。数据库和 UIA 细节均可能随客户端升级变化，使用前需在目标版本验证。接口按顺序调用，不支持多个线程同时操作同一客户端或缓存。

数据库或深链失败的回退原因通过 Python `logging` 的 `wecom_automation._core` 日志记录，可启用 INFO 级别查看。
