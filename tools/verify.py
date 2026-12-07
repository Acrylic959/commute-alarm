#!/usr/bin/env python3
"""v16.0 执行级仿真：攒批清理（平时停旧+建新零删除，攒满 7 只弹菜单确认后清旧）。

在 v14 基础上改动（v16.0）：
  - 闹钟实体 3 元组 (time, label, enabled)
  - do_toggle_alarm：Turn Off 停旧（operation="turn"+state=False -> enabled=False）
  - do_menu：Choose from Menu 模拟（menu_choice 选项控制分支，None=默认「取消」）
  - 用例语义：平时零删除零菜单（<7 攒批）、满 7 弹「是否删除累计闹钟?」、
    点取消零删除继续攒、点删除批量清旧（手动绝不触碰）
  - 静态审计：菜单结构（prompt/items）/ 菜单阈值 Count ≥ 7 / Delete 在「删除」
    分支内 / Create 先于 Delete / 零 UpdateAlarmIntent

用法:  python3 verify_v14.py
退出码: 0 = 全部用例通过，1 = 有失败
"""
import json
import math
import plistlib
import re
import sys
import urllib.parse
from datetime import datetime, timedelta

PLIST = sys.argv[1] if len(sys.argv) > 1 else "/workspace/通勤闹钟-自动版v17.0-未签名.plist"
IS_AUTO = "自动版" in PLIST

GEOCODE = {
    "当前位置": 0,
    "示例市示例区演示公园东1门": 25,
    "示例市示例区科技园路599号": 35,
    "示例市示例区示例路94号": 25,
    "示例市示例区演示公园东1门X": 25,
    "示例家园1区": 30,
    "坐标异常测试点": 25,
}
MODE_FACTOR = {"Driving": 1.0, "Transit": 1.5, "Biking": 2.0, "Walking": 3.0}
WEATHER = {
    "default": {"Condition": "晴", "Precipitation Chance": 10, "High": 22, "Low": 15},
    "rain": {"Condition": "小雨", "Precipitation Chance": 80, "High": 19, "Low": 14},
}
CONV_ERR = '获取行程时间失败，因为"快捷指令"无法将文本转换为位置。'

# 坐标表（mock：地名 -> (纬度, 经度)）
COORDS = {
    "当前位置": (39.905, 116.395),
    "示例市示例区演示公园东1门": (39.915, 116.410),
    "示例市示例区科技园路599号": (39.925, 116.380),
    "示例市示例区示例路94号": (39.918, 116.402),
    "示例市示例区演示公园东1门X": (39.915, 116.411),
    "示例家园1区": (39.930, 116.370),
    "示例市示例区演示花园6幢": (39.890, 116.420),
    "坐标异常测试点": (29.500, 119.500),
    "接口错误测试点": (29.600, 119.600),
}

# directions mock 场景：(origin, dest, transport) -> {rush/offpeak/normal: seconds}
# rush = departureDate hour 7-9（早高峰），offpeak = hour 2-5（低谷），normal = 其他
# 默认场景值与 v13 ETA 对齐（Driving 33min=1980s / Walking 75min=4500s / Cycling 144min=8640s）
DIRECTIONS_SCENES = {
    ("当前位置", "示例市示例区演示公园东1门", "AUTOMOBILE"): {"rush": 1980, "offpeak": 1380, "normal": 1680},
    ("当前位置", "示例市示例区演示公园东1门", "WALKING"): {"rush": 4500, "offpeak": 4200, "normal": 4350},
    ("当前位置", "示例市示例区演示公园东1门", "CYCLING"): {"rush": 8640, "offpeak": 7800, "normal": 8200},
    ("示例家园1区", "示例市示例区演示公园东1门", "AUTOMOBILE"): {"rush": 1980, "offpeak": 1380, "normal": 1680},
    ("示例家园1区", "示例市示例区演示公园东1门", "CYCLING"): {"rush": 8640, "offpeak": 7800, "normal": 8200},
    ("示例市示例区科技园路599号", "示例市示例区演示公园东1门", "AUTOMOBILE"): {"rush": 1980, "offpeak": 1380, "normal": 1680},
    ("示例市示例区演示花园6幢", "示例市示例区演示公园东1门", "AUTOMOBILE"): {"rush": 5640, "offpeak": 4800, "normal": 5200},
    ("示例市示例区演示公园东1门X", "示例市示例区演示公园东1门", "AUTOMOBILE"): {"rush": 1980, "offpeak": 1380, "normal": 1680},
}

# 防呆场景：这些 (origin, dest) 组合返回 routes=[]（模拟不可用坐标静默失败）
DIRECTIONS_FAIL = {("示例市示例区示例路94号", "坐标异常测试点")}

# 接口错误场景：模拟服务端 400 错误体（error.message 原文，无 routes 键）
DIRECTIONS_ERR = {("示例市示例区示例路94号", "接口错误测试点"): "departureDate invalid"}

NOW_DEFAULT = datetime(2026, 11, 6, 22, 7)   # 晚上运行（主场景）


class TripInfo:
    def __init__(self, minutes):
        self.minutes = float(minutes)
    def __repr__(self):
        return f"TripInfo({self.minutes:.0f}min)"


class Duration:
    def __init__(self, seconds):
        self.seconds = float(seconds)
    def __repr__(self):
        return f"Duration({self.seconds:.0f}s)"


class ExitShortcut(Exception):
    pass


class ConvError(Exception):
    pass


def tr35_to_strftime(pat):
    out = pat
    for k, v in (("yyyy", "%Y"), ("MM", "%m"), ("dd", "%d"),
                 ("HH", "%H"), ("mm", "%M"), ("ss", "%S")):
        out = out.replace(k, v)
    return out


def coord_to_name(lat, lng):
    """从坐标反查地名（容差 0.001）。"""
    for name, (clat, clng) in COORDS.items():
        if abs(clat - lat) < 0.001 and abs(clng - lng) < 0.001:
            return name
    return f"unknown({lat},{lng})"


def parse_iso(s):
    """解析 ISO 8601 日期（支持 +08:00 / Z）。转为 naive（去时区，保留本地时间）。"""
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        return dt
    except ValueError:
        raise ConvError(f"无法解析 ISO 日期 {s!r}")


class Engine:
    def __init__(self, actions, geo=None, weather="default", alarm_store=None,
                 now=None, directions_map=None, menu_choice=None):
        self.actions = actions
        self.vars = {}
        self.out = {}
        self.geo = dict(GEOCODE)
        if geo:
            self.geo.update(geo)
        self.weather = WEATHER[weather]
        self.notifies = []
        self.alarms = alarm_store if alarm_store is not None else []
        self.travel_calls = []
        self.travel_modes = []
        self.search_calls = []
        self.find_alarm_calls = []   # (property, operator, value)
        self.delete_alarm_calls = [] # 被删除的 (time,label,enabled) 列表
        self.update_alarm_calls = [] # v14.7 原地更新的 (old,new) 列表（v15 遗留审计）
        self.toggle_alarm_calls = [] # v15.0 停用的 (entity, operation, state) 列表
        self.menu_choice = menu_choice  # v16.0 菜单模拟选择（None=默认首项「取消」）
        self.menu_calls = []         # v16.0 弹出的 (prompt, items) 列表
        self.http_calls = []         # downloadurl 调用的 URL
        self.directions_calls = []   # (origin, dest, transport, departure)
        self.now = now or NOW_DEFAULT
        self.directions_map = dict(DIRECTIONS_SCENES)
        if directions_map:
            self.directions_map.update(directions_map)
        self.pc = 0
        self.repeats = {}   # GroupingIdentifier -> {items, idx, body_pc}（repeat.each）

    @staticmethod
    def to_text(v):
        if v is None:
            return ""
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, datetime):
            return v.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        if isinstance(v, list):
            return "\n".join(Engine.to_text(x) for x in v)
        return str(v)

    @staticmethod
    def to_num(v):
        if isinstance(v, TripInfo):
            return v.minutes / 60.0
        if isinstance(v, Duration):
            return v.seconds
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        s = Engine.to_text(v).strip()
        m = re.match(r"[-+]?\d+(\.\d+)?", s)
        if not m:
            raise ConvError(f"无法把 {s!r} 转为数字")
        return float(m.group(0))

    def apply_aggs(self, val, aggs):
        for g in aggs or []:
            t = g.get("Type")
            if t == "WFPropertyVariableAggrandizement":
                name = g.get("PropertyName")
                if name == "Travel Time" and isinstance(val, TripInfo):
                    val = Duration(val.minutes * 60)
                elif name == "Label" and isinstance(val, tuple) and len(val) >= 2:
                    # v17.0：AlarmEntity 3 元组 (time,label,enabled) -> Label 属性
                    val = val[1]
                else:
                    raise ConvError(f"属性 {name!r} 无法从 {val!r} 取出")
            elif t == "WFCoercionVariableAggrandizement":
                cls = g.get("CoercionItemClass")
                if cls == "WFNumberContentItem":
                    val = Engine.to_num(val)
                elif cls == "WFStringContentItem":
                    val = Engine.to_text(val)
                elif cls == "WFDateContentItem":
                    if isinstance(val, str) and re.match(r"^\d{4}-\d{2}-\d{2}", val):
                        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                            try:
                                val = datetime.strptime(val, fmt)
                                break
                            except ValueError:
                                pass
        return val

    def resolve_ref(self, inner):
        t = inner.get("Type")
        if t == "ActionOutput":
            val = self.out.get(inner.get("OutputUUID"))
        elif t == "Variable":
            val = self.vars.get(inner.get("VariableName"))
        else:
            raise ConvError(f"不支持的引用类型 {t}")
        return self.apply_aggs(val, inner.get("Aggrandizements"))

    def eval_val(self, v):
        if isinstance(v, str) or isinstance(v, (int, float, bool)) or v is None:
            return v
        if isinstance(v, (TripInfo, Duration, datetime)):
            return v
        if not isinstance(v, dict):
            return v
        st = v.get("WFSerializationType")
        if st == "WFTextTokenAttachment":
            return self.resolve_ref(v.get("Value") or {})
        if st == "WFTextTokenString":
            sv = v.get("Value") or {}
            s = sv.get("string", "")
            att = sv.get("attachmentsByRange", {})
            if s == "￼" and len(att) == 1:
                return self.resolve_ref(next(iter(att.values())))
            units = s.encode("utf-16-le")
            out, pos_byte = [], 0
            for rng in sorted(att, key=lambda r: int(r.strip("{}").split(",")[0])):
                off = int(rng.strip("{}").split(",")[0]) * 2
                out.append(units[pos_byte:off].decode("utf-16-le"))
                out.append(self.to_text(self.resolve_ref(att[rng])))
                pos_byte = off + 2
            out.append(units[pos_byte:].decode("utf-16-le"))
            return "".join(out)
        if v.get("Type") == "Variable" and isinstance(v.get("Variable"), dict):
            return self.eval_val(v["Variable"])
        return v

    # ---- 动作执行 ----
    def run(self):
        n = len(self.actions)
        while self.pc < n:
            a = self.actions[self.pc]
            ident = a["WFWorkflowActionIdentifier"]
            p = a["WFWorkflowActionParameters"]
            alias = {
                "is.workflow.actions.gettext": "do_text",
                "is.workflow.actions.setvariable": "do_setvar",
                "is.workflow.actions.getvariable": "do_getvar",
                "is.workflow.actions.text.split": "do_split",
                "is.workflow.actions.text.replace": "do_replace",
                "is.workflow.actions.getitemfromlist": "do_item",
                "is.workflow.actions.math": "do_math",
                "is.workflow.actions.round": "do_round",
                "is.workflow.actions.conditional": "do_cond",
                "is.workflow.actions.choosefrommenu": "do_menu",
                "is.workflow.actions.exit": "do_exit",
                "is.workflow.actions.notification": "do_notify",
                "is.workflow.actions.comment": "do_comment",
                "is.workflow.actions.gettraveltime": "do_travel",
                "is.workflow.actions.weather.forecast": "do_forecast",
                "is.workflow.actions.properties.weather.conditions": "do_wprop",
                "is.workflow.actions.searchlocalbusinesses": "do_searchmaps",
                "is.workflow.actions.count": "do_count",
                "is.workflow.actions.location": "do_location",
                "is.workflow.actions.date": "do_date",
                "is.workflow.actions.adjustdate": "do_adjustdate",
                "is.workflow.actions.format.date": "do_format_date",
                "is.workflow.actions.text.changecase": "do_changecase",
                "is.workflow.actions.getcurrentlocation": "do_getcurloc",
                "is.workflow.actions.properties.locations": "do_locprop",
                "is.workflow.actions.urlencode": "do_urlencode",
                "is.workflow.actions.downloadurl": "do_downloadurl",
                "is.workflow.actions.detect.dictionary": "do_detectdict",
                "is.workflow.actions.getvalueforkey": "do_getvalueforkey",
                "com.apple.mobiletimer-framework.MobileTimerIntents.MTCreateAlarmIntent": "do_alarm",
                "com.apple.mobiletimer-framework.MobileTimerIntents.MTGetAlarmsIntent": "do_find_alarms",
                "com.apple.mobiletimer-framework.MobileTimerIntents.MTToggleAlarmIntent": "do_toggle_alarm",
                "com.apple.clock.DeleteAlarmIntent": "do_delete_alarms",
                "com.apple.clock.UpdateAlarmIntent": "do_update_alarm",
                "is.workflow.actions.repeat.each": "do_repeat_each",
            }
            fn = getattr(self, alias.get(ident, "do_unknown"))
            fn(ident, p)
            self.pc += 1

    def do_unknown(self, ident, p):
        raise ConvError(f"解释器未实现动作 {ident}")

    def do_comment(self, ident, p):
        pass

    def do_text(self, ident, p):
        self.out[p["UUID"]] = self.eval_val(p.get("WFTextActionText"))

    def do_setvar(self, ident, p):
        self.vars[p["WFVariableName"]] = self.eval_val(p.get("WFInput"))

    def do_getvar(self, ident, p):
        v = p.get("WFVariable")
        self.out[p["UUID"]] = self.eval_val(v)

    def do_split(self, ident, p):
        s = self.to_text(self.eval_val(p.get("text")))
        sep = p.get("WFTextSeparator")
        if sep == "New Lines":
            parts = s.split("\n")
        else:
            parts = s.split(p.get("WFTextCustomSeparator", ""))
        self.out[p["UUID"]] = parts

    def do_replace(self, ident, p):
        s = self.to_text(self.eval_val(p.get("WFInput")))
        find = self.eval_val(p.get("WFReplaceTextFind"))
        repl = self.eval_val(p.get("WFReplaceTextReplace"))
        if p.get("WFReplaceTextRegularExpression"):
            flags = 0 if p.get("WFReplaceTextCaseSensitive", True) else re.IGNORECASE
            # ICU 替换引用 $n -> Python re \g<n>（字面反斜杠先转义）
            repl_py = repl.replace("\\", "\\\\")
            repl_py = re.sub(r"\$(\d+)", lambda m: "\\g<%s>" % m.group(1), repl_py)
            s = re.sub(find, repl_py, s, flags=flags)
        else:
            if not p.get("WFReplaceTextCaseSensitive", True):
                s = re.sub(re.escape(find), repl.replace("\\", "\\\\"), s, flags=re.IGNORECASE)
            else:
                s = s.replace(find, repl)
        self.out[p["UUID"]] = s

    def do_item(self, ident, p):
        lst = self.eval_val(p.get("WFInput"))
        if not isinstance(lst, list):
            lst = [lst]
        spec = p.get("WFItemSpecifier")
        if spec == "Item At Index":
            idx = int(self.to_num(p.get("WFItemIndex")))
            self.out[p["UUID"]] = lst[idx - 1] if 1 <= idx <= len(lst) else None
        else:
            self.out[p["UUID"]] = lst[0] if lst else None

    def do_math(self, ident, p):
        x = self.to_num(self.eval_val(p.get("WFInput")))
        y = self.to_num(self.eval_val(p.get("WFMathOperand")))
        op = p.get("WFMathOperation", "+")
        r = {"+": x + y, "-": x - y, "×": x * y, "*": x * y,
             "÷": x / y if y else float("inf"), "/": x / y if y else float("inf")}[op]
        self.out[p["UUID"]] = float(r)

    def do_round(self, ident, p):
        x = self.to_num(self.eval_val(p.get("WFInput")))
        mode = p.get("WFRoundMode", "Normal")
        if mode == "Always Round Down":
            r = math.floor(x)
        else:
            r = math.floor(x + 0.5) if x >= 0 else math.ceil(x - 0.5)
        self.out[p["UUID"]] = float(r)

    def do_cond(self, ident, p):
        mode = p.get("WFControlFlowMode")
        gid = p.get("GroupingIdentifier")
        if mode == 0:
            subj = self.eval_val((p.get("WFInput") or {}).get("Variable"))
            cond = p.get("WFCondition")
            if cond == 0:
                ok = self.to_num(subj) < self.to_num(self.eval_val(p.get("WFNumberValue")))
            elif cond == 2:
                ok = self.to_num(subj) > self.to_num(self.eval_val(p.get("WFNumberValue")))
            elif cond == 3:
                ok = self.to_num(subj) >= self.to_num(self.eval_val(p.get("WFNumberValue")))
            elif cond == 4:
                ok = (self.to_text(subj)
                      == self.to_text(self.eval_val(p.get("WFConditionalActionString"))))
            elif cond == 99:
                ok = (self.to_text(self.eval_val(p.get("WFConditionalActionString")))
                      in self.to_text(subj))
            elif cond == 100:
                ok = self.to_text(subj) != ""
            elif cond == 101:
                ok = self.to_text(subj) == ""
            else:
                raise ConvError(f"条件码 {cond} 未实现")
            if ok:
                return
            self._jump_to(gid, 1)
        elif mode == 1:
            self._jump_to(gid, 2)
        # mode 2: End If

    def _jump_to(self, gid, want_mode):
        if want_mode == 1:
            try:
                self._jump(gid, 1)
                return
            except ConvError:
                self._jump(gid, 2)
                return
        self._jump(gid, want_mode)

    def _jump(self, gid, want_mode):
        for i in range(self.pc + 1, len(self.actions)):
            p = self.actions[i]["WFWorkflowActionParameters"]
            if self.actions[i]["WFWorkflowActionIdentifier"] != "is.workflow.actions.conditional":
                continue
            if p.get("GroupingIdentifier") != gid:
                continue
            m = p.get("WFControlFlowMode")
            if m == want_mode:
                self.pc = i
                return
        raise ConvError(f"控制流组 {gid} 缺 mode={want_mode}")

    def do_repeat_each(self, ident, p):
        """Repeat with Each —— mode 0 开块（WFInput 列表）、mode 2 闭块。
        循环体通过变量「Repeat Item」取当前项（CONTROL_FLOW.md 权威形态）。"""
        mode = p.get("WFControlFlowMode")
        gid = p.get("GroupingIdentifier")
        if mode == 0:
            items = self.eval_val(p.get("WFInput"))
            if items is None:
                items = []
            if not isinstance(items, list):
                items = [items]
            st = {"items": items, "idx": 0, "body_pc": self.pc + 1}
            self.repeats[gid] = st
            if not items:
                # 空列表：跳到配对 end（执行完 pc+=1 后越过 end）
                for i in range(self.pc + 1, len(self.actions)):
                    q = self.actions[i]["WFWorkflowActionParameters"]
                    if (self.actions[i]["WFWorkflowActionIdentifier"] == ident
                            and q.get("GroupingIdentifier") == gid
                            and q.get("WFControlFlowMode") == 2):
                        self.pc = i
                        return
                raise ConvError(f"repeat 组 {gid} 缺 end")
            self.vars["Repeat Item"] = items[0]
        elif mode == 2:
            st = self.repeats.get(gid)
            if st is None:
                return
            st["idx"] += 1
            if st["idx"] < len(st["items"]):
                self.vars["Repeat Item"] = st["items"][st["idx"]]
                self.pc = st["body_pc"] - 1   # run() 循环末尾 pc+=1 -> 回到体首
            else:
                del self.repeats[gid]
        # mode 1（Repeat 中段）不存在，忽略

    def do_menu(self, ident, p):
        """Choose from Menu（CONTROL_FLOW.md 权威形态）：
        mode 0 = 菜单定义（WFMenuPrompt + WFMenuItems），mode 1 = 菜单项分支
        （WFMenuItemTitle），mode 2 = 闭块。模拟用户按 self.menu_choice 选择
        （None = 默认首项）；未匹配的分支整段跳过。"""
        mode = p.get("WFControlFlowMode")
        gid = p.get("GroupingIdentifier")
        if mode == 0:
            items = list(p.get("WFMenuItems") or [])
            self.menu_calls.append((p.get("WFMenuPrompt"), tuple(items)))
            choice = self.menu_choice if self.menu_choice in items else (items[0] if items else None)
            self._menu_choice_resolved = choice
            return   # 继续往下，由 mode 1 分支分流
        if mode == 1:
            title = p.get("WFMenuItemTitle")
            if title == self._menu_choice_resolved:
                return   # 进入该分支
            # 未选中：跳到下一个同组 mode 1（下一菜单项判断点，pc=i-1 使其被重新
            # 判断），没有则跳 mode 2 闭块（越过）
            for i in range(self.pc + 1, len(self.actions)):
                q = self.actions[i]["WFWorkflowActionParameters"]
                if self.actions[i]["WFWorkflowActionIdentifier"] != ident:
                    continue
                if q.get("GroupingIdentifier") != gid:
                    continue
                m = q.get("WFControlFlowMode")
                if m == 1:
                    self.pc = i - 1   # pc+=1 落在 mode 1 上重新判断
                    return
                if m == 2:
                    self.pc = i       # pc+=1 越过闭块
                    return
            raise ConvError(f"菜单组 {gid} 缺后续分支/闭块")
        # mode 2: End Menu

    def do_exit(self, ident, p):
        raise ExitShortcut()

    def do_notify(self, ident, p):
        self.notifies.append((
            self.to_text(self.eval_val(p.get("WFNotificationActionTitle"))),
            self.to_text(self.eval_val(p.get("WFNotificationActionBody"))),
        ))

    def do_searchmaps(self, ident, p):
        q = self.to_text(self.eval_val(p.get("WFSearchQuery"))).strip()
        self.search_calls.append(q)
        hit = None
        if self._known(q):
            hit = q
        else:
            for k in self.geo:
                if isinstance(k, str) and q and (q in k or k in q):
                    hit = k
                    break
        self.out[p["UUID"]] = [f"mapitem:{hit}"] if hit else []

    def do_count(self, ident, p):
        v = self.eval_val(p.get("Input"))
        if isinstance(v, list):
            self.out[p["UUID"]] = float(len(v))
        elif v is None or v == "":
            self.out[p["UUID"]] = 0.0
        else:
            self.out[p["UUID"]] = 1.0

    def do_location(self, ident, p):
        key = self._geo(p.get("WFLocation"), "location")
        self.out[p["UUID"]] = f"mapitem:{key}"

    # ---- 日期 mock ----
    def do_date(self, ident, p):
        mode = p.get("WFDateActionMode", "Current Date")
        if mode != "Current Date":
            raise ConvError(f"mock 仅支持 Current Date，收到 {mode}")
        self.out[p["UUID"]] = self.now

    def do_format_date(self, ident, p):
        d = self.eval_val(p.get("WFDate"))
        if not isinstance(d, datetime):
            raise ConvError(f"Format Date 收到非日期值 {d!r}")
        style = p.get("WFDateFormatStyle")
        # v14 新增：ISO 8601 样式（directions departureDate 用）
        if style == "ISO 8601":
            include_time = p.get("WFISO8601IncludeTime", False)
            if include_time:
                self.out[p["UUID"]] = d.strftime("%Y-%m-%dT%H:%M:%S+08:00")
            else:
                self.out[p["UUID"]] = d.strftime("%Y-%m-%d")
            return
        # v14.2 镜像真机（keys.json 权威）：格式串键是 WFDateFormat（Format String），
        # WFDateFormatString 是无效键（不在参数键表）——真机忽略它。
        # 若 pattern 落到无效键、WFDateFormat 只剩 "Custom" 字面量，
        # 真机把 "Custom" 当 UTS#35 pattern 解析 → 输出空（v14.1 真机症状）。
        pat = p.get("WFDateFormat", "")
        if pat == "Custom":
            pat = ""  # 真机症状：样式字面量当 pattern → 解析失败输出空
        if style == "Custom" and not pat:
            self.out[p["UUID"]] = ""  # 镜像真机：输出空字符串而非报错
            return
        self.out[p["UUID"]] = d.strftime(tr35_to_strftime(pat)) if pat else d.strftime("%Y-%m-%d")

    def do_adjustdate(self, ident, p):
        d = self.eval_val(p.get("WFDate"))
        if not isinstance(d, datetime):
            raise ConvError(f"Adjust Date 收到非日期值 {d!r}")
        op = p.get("WFAdjustOperation")
        dur = (p.get("WFDuration") or {}).get("Value") or {}
        mag = float(dur.get("Magnitude", 0))
        unit = dur.get("Unit", "")
        if op == "Add" and unit == "days":
            self.out[p["UUID"]] = d + timedelta(days=mag)
        elif op == "Subtract" and unit == "days":
            self.out[p["UUID"]] = d - timedelta(days=mag)
        else:
            raise ConvError(f"mock 未实现 Adjust Date {op}/{unit}")

    def do_changecase(self, ident, p):
        s = self.to_text(self.eval_val(p.get("text")))
        t = p.get("WFCaseType", "lowercase")
        self.out[p["UUID"]] = s.lower() if t == "lowercase" else s

    def do_getcurloc(self, ident, p):
        self.out[p["UUID"]] = "mapitem:当前位置"

    # ---- v14 新增：HTTP 链路 mock ----
    def do_locprop(self, ident, p):
        """Get Details of Locations：从 mapitem 取 Latitude / Longitude。"""
        name = p.get("WFContentItemPropertyName")
        loc = self.eval_val(p.get("WFInput"))
        if isinstance(loc, str) and loc.startswith("mapitem:"):
            locname = loc[len("mapitem:"):]
            coords = COORDS.get(locname)
            if coords is None:
                raise ConvError(f"mock 无坐标 {locname!r}")
            lat, lng = coords
            if name == "Latitude":
                self.out[p["UUID"]] = lat
            elif name == "Longitude":
                self.out[p["UUID"]] = lng
            else:
                raise ConvError(f"mock 未实现 locprop {name!r}")
        else:
            raise ConvError(f"locprop 收到非地图项 {loc!r}")

    # v14.1：宽松编码集，镜像真机 URL Encode 最坏行为（urlQueryAllowed 含
    # + [ ] : , 等定界符，可能放行裸字符）——硬化替换（+→%2B 等）必须兜住，
    # 否则裸 + 被 parse_qs/服务端解成空格 → departureDate invalid。
    URL_QUERY_ALLOWED = "+:/?#[]@!$&'()*+,;=-._~"

    def do_urlencode(self, ident, p):
        s = self.to_text(self.eval_val(p.get("WFInput")))
        mode = p.get("WFEncodeMode", "Encode")
        if mode == "Encode":
            self.out[p["UUID"]] = urllib.parse.quote(s, safe=Engine.URL_QUERY_ALLOWED)
        else:
            self.out[p["UUID"]] = urllib.parse.unquote(s)

    def do_downloadurl(self, ident, p):
        """Get Contents of URL：模拟调 MapKit JS directions 服务端。
        镜像服务端校验（实测）：wps 坏 JSON/越界坐标 → 400 wps invalid；
        departureDate 非 Z/±HH:MM 形态 → 400 departureDate invalid；
        裸 + 被 query 解码成空格后同样触发。错误体 = {"error":{"message":...}}。"""
        url = self.to_text(self.eval_val(p.get("WFURL")))
        self.http_calls.append(url)
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)

        def err(msg):
            self.out[p["UUID"]] = json.dumps({"error": {"details": [], "message": msg}})

        # 解析 wps（URL encoded JSON；坐标可为数字或字符串，实测两种均接受）
        wps_raw = qs.get("wps", [""])[0]
        try:
            wps = json.loads(wps_raw)
            assert isinstance(wps, list) and len(wps) >= 2

            def pt(entry):
                loc = entry.get("loc") or {}
                lat, lng = float(loc["lat"]), float(loc["lng"])
                assert -90 <= lat <= 90 and -180 <= lng <= 180
                return lat, lng

            o_lat, o_lng = pt(wps[0])
            d_lat, d_lng = pt(wps[1])
        except Exception:
            err("wps invalid")
            return

        origin = coord_to_name(o_lat, o_lng)
        dest = coord_to_name(d_lat, d_lng)

        transport = qs.get("transport", ["AUTOMOBILE"])[0]
        dep_raw = qs.get("departureDate", [""])[0]
        # 服务端只接受 Z 或 ±HH:MM（带冒号）；无时区/±HHMM/垃圾值均拒绝
        if dep_raw:
            if not re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}:\d{2})$", dep_raw):
                err("departureDate invalid")
                return
            dep = parse_iso(dep_raw)
        else:
            dep = self.now

        self.directions_calls.append((origin, dest, transport, dep))

        # 防呆场景：返回空 routes
        if (origin, dest) in DIRECTIONS_FAIL:
            self.out[p["UUID"]] = json.dumps({"routes": []})
            return

        # 接口错误场景：返回 400 错误体
        if (origin, dest) in DIRECTIONS_ERR:
            err(DIRECTIONS_ERR[(origin, dest)])
            return

        # 查场景
        scene = self.directions_map.get((origin, dest, transport))
        if scene is None:
            raise ConvError(f"mock 无 directions 场景 {(origin, dest, transport)}")

        hour = dep.hour
        if 7 <= hour <= 9:
            seconds = scene["rush"]
        elif 2 <= hour <= 5:
            seconds = scene["offpeak"]
        else:
            seconds = scene["normal"]

        self.out[p["UUID"]] = json.dumps({
            "routes": [{
                "distanceMeters": int(seconds * 8),
                "drivingSide": "right",
                "durationSeconds": seconds,
                "name": "mock-route",
                "stepIndexes": [],
                "transportType": transport,
            }]
        })

    def do_detectdict(self, ident, p):
        """Get Dictionary from Input：JSON 字符串 -> dict。"""
        v = self.eval_val(p.get("WFInput"))
        s = self.to_text(v)
        try:
            self.out[p["UUID"]] = json.loads(s)
        except (json.JSONDecodeError, TypeError):
            raise ConvError(f"JSON 解析失败 {s!r}")

    def do_getvalueforkey(self, ident, p):
        """Get Dictionary Value：从 dict 取键值。空输入/缺键返回 None（不报错）。"""
        d = self.eval_val(p.get("WFInput"))
        key = self.to_text(self.eval_val(p.get("WFDictionaryKey")))
        valtype = p.get("WFGetDictionaryValueType", "Value")
        if d is None or d == "":
            self.out[p["UUID"]] = None
            return
        if not isinstance(d, dict):
            raise ConvError(f"getvalueforkey 收到非字典 {d!r}")
        if valtype == "Value":
            self.out[p["UUID"]] = d.get(key)
        elif valtype == "All Keys":
            self.out[p["UUID"]] = list(d.keys())
        elif valtype == "All Values":
            self.out[p["UUID"]] = list(d.values())
        else:
            raise ConvError(f"mock 未实现 getvalueforkey {valtype!r}")

    # ---- 地图 / 天气 / 闹钟 ----
    def _geo(self, v, who):
        if isinstance(v, dict) and "isCurrentLocation" in v:
            return "当前位置"
        val = self.eval_val(v)
        if isinstance(val, str) and val.startswith("mapitem:"):
            name = val[len("mapitem:"):]
            if self._known(name):
                return name
            raise ConvError(CONV_ERR + f"（mock 无此地名 {name!r}）")
        raise ConvError(CONV_ERR + f"（{who} 收到非地图项值 {val!r}）")

    def _known(self, name):
        if name in self.geo:
            return True
        return any(isinstance(k, tuple) and name in k for k in self.geo)

    def _minutes(self, origin, dest):
        v = self.geo.get((origin, dest))
        if v is not None:
            return float(v)
        return float(self.geo[dest])

    def do_travel(self, ident, p):
        dest = self._geo(p.get("WFDestination"), "dest")
        src = p.get("WFGetDirectionsCustomLocation")
        origin = self._geo(src, "origin") if not (
            isinstance(src, dict) and src.get("isCurrentLocation")) else "当前位置"
        mode = self.to_text(self.eval_val(p.get("WFGetDirectionsActionMode")))
        self.travel_modes.append(mode)
        self.travel_calls.append((origin, dest))
        minutes = self._minutes(origin, dest) * MODE_FACTOR.get(mode, 1.0)
        if mode == "Transit":
            self.out[p["UUID"]] = Duration(seconds=minutes * 60)
        else:
            self.out[p["UUID"]] = TripInfo(minutes=minutes)

    def do_forecast(self, ident, p):
        loc = self._geo(p.get("WFWeatherCustomLocation"), "weather")
        day = dict(self.weather)
        day["location"] = loc
        self.out[p["UUID"]] = [dict(day), dict(day)]

    def do_wprop(self, ident, p):
        item = self.eval_val(p.get("WFInput"))
        name = p.get("WFContentItemPropertyName")
        self.out[p["UUID"]] = item[name]

    def do_alarm(self, ident, p):
        t = self.to_text(self.eval_val(p.get("dateComponents")))
        label = self.to_text(self.eval_val(p.get("name")))
        self.alarms.append((t, label, True))   # 新建即启用

    def do_find_alarms(self, ident, p):
        filt = p.get("WFContentItemFilter", {})
        fv = filt.get("Value", filt) if isinstance(filt, dict) else {}
        templates = fv.get("WFActionParameterFilterTemplates", [])
        prop, op, val = None, None, None
        for row in templates:
            prop = row.get("Property")
            op = row.get("Operator")
            sv = row.get("Values", {}).get("String", {})
            val = sv.get("Value", {}).get("string", "") if isinstance(sv, dict) else ""
        self.find_alarm_calls.append((prop, op, val))
        # v14.2 镜像真机：App Intent 实体属性 id 是小写「label」。
        # Property 不匹配合法 id（如误用 UI 名 "Label"）→ 过滤器被忽略 → 返回全部闹钟
        # （v14.1 真机症状：误删全部闹钟）。合法属性 id 集合来自
        # com_apple_clock_alarm_entity_wfcontent_item_sort_property（label/hours）。
        if prop not in ("label", "hours"):
            self.out[p["UUID"]] = list(self.alarms)  # 过滤失效 = 返回全部
            return
        matched = []
        for ent in self.alarms:
            t, l = ent[0], ent[1]
            if op == 4 and l == val:
                matched.append(ent)
            elif op == 99 and val in l:
                matched.append(ent)
            elif op == 8 and l.startswith(val):
                matched.append(ent)
        self.out[p["UUID"]] = matched

    def do_delete_alarms(self, ident, p):
        entities = self.eval_val(p.get("entities"))
        deleted = []
        if isinstance(entities, list):
            for e in entities:
                # 实体身份 = (time, label)：Toggle 停用改的是状态，不改身份
                # （镜像真机：实体是对象引用，停用后仍可被删除）
                for a in list(self.alarms):
                    if a[0] == e[0] and a[1] == e[1]:
                        self.alarms.remove(a)
                        deleted.append(a)
                        break
        self.delete_alarm_calls.append(deleted)
        self.out[p["UUID"]] = None

    def do_update_alarm(self, ident, p):
        # v14.7 遗留 mock（v15.0 起不应被调用——iOS 导入杀手已撤）
        entity = self.eval_val(p.get("alarm"))
        t = self.to_text(self.eval_val(p.get("time")))
        label = self.to_text(self.eval_val(p.get("label")))
        old = None
        if isinstance(entity, tuple) and entity in self.alarms:
            idx = self.alarms.index(entity)
            old = self.alarms[idx]
            self.alarms[idx] = (t, label, True)
        self.update_alarm_calls.append((old, (t, label)))
        self.out[p["UUID"]] = None

    def do_toggle_alarm(self, ident, p):
        """v15.0 Toggle Alarm —— operation="turn" + state=False -> 停用（enabled=False）。
        停用≠删除：闹钟仍在列表里（灰色），只是不再响。零删除零弹窗。"""
        entity = self.eval_val(p.get("alarm"))
        op = p.get("operation")
        state = p.get("state")
        if isinstance(entity, tuple) and entity in self.alarms:
            idx = self.alarms.index(entity)
            t, l = entity[0], entity[1]
            if op == "turn":
                want = bool(state)   # state=0 -> False（停用）
            elif op == "toggle":
                want = not entity[2]
            else:
                want = entity[2]
            self.alarms[idx] = (t, l, want)
        self.toggle_alarm_calls.append((entity, op, state))
        self.out[p["UUID"]] = None


# ---------- 用例 ----------
def cfg(dest="示例市示例区演示公园东1门", mode="驾车", arrive="08:30",
        prep="30", buf="8", start="当前位置"):
    return (f"目的地：{dest}\n通勤方式：{mode}\n到岗时间：{arrive}\n"
            f"起床准备：{prep}\n路上缓冲：{buf}\n起点：{start}")


def run_case(config_text, geo=None, weather="default", alarm_store=None,
             now=None, directions_map=None, menu_choice=None):
    pl = plistlib.load(open(PLIST, "rb"))
    acts = pl["WFWorkflowActions"]
    injected = False
    for a in acts:
        if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.gettext":
            a["WFWorkflowActionParameters"]["WFTextActionText"] = {
                "Value": {"string": config_text, "attachmentsByRange": {}},
                "WFSerializationType": "WFTextTokenString"}
            injected = True
            break
    assert injected, "未找到配置文本块"
    e = Engine(acts, geo=geo, weather=weather, alarm_store=alarm_store,
               now=now, directions_map=directions_map, menu_choice=menu_choice)
    try:
        e.run()
        return e, None
    except ExitShortcut:
        return e, "stop"
    except ConvError as ex:
        return e, f"conv:{ex}"


CASES = []


def case(name, expect, **kw):
    CASES.append((name, expect, kw))


# ---- v14 期望值（mock：directions 按未来时刻差异化返回）----
# 默认 NOW=2026-11-06 22:07
# Driving t0=25 -> dep0=510-8-25=477(07:57) -> rush 1980s=33min -> wake 510-30-8-33=439=07:19
# Transit t0=38(25*1.5) -> 回退 38min -> wake 434=07:14
# Walking t0=75(25*3) -> dep0=427(07:07) -> rush 4500s=75min -> wake 397=06:37
# Biking t0=50(25*2) -> dep0=452(07:32) -> rush 8640s=144min -> wake 328=05:28
# 外地长途 t0=72 -> dep0=430(07:10) -> rush 5640s=94min -> wake 378=06:18
# 到岗05:30 -> dep0=330-8-25=297(04:57) -> offpeak 1380s=23min -> wake 330-30-8-23=269=04:29
# 到岗11:00 -> dep0=660-8-25=627(10:27) -> normal 1680s=28min -> wake 660-30-8-28=594=09:54

# 1. 默认配置 Driving -> 07:19，编码「11.07廴07:19」（v17.0：MM.DD=响铃日，含起床时刻）
case("默认配置·当前位置出发（未来路况预估）",
     dict(alarm="07:19", label="11.07廴07:19",
          travel=[("当前位置", "示例市示例区演示公园东1门")],
          notify_has=["起床 07:19", "07:49 出发", "预估 33 分", "未来路况"],
          notify_lacks=["目的地", "降水概率", "此刻实测"]))

# 2-5. 空值哨兵
case("空白目的地（3 个空格）-> 哨兵拦截", dict(stop=True, travel=[], notify_has="有必填项没填"),
     config=cfg(dest="   "))
case("空目的地 -> 哨兵拦截", dict(stop=True, travel=[], notify_has="有必填项没填"),
     config=cfg(dest=""))
case("空到岗时间 -> 哨兵拦截", dict(stop=True, travel=[], notify_has="有必填项没填"),
     config=cfg(arrive=""))
case("空起床准备 -> 哨兵拦截", dict(stop=True, travel=[], notify_has="有必填项没填"),
     config=cfg(prep=""))

# 6-9. 起点归一化
case("空白起点 -> 归一当前位置", dict(alarm="07:19", travel=[("当前位置", "示例市示例区演示公园东1门")]),
     config=cfg(start="   "))
case("空起点 -> 当前位置", dict(alarm="07:19", travel=[("当前位置", "示例市示例区演示公园东1门")]),
     config=cfg(start=""))
case("起点当前位置字面 -> 当前位置", dict(alarm="07:19", travel=[("当前位置", "示例市示例区演示公园东1门")]),
     config=cfg(start="当前位置"))
case("起点「当前位置␣」-> trim 后按当前位置", dict(alarm="07:19", travel=[("当前位置", "示例市示例区演示公园东1门")]),
     config=cfg(start="当前位置 "))

# 10. 手动起点
case("手动起点 -> 搜索地点转地图项", dict(alarm="07:19", travel=[("示例市示例区科技园路599号", "示例市示例区演示公园东1门")]),
     config=cfg(start="示例市示例区科技园路599号"))

# 11. 半角冒号
case("半角冒号+前导空格 -> trim 正常", dict(alarm="07:19", travel=[("当前位置", "示例市示例区演示公园东1门")]),
     config=("目的地: 示例市示例区演示公园东1门\n通勤方式: 驾车\n"
             "到岗时间: 08:30\n起床准备: 30\n路上缓冲: 8\n起点: 当前位置"))

# 12. 格式哨兵
case("准备「30分钟」-> 格式哨兵拦截", dict(stop=True, travel=[], notify_has="有必填项没填"),
     config=cfg(prep="30分钟"))

# 13. 极端车程 600 -> dep0/rise0<30 -> 初值 guard 拦截（directions 查询前）
case("极端车程 600 分 -> 初值 guard 拦截", dict(stop=True, alarm=None, notify_has="配置不合理"),
     config=cfg(), geo={"示例市示例区演示公园东1门": 600})

# 14. 字段乱序
case("字段乱序 -> 解析正确", dict(alarm="07:19", travel=[("当前位置", "示例市示例区演示公园东1门")]),
     config=("起点：当前位置\n路上缓冲：8\n通勤方式：驾车\n目的地：示例市示例区演示公园东1门\n"
             "起床准备：30\n到岗时间：08:30"))

# 15. 全角空格
case("全角空格包围值 -> trim 正常", dict(alarm="07:19", travel=[("当前位置", "示例市示例区演示公园东1门")]),
     config=cfg(dest="　示例市示例区演示公园东1门　"))

# 16. 雨天
case("雨天 -> 通知带伞", dict(alarm="07:19", notify_has="带伞"), config=cfg(), weather="rain")

# 17. 起床恰好 00:30 -> 需 ETA=442 -> wake=510-30-8-442=30 放行
#     dep0=510-8-340=162(02:42) -> offpeak? 2:42 hour=2 -> offpeak
#     但场景是 override：rush=442*60=26520 -> 不对，需要直接 override directions_map
#     简化：用 directions_map 直接指定 rush 值 = 26520s = 442min
case("起床恰好 00:30 -> 放行", dict(alarm="00:30"),
     config=cfg(), geo={"示例市示例区演示公园东1门": 340},
     directions_map={("当前位置", "示例市示例区演示公园东1门", "AUTOMOBILE"):
                     {"rush": 26520, "offpeak": 26520, "normal": 26520}})

# 18. 到岗「8:3」-> 08:03 -> dep0=483-8-25=450(07:30) -> rush 33min -> wake 483-30-8-33=412=06:52
case("到岗「8:3」-> 按 08:03 算", dict(alarm="06:52",
                                 travel=[("当前位置", "示例市示例区演示公园东1门")]),
     config=cfg(arrive="8:3"))

# 19. 全角空格独占
case("目的地全角空格 -> trim 后哨兵拦截", dict(stop=True, travel=[], notify_has="有必填项没填"),
     config=cfg(dest="　　"))

# 20. POI 短名起点
case("起点「示例家园1区」-> 搜索命中", dict(alarm="07:19", travel=[("示例家园1区", "示例市示例区演示公园东1门")]),
     config=cfg(start="示例家园1区"))

# 21. 目的地短名
case("目的地「演示公园」短名 -> 子串搜索命中", dict(alarm="07:19", travel=[("当前位置", "示例市示例区演示公园东1门")]),
     config=cfg(dest="演示公园"))

# 22-23. 搜不到
case("目的地搜不到 -> 防呆提示", dict(stop=True, travel=[], notify_has="搜不到目的地"),
     config=cfg(dest="火星基地"))
case("起点搜不到 -> 防呆提示", dict(stop=True, travel=[], notify_has="搜不到起点"),
     config=cfg(start="火星基地"))

# 24. 步行 -> rush 75min -> 06:37
case("通勤方式步行 -> Walking，ETA 75 分",
     dict(alarm="06:37", modes=["Walking"],
          travel=[("当前位置", "示例市示例区演示公园东1门")]),
     config=cfg(mode="步行"))

# 25. 公交 -> 回退当下实测 38min -> 07:14
case("通勤方式公交 -> 回退当下实测 38 分",
     dict(alarm="07:14", modes=["Transit"],
          travel=[("当前位置", "示例市示例区演示公园东1门")],
          notify_has="当下实测"),
     config=cfg(mode="公交"))

# 26. 未知方式
case("通勤方式「开车」-> 格式哨兵拦截", dict(stop=True, travel=[], notify_has="有必填项没填"),
     config=cfg(mode="开车"))

# 27. 通知精简（v14.4：目的地/起点/方式不再进通知）
case("通知精简：核心 2-3 行，不含目的地/起点/方式详情",
     dict(alarm="07:19", notify_has=["起床 07:19", "07:49 出发"],
          notify_lacks=["📍", "🚩", "🧭", "目的地", "起点"]),
     config=cfg())
case("通知精简：手动起点仍正确参与计算（结果同默认）",
     dict(alarm="07:19",
          travel=[("示例家园1区", "示例市示例区演示公园东1门")],
          notify_lacks=["📍", "🚩", "🧭"]),
     config=cfg(start="示例家园1区"))

# 28. 外地长途 72min -> rush 94min -> wake 06:18
case("外地长途 72 分钟实测，ETA 预估 94 -> 06:18",
     dict(alarm="06:18",
          travel=[("示例市示例区演示花园6幢", "示例市示例区演示公园东1门")]),
     config=cfg(start="示例市示例区演示花园6幢"),
     geo={"示例市示例区演示花园6幢": 25,
          ("示例市示例区演示花园6幢", "示例市示例区演示公园东1门"): 72})

# 29. 骑行 -> dep0=05:58(hour=5,offpeak) -> 7800s=130min -> wake 342=05:42
case("手动起点+骑行（offpeak 130 分）",
     dict(alarm="05:42", modes=["Biking"],
          travel=[("示例家园1区", "示例市示例区演示公园东1门")]),
     config=cfg(mode="骑行", start="示例家园1区"),
     geo={("示例家园1区", "示例市示例区演示公园东1门"): 72})

# 30. v14 新增：到岗 05:30 -> offpeak 23min -> 04:29（验证未来时刻差异化）
case("到岗 05:30 -> 出发 04:57（低谷）-> 预估 23 分 -> 04:29",
     dict(alarm="04:29",
          travel=[("当前位置", "示例市示例区演示公园东1门")],
          notify_has="预估 23 分"),
     config=cfg(arrive="05:30"))

# 31. v14 新增：到岗 11:00 -> normal 28min -> 09:54（验证未来时刻差异化）
case("到岗 11:00 -> 出发 10:27（平峰）-> 预估 28 分 -> 09:54",
     dict(alarm="09:54",
          travel=[("当前位置", "示例市示例区演示公园东1门")],
          notify_has="预估 28 分"),
     config=cfg(arrive="11:00"))

# 32. v14 新增：routes 空数组 -> 防呆拦截（v14.1 E4：通知附响应摘要+出发时刻）
case("routes 空数组 -> 未来路况查询失败拦截",
     dict(stop=True, alarm=None, notify_has=["未来路况查询失败", "响应摘要", "出发时刻"]),
     config=cfg(dest="坐标异常测试点", start="示例市示例区示例路94号"),
     geo={"坐标异常测试点": 25, "示例市示例区示例路94号": 25})

# 33. v14.1 新增：接口 400 错误体 -> error.message 诊断分支原文展示
case("接口返回 error -> 诊断分支显示原文（departureDate invalid）",
     dict(stop=True, alarm=None,
          notify_has=["Apple 地图接口返回", "departureDate invalid", "出发时刻"]),
     config=cfg(dest="接口错误测试点", start="示例市示例区示例路94号"),
     geo={"接口错误测试点": 25, "示例市示例区示例路94号": 25})


def main():
    print(f"== v15 执行级仿真（{PLIST.split('/')[-1]}）==")
    print("== 新增：停旧建新（Toggle 停旧 + 建新，零删除零弹窗）==\n")
    fails = 0

    # ---- mock 语义自检 ----
    t72 = TripInfo(72)
    ok_bug = abs(Engine.to_num(t72) - 1.2) < 1e-9
    ok_dur = abs(Engine.to_num(Duration(4320)) - 4320) < 1e-9
    print(f"[mock语义] {'✓' if (ok_bug and ok_dur) else '✗'} "
          f"行程信息数字强转=小时，时长数字强转=秒")
    if not (ok_bug and ok_dur):
        fails += 1

    # ---- 静态审计 ----
    pl = plistlib.load(open(PLIST, "rb"))
    acts = pl["WFWorkflowActions"]
    finds = []
    find_pairs = []
    conds = []
    texts = []
    for a in acts:
        p = a["WFWorkflowActionParameters"]
        if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.text.replace":
            f = p.get("WFReplaceTextFind")
            if isinstance(f, dict):
                f = f.get("Value", {}).get("string", f)
            r = p.get("WFReplaceTextReplace")
            if isinstance(r, dict):
                r = r.get("Value", {}).get("string", r)
            finds.append(f)
            find_pairs.append((f, r))
        if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.conditional" \
                and p.get("WFControlFlowMode") == 0:
            conds.append(p.get("WFCondition"))
        if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.gettext":
            v = p.get("WFTextActionText", {})
            if isinstance(v, dict):
                texts.append(v.get("Value", {}).get("string", ""))
            else:
                texts.append(str(v))

    has_find_alarms = any(
        a["WFWorkflowActionIdentifier"]
        == "com.apple.mobiletimer-framework.MobileTimerIntents.MTGetAlarmsIntent"
        for a in acts)
    has_delete_alarms = any(
        a["WFWorkflowActionIdentifier"] == "com.apple.clock.DeleteAlarmIntent"
        for a in acts)
    has_update_alarm = any(
        a["WFWorkflowActionIdentifier"] == "com.apple.clock.UpdateAlarmIntent"
        for a in acts)
    # v15.0：停旧建新 —— MTToggleAlarmIntent 在位且全链路零删除
    has_toggle_alarm = any(
        a["WFWorkflowActionIdentifier"]
        == "com.apple.mobiletimer-framework.MobileTimerIntents.MTToggleAlarmIntent"
        for a in acts)
    n_toggle = sum(
        1 for a in acts
        if a["WFWorkflowActionIdentifier"]
        == "com.apple.mobiletimer-framework.MobileTimerIntents.MTToggleAlarmIntent")
    has_repeat_each = any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.repeat.each"
        and a["WFWorkflowActionParameters"].get("WFControlFlowMode") == 0
        for a in acts)
    # v14.9：停旧条件「Count > 0」（有旧「廴」就停用）——v16.0 每晚必做
    clean_thresh_ok = any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.conditional"
        and a["WFWorkflowActionParameters"].get("WFCondition") == 2
        and a["WFWorkflowActionParameters"].get("WFNumberValue") == "0"
        for a in acts)
    # v16.0：攒批菜单条件「Count >= 7」（攒满 7 只才弹清理菜单）
    menu_thresh_ok = any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.conditional"
        and a["WFWorkflowActionParameters"].get("WFCondition") == 3
        and a["WFWorkflowActionParameters"].get("WFNumberValue") == "7"
        for a in acts)
    has_adjdate = any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.adjustdate" for a in acts)
    has_fmtdate = any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.format.date" for a in acts)
    has_mmdd = False
    has_yyyymmdd = False
    has_iso = False
    fmt_pattern_key_ok = True   # v14.2：pattern 必须落在 WFDateFormat（keys.json 权威）
    iso_date_only = False   # v14.3：ISO 8601 纯日期（日期编码链入口）
    for a in acts:
        if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.format.date":
            pp = a["WFWorkflowActionParameters"]
            pat = pp.get("WFDateFormat", "")
            if pat == "Custom":
                fmt_pattern_key_ok = False   # v14.1 真机坏形态：样式字面量占了格式串键
            if not pat:
                pat = pp.get("WFDateFormatString", "")
            style = pp.get("WFDateFormatStyle", "")
            if pat == "MM.dd":
                has_mmdd = True
            if pat == "yyyy-MM-dd":
                has_yyyymmdd = True
            if style == "ISO 8601":
                has_iso = True
                if not pp.get("WFISO8601IncludeTime", False):
                    iso_date_only = True
    # v14.3：日期编码链 = ISO 纯日期 → split "-" → item(2)/item(3) → text 拼 MM.dd
    n_split_dash = sum(
        1 for a in acts
        if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.text.split"
        and a["WFWorkflowActionParameters"].get("WFTextCustomSeparator") == "-")
    n_item_idx = sum(
        1 for a in acts
        if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.getitemfromlist"
        and a["WFWorkflowActionParameters"].get("WFItemSpecifier") == "Item At Index")
    mmdd_chain_ok = iso_date_only and n_split_dash >= 1 and n_item_idx >= 2
    coef_gone = not any(t in ("1.3", "1.2", "1.0") for t in texts)
    coef_mul_gone = not any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.math"
        and a["WFWorkflowActionParameters"].get("WFMathOperation") == "×"
        and isinstance(a["WFWorkflowActionParameters"].get("WFMathOperand"), dict)
        for a in acts)
    filter_rows = []
    for a in acts:
        if "MTGetAlarmsIntent" in a["WFWorkflowActionIdentifier"]:
            filt = a["WFWorkflowActionParameters"].get("WFContentItemFilter", {})
            fv = filt.get("Value", filt) if isinstance(filt, dict) else {}
            filter_rows = fv.get("WFActionParameterFilterTemplates", [])
    filter_ok = (len(filter_rows) == 1
                 and filter_rows[0].get("Property") == "label"   # v14.2：App Intent 属性 id 小写
                 and filter_rows[0].get("Operator") == 99
                 and filter_rows[0].get("Values", {}).get("String", {})
                 .get("Value", {}).get("string") == "廴")        # v14.4：生僻字命名空间

    # v14.5：通知标题置空（原标题「通勤闹钟」与快捷方式名重复，无增量信息）
    notify_titles = []
    for a in acts:
        if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.notification":
            t = a["WFWorkflowActionParameters"].get("WFNotificationActionTitle", {})
            if isinstance(t, dict):
                notify_titles.append((t.get("Value", {}).get("string", ""),
                                      t.get("Value", {}).get("attachmentsByRange", {})))
            else:
                notify_titles.append((str(t), {}))
    title_blank_ok = (len(notify_titles) >= 7
                      and all(s == "" and not att for s, att in notify_titles))

    # v14.3 修复 B：CreateAlarm name 必须为 WFTextTokenString（display 参数权威形态，
    # VARIABLES.md runtime-verified），插值须为 ActionOutput + TEXT_COERCE
    # （dateComponents / wps 两路真机验证形态）。v14.2 的 WFTextTokenAttachment
    # 对 display 参数会渲染成默认名「闹钟」——真机实证。
    name_attach_ok = True
    for a in acts:
        if "MTCreateAlarmIntent" in a["WFWorkflowActionIdentifier"]:
            nm = a["WFWorkflowActionParameters"].get("name")
            ok = (isinstance(nm, dict)
                  and nm.get("WFSerializationType") == "WFTextTokenString")
            if ok:
                atts = (nm.get("Value") or {}).get("attachmentsByRange") or {}
                strv = (nm.get("Value") or {}).get("string", "")
                # 至少一个插值是 ActionOutput + TEXT_COERCE，且纯文本含「廴」（v14.4）
                ok = ("廴" in strv) and any(
                    (av or {}).get("Type") == "ActionOutput"
                    and any(g.get("CoercionItemClass") == "WFStringContentItem"
                            for g in (av or {}).get("Aggrandizements") or [])
                    for av in atts.values())
            if not ok:
                name_attach_ok = False

    # ---- v14 专项审计：HTTP 链路 + CalculateETA 移除 ----
    # 变化A：CalculateETAIntent 必须已移除
    calceta_gone = not any(
        "CalculateETAIntent" in a["WFWorkflowActionIdentifier"] for a in acts)
    # 变化B：downloadurl 在位 + WFURL=WFTextTokenString + WFHTTPMethod=GET
    has_downloadurl = False
    dl_url_ok = False
    dl_method_ok = False
    for a in acts:
        if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.downloadurl":
            has_downloadurl = True
            p = a["WFWorkflowActionParameters"]
            url = p.get("WFURL", {})
            dl_url_ok = (isinstance(url, dict)
                         and url.get("WFSerializationType") == "WFTextTokenString")
            dl_method_ok = (p.get("WFHTTPMethod") == "GET")
    # 变化B：urlencode / detect.dictionary / getvalueforkey / properties.locations 在位
    has_urlencode = any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.urlencode" for a in acts)
    has_detectdict = any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.detect.dictionary" for a in acts)
    has_getval = any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.getvalueforkey" for a in acts)
    n_locprop = sum(1 for a in acts
                    if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.properties.locations")
    # 变化C：公交回退分支（Transit 判断 + 预估来源变量）
    has_transit_branch = any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.conditional"
        and a["WFWorkflowActionParameters"].get("WFControlFlowMode") == 0
        and a["WFWorkflowActionParameters"].get("WFConditionalActionString") == "Transit"
        for a in acts)
    # 变化D：防呆（routes 空数组检查：count + 条件码 0 + WFNumberValue="1"）
    has_empty_guard = any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.conditional"
        and a["WFWorkflowActionParameters"].get("WFCondition") == 0
        and a["WFWorkflowActionParameters"].get("WFNumberValue") == "1"
        for a in acts)
    # v13 修复 B/C 保持
    find_desc_gone = True
    for a in acts:
        if "MTGetAlarmsIntent" in a["WFWorkflowActionIdentifier"]:
            if "AppIntentDescriptor" in a["WFWorkflowActionParameters"]:
                find_desc_gone = False

    # ---- v14.1 修复审计：编码硬化 + 错误诊断 + 字符串坐标 ----
    harden_plus = ("+", "%2B") in find_pairs
    harden_lb = ("[", "%5B") in find_pairs
    harden_rb = ("]", "%5D") in find_pairs
    gk_strings = set()
    for a in acts:
        if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.getvalueforkey":
            k = (a["WFWorkflowActionParameters"].get("WFDictionaryKey") or {}) \
                .get("Value", {}).get("string")
            if k:
                gk_strings.add(k)
    has_err_diag = ("error" in gk_strings and "message" in gk_strings
                    and ("error" in gk_strings))
    wps_str_coords = any('{"lat":"' in t for t in texts)
    wps_coerce_ok = False
    for a in acts:
        if a["WFWorkflowActionIdentifier"] != "is.workflow.actions.gettext":
            continue
        v = a["WFWorkflowActionParameters"].get("WFTextActionText", {})
        s = v.get("Value", {}).get("string", "") if isinstance(v, dict) else ""
        if s.startswith('[{"loc":{"lat":"'):
            atts = v.get("Value", {}).get("attachmentsByRange", {})
            coerced = 0
            for _rng, av in atts.items():
                # attachmentsByRange 条目为裸值字典（PARAMETER_TYPES.md 权威形态），
                # Aggrandizements 在顶层；兼容包裹形态
                ags = (av.get("Aggrandizements")
                       or (av.get("Value") or {}).get("Aggrandizements") or [])
                if any(g.get("CoercionItemClass") == "WFStringContentItem" for g in ags):
                    coerced += 1
            wps_coerce_ok = (coerced == 4 and len(atts) == 4)
            break
    del_bundle_ok = False
    for a in acts:
        if a["WFWorkflowActionIdentifier"] == "com.apple.clock.DeleteAlarmIntent":
            desc = a["WFWorkflowActionParameters"].get("AppIntentDescriptor", {})
            del_bundle_ok = (desc.get("BundleIdentifier") == "com.apple.clock"
                             and desc.get("AppIntentIdentifier") == "DeleteAlarmIntent")
    # v15.3：Toggle 停旧（先停后建后删）+ 先建后清顺序 + 无删除提示通知（v15.2 撤）
    toggle_form_ok = False
    for a in acts:
        if "MTToggleAlarmIntent" in a["WFWorkflowActionIdentifier"]:
            pp = a["WFWorkflowActionParameters"]
            desc = pp.get("AppIntentDescriptor", {})
            toggle_form_ok = (desc.get("BundleIdentifier") == "com.apple.clock"
                              and desc.get("AppIntentIdentifier") == "ToggleAlarmIntent"
                              and pp.get("operation") == "turn"
                              and pp.get("state") is False
                              and pp.get("ShowWhenRun") is False
                              and isinstance(pp.get("alarm"), dict)
                              and pp.get("alarm").get("WFSerializationType") == "WFTextTokenAttachment")
    idx_create = idx_del = -1
    for i, a in enumerate(acts):
        ident = a["WFWorkflowActionIdentifier"]
        if "MTCreateAlarmIntent" in ident and idx_create < 0:
            idx_create = i
        if "DeleteAlarmIntent" in ident and idx_del < 0:
            idx_del = i
    create_before_delete = (idx_create >= 0 and idx_del >= 0 and idx_create < idx_del)
    # v16.0：攒批菜单结构审计（CONTROL_FLOW.md 权威形态）
    menu_open_i = menu_case_del_i = menu_end_i = -1
    menu_form_ok = False
    for i, a in enumerate(acts):
        if a["WFWorkflowActionIdentifier"] != "is.workflow.actions.choosefrommenu":
            continue
        pp = a["WFWorkflowActionParameters"]
        m = pp.get("WFControlFlowMode")
        if m == 0 and menu_open_i < 0:
            menu_open_i = i
            menu_form_ok = (pp.get("WFMenuPrompt") == "是否删除累计闹钟?"
                            and pp.get("WFMenuItems") == ["取消", "删除"])
        elif m == 1 and pp.get("WFMenuItemTitle") == "删除":
            menu_case_del_i = i
        elif m == 2 and menu_end_i < 0:
            menu_end_i = i
    del_in_del_branch = (menu_case_del_i >= 0 and idx_del >= 0 and menu_end_i >= 0
                         and menu_case_del_i < idx_del < menu_end_i)
    # v15.3：「即将清除」提示通知已撤（用户反馈太繁琐）——全链路不得存在
    hint_notify_gone = True
    for a in acts:
        if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.notification":
            body = a["WFWorkflowActionParameters"].get("WFNotificationActionBody", {})
            if "即将清除" in json.dumps(body, ensure_ascii=False):
                hint_notify_gone = False
    create_desc_ok = False
    for a in acts:
        if "MTCreateAlarmIntent" in a["WFWorkflowActionIdentifier"]:
            desc = a["WFWorkflowActionParameters"].get("AppIntentDescriptor", {})
            create_desc_ok = (desc.get("BundleIdentifier") == "com.apple.mobiletimer"
                              and desc.get("AppIntentIdentifier") == "CreateAlarmIntent")

    v14_audits = [
        ("v14A CalculateETAIntent 已移除（设备不支持）", calceta_gone),
        ("v14B downloadurl 在位 + WFURL=WFTextTokenString", has_downloadurl and dl_url_ok),
        ("v14B downloadurl WFHTTPMethod=GET", dl_method_ok),
        ("v14B urlencode 在位", has_urlencode),
        ("v14B detect.dictionary 在位", has_detectdict),
        ("v14B getvalueforkey 在位", has_getval),
        ("v14B properties.locations x4（起终点经纬度）", n_locprop == 4),
        ("v14C 公交回退分支（Transit 判断）在位", has_transit_branch),
        ("v14D 防呆 routes 空数组检查（count<1）在位", has_empty_guard),
        ("v14E ISO 8601 Format Date 在位（departureDate 用）", has_iso),
        ("v13B Find Alarms 无 AppIntentDescriptor（保持）", find_desc_gone),
        ("v16.0A 攒批菜单在位（「是否删除累计闹钟?」+ 取消/删除，CONTROL_FLOW 形态）",
         menu_form_ok),
        ("v16.0B 菜单阈值 = Count ≥ 7（攒满 7 只才弹清理菜单）", menu_thresh_ok),
        ("v16.0C Delete 在菜单「删除」分支内（点取消零删除，删除由用户主动触发）",
         del_in_del_branch),
        ("v15.2B MTToggleAlarmIntent 停旧在位（Turn Off + Repeat 循环，零弹窗）",
         has_toggle_alarm and n_toggle == 1 and has_repeat_each),
        ("v15.2C Toggle 序列化合规（operation='turn' + state=False + 实体引用）",
         toggle_form_ok),
        ("v15.2D 先建后清顺序：Create 先于 Delete（弹窗挂起/取消绝不漏响）",
         create_before_delete),
        ("v15.3E 无「即将清除」提示通知（v15.2 撤——太繁琐，弹窗 - Off 已足辨旧）",
         hint_notify_gone),
        ("v13D CreateAlarm 描述符保持 v10.5 已验证形态", create_desc_ok),
        ("v14.1E1 URL Encode 硬化 +→%2B / [→%5B / ]→%5D", harden_plus and harden_lb and harden_rb),
        ("v14.1E3 error.message 诊断分支在位", has_err_diag),
        ("v14.1E2 wps 字符串坐标形态", wps_str_coords),
        ("v14.1E2 wps 四坐标 token 均带 TEXT_COERCE", wps_coerce_ok),
        ("v14.2A Format Date 格式串键=WFDateFormat（pattern 非 Custom 字面量）", fmt_pattern_key_ok),
        ("v14.3B CreateAlarm name=WFTextTokenString+TEXT_COERCE 插值（display 权威形态）", name_attach_ok),
        ("v14.4A 过滤值=「廴」生僻字命名空间（手动闹钟零误伤）", filter_ok),
        ("v14.4B 补零链 Replace Text ^(\d)$ -> 0$1 x10（to_hhmm×5：主 3+校准 2）",
         find_pairs.count((r"^(\d)$", "0$1")) == 10),
        ("v14.4C 通知无「即将清理」安全网（生僻字后误删风险归零）",
         not any("即将清理" in t for t in texts)),
        ("v14.4D 动作总数精简（<= 440，v17 晨检分支扩编）", len(acts) <= 440),
        ("v14.5A 通知标题全部置空（不与快捷方式名重复）", title_blank_ok),
    ]

    # ---- v14.6/v17.0 自动化版审计：WFWorkflowTriggers 双定时（23:00 主 + 06:00 晨检）----
    tg = pl.get("WFWorkflowTriggers", [])
    # v17.0 专项：Label 属性提取（AlarmEntity 标签解析）+ 提前闹钟命名空间 + 阈值
    has_label_agg = any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.getvariable"
        and any(g.get("PropertyName") == "Label"
                for g in ((a["WFWorkflowActionParameters"].get("WFVariable") or {})
                          .get("Value") or {}).get("Aggrandizements") or [])
        for a in acts)
    has_adv_ns = "提前廴" in json.dumps(acts, ensure_ascii=False)
    thresh_5_ok = any(
        a["WFWorkflowActionIdentifier"] == "is.workflow.actions.conditional"
        and a["WFWorkflowActionParameters"].get("WFCondition") == 3
        and a["WFWorkflowActionParameters"].get("WFNumberValue") == "5"
        for a in acts)
    if IS_AUTO:
        hours = sorted((t.get("WFTriggerSerializedParameters", {})
                        .get("WFTimeComponents", {}) or {}).get("hour", -1)
                       for t in tg)
        mins = [(t.get("WFTriggerSerializedParameters", {})
                 .get("WFTimeComponents", {}) or {}).get("minute", -1)
                for t in tg]
        t_ok = (len(tg) == 2 and hours == [6, 23] and all(m == 0 for m in mins)
                and all(t.get("WFTriggerIdentifier") == "WFTimeOfDayTrigger" for t in tg)
                and all(t.get("WFTriggerSerializedParameters", {})
                        .get("WFRecurrence", {}).get("frequency") == 3 for t in tg)
                and all(t.get("WFTriggerSerializedParameters", {})
                        .get("WFRecurrence", {}).get("interval") == 1 for t in tg)
                and all(b"Asia/Shanghai" in t.get("WFTriggerSerializedParameters", {})
                        .get("WFRecurrence", {}).get("calendar", b"").replace(b"\\/", b"/")
                        for t in tg))
        v14_audits.append(
            ("v17.0A 自动版双触发器 23:00 主流程 + 06:00 晨检（Asia/Shanghai 每日）", t_ok))
    else:
        v14_audits.append(
            ("v14.6B 手动版不含触发器（自动化由用户自配，运行时刻自适应主/晨检）", len(tg) == 0))
    v14_audits.append(
        ("v17.0B Label 属性提取在位（AlarmEntity 标签解析，晨检对比起床时刻）", has_label_agg))
    v14_audits.append(
        ("v17.0C 提前闹钟命名空间「提前廴」在位（变长才补设，同进攒批清理池）", has_adv_ns))
    v14_audits.append(
        ("v17.0D 晨检阈值：差值 ≥5 分钟才补设提前闹钟（明显变长判定）", thresh_5_ok))
    for name, ok in v14_audits:
        print(f"[v14审计] {'✓' if ok else '✗'} {name}")
        if not ok:
            fails += 1

    v12_audits = [
        ("Adjust Date +1 天在位", has_adjdate),
        ("Format Date 自定义格式在位", has_fmtdate),
        ("日期编码链 ISO 纯日期+Split+Item 拼 MM.dd 在位", mmdd_chain_ok),
        ("出发日期构造 ISO 纯日期拼 HHMM（yyyy-MM-dd HH:MM）在位",
         iso_date_only and has_iso),
        ("系数折算已移除（无 1.3/1.2/1.0）", coef_gone),
        ("系数乘法已移除（无变量乘法）", coef_mul_gone),
        ("Find Alarms 动作在位（MTGetAlarmsIntent）", has_find_alarms),
        ("v14.8A 无 UpdateAlarmIntent（macOS 专属，iOS 导入杀手，必须为 0）",
         not has_update_alarm),
        ("v16.0D 停旧阈值 = Count > 0（每晚停旧零弹窗）+ Delete 动作在位（攒批清旧）",
         clean_thresh_ok and has_delete_alarms),
        ("过滤行 label contains「廴」（v14.4 生僻字命名空间，只碰本产品闹钟）", filter_ok),
    ]
    core_audits = [
        ("空/空白哨兵 ^\\s*$ 在链路中", r"^\s*$" in finds),
        ("纯数字哨兵在链路中", r"^(?!\s*\d+\s*$).*$" in finds),
        ("到岗格式哨兵在链路中", r"^(?!\s*\d{1,2}:\d{1,2}\s*$).*$" in finds),
        ("当前位置精确判断（条件码 4）存在", 4 in conds),
        ("必填哨兵判断（包含 99）存在", 99 in conds),
        ("guard 小于判断（条件码 0）存在", 0 in conds),
        ("搜索地点动作 x2（目的地+起点）", sum(1 for a in acts if a["WFWorkflowActionIdentifier"]
                               == "is.workflow.actions.searchlocalbusinesses") == 2),
        ("搜不到防呆条件码 101 x2 + 接口错误诊断 101 x1", sum(1 for c in conds if c == 101) == 3),
        ("位置动作 x2（目的地+起点）", sum(1 for a in acts if a["WFWorkflowActionIdentifier"]
                           == "is.workflow.actions.location") == 2),
        ("通勤方式映射链在位",
         all((zh, en) in find_pairs for zh, en in
             (("驾车", "Driving"), ("步行", "Walking"),
              ("骑行", "Biking"), ("公交", "Transit")))),
        ("方式格式哨兵", r"^(?!(Driving|Walking|Biking|Transit)$).*$" in finds),
        ("时长->秒->÷60 换算链在位（≥2 处：实测+ETA）",
         sum(1 for a in acts if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.math"
             and a["WFWorkflowActionParameters"].get("WFMathOperation") == "÷"
             and a["WFWorkflowActionParameters"].get("WFMathOperand") == 60) >= 2),
        ("行程信息取「Travel Time」属性 x1（实测，ETA 改 HTTP）",
         sum(1 for a in acts
             if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.getvariable"
             and any(g.get("PropertyName") == "Travel Time"
                     for g in ((a["WFWorkflowActionParameters"].get("WFVariable") or {})
                               .get("Value") or {}).get("Aggrandizements") or [])) == 1),
        ("Transit 分流判断存在",
         any(a["WFWorkflowActionIdentifier"] == "is.workflow.actions.conditional"
             and a["WFWorkflowActionParameters"].get("WFControlFlowMode") == 0
             and a["WFWorkflowActionParameters"].get("WFConditionalActionString") == "Transit"
             for a in acts)),
    ]

    for name, ok in v12_audits + core_audits:
        mark = "✓" if ok else "✗"
        tag = "v12审计" if (name, ok) in v12_audits else "静态审计"
        print(f"[{tag}] {mark} {name}")
        if not ok:
            fails += 1

    # ---- 用例执行 ----
    for name, expect, kw in CASES:
        cfg_text = kw.get("config", cfg())
        e, err = run_case(cfg_text, geo=kw.get("geo"), weather=kw.get("weather", "default"),
                          now=kw.get("now"), directions_map=kw.get("directions_map"),
                          menu_choice=kw.get("menu_choice"))
        problems = []

        if expect.get("stop"):
            if err != "stop":
                problems.append(f"期望哨兵拦截(stop)，实际 {err or '跑完'}")
            if e.alarms:
                problems.append(f"拦截后不应建闹钟，实际 {e.alarms}")
            if expect.get("travel") == [] and e.travel_calls:
                problems.append(f"拦截前不应调行程，实际 {e.travel_calls}")
            frag = expect.get("notify_has")
            frags = frag if isinstance(frag, list) else ([frag] if frag else [])
            missing = [f for f in frags if not any(f in b for _, b in e.notifies)]
            if missing:
                problems.append(f"拦截通知中未见 {missing}")
        else:
            if err == "stop":
                problems.append("不应拦截，却被哨兵/guard stop")
            elif err:
                problems.append(f"执行异常 {err}")
            else:
                if "alarm" in expect:
                    got = e.alarms[0][0] if e.alarms else None
                    if got != expect["alarm"]:
                        problems.append(f"闹钟时间 {got} ≠ 期望 {expect['alarm']}")
                if "label" in expect:
                    got = e.alarms[0][1] if e.alarms else None
                    if got != expect["label"]:
                        problems.append(f"闹钟标签 {got!r} ≠ {expect['label']!r}")
                if "travel" in expect and e.travel_calls != expect["travel"]:
                    problems.append(f"行程调用 {e.travel_calls} ≠ {expect['travel']}")
                if "modes" in expect and e.travel_modes != expect["modes"]:
                    problems.append(f"通勤方式 {e.travel_modes} ≠ {expect['modes']}")
                frag = expect.get("notify_has")
                frags = frag if isinstance(frag, list) else ([frag] if frag else [])
                missing = [f for f in frags if not any(f in b for _, b in e.notifies)]
                if missing:
                    problems.append(f"通知中未见 {missing}")
                frag = expect.get("weather_has")
                if frag and not any(frag in b for _, b in e.notifies):
                    problems.append(f"通知中未见天气 {frag!r}")
                lack = expect.get("notify_lacks")
                lacks = lack if isinstance(lack, list) else ([lack] if lack else [])
                present = [l for l in lacks if any(l in b for _, b in e.notifies)]
                if present:
                    problems.append(f"通知不应含 {present}")

        if problems:
            fails += 1
            print(f"[用例] ✗ {name}")
            for pb in problems:
                print(f"        - {pb}")
        else:
            extra = ""
            if e.alarms:
                extra = f" -> 闹钟 {e.alarms[0][0]} 「{e.alarms[0][1]}」"
            elif expect.get("stop"):
                extra = " -> 已拦截"
            print(f"[用例] ✓ {name}{extra}")

    # ---- v14 专项：directions 未来时刻被使用（departureDate 断言）----
    e_d, _ = run_case(cfg())
    dep_ok = False
    if e_d.directions_calls:
        origin, dest, transport, dep = e_d.directions_calls[0]
        # 晚 22:07 运行：dep0=07:57，rise0=07:27 已过 -> +1 天 = 2026-11-07 07:57
        expect_dep = datetime(2026, 11, 7, 7, 57)
        dep_ok = (transport == "AUTOMOBILE" and dep == expect_dep
                  and origin == "当前位置" and dest == "示例市示例区演示公园东1门")
    print(f"[未来时刻] {'✓' if dep_ok else '✗'} "
          f"directions departureDate={e_d.directions_calls[0][3] if e_d.directions_calls else '-'} "
          f"（期望 2026-11-07 07:57 = 明早 dep0，transport=AUTOMOBILE）")
    if not dep_ok:
        fails += 1

    # 凌晨 00:30 运行：rise0 未过 -> 不加天 = 今天 07:57
    e_night, _ = run_case(cfg(), now=datetime(2026, 11, 6, 0, 30))
    dep_ok2 = False
    if e_night.directions_calls:
        dep2 = e_night.directions_calls[0][3]
        dep_ok2 = (dep2 == datetime(2026, 11, 6, 7, 57))
    print(f"[未来时刻] {'✓' if dep_ok2 else '✗'} "
          f"凌晨运行 departureDate={e_night.directions_calls[0][3] if e_night.directions_calls else '-'} "
          f"（期望 2026-11-06 07:57 = 今天，不加天）")
    if not dep_ok2:
        fails += 1

    # ---- v14 专项：未来时刻差异化（offpeak vs rush vs normal）----
    e_off, _ = run_case(cfg(arrive="05:30"))
    diff_ok = False
    if e_off.directions_calls:
        dep_off = e_off.directions_calls[0][3]
        diff_ok = (dep_off.hour == 4)  # 04:57 -> offpeak
    print(f"[未来时刻] {'✓' if diff_ok else '✗'} "
          f"到岗 05:30 -> departureDate hour={e_off.directions_calls[0][3].hour if e_off.directions_calls else '-'} "
          f"（期望 4 = 低谷区间）")
    if not diff_ok:
        fails += 1

    # ---- v14 专项：ETA 预估进倒推（通知双值 + 预估来源）----
    eta_ok = False
    for _, body in e_d.notifies:
        if "预估 33 分" in body and "未来路况" in body:
            eta_ok = True
    print(f"[ETA断言] {'✓' if eta_ok else '✗'} "
          f"驾车 25min 实测 -> ETA 预估 33 分进倒推，来源标注「未来路况」")
    if not eta_ok:
        fails += 1

    e_t, _ = run_case(cfg(mode="公交"))
    eta_ok2 = False
    for _, body in e_t.notifies:
        if "预估 38 分" in body and "当下实测" in body:
            eta_ok2 = True
    print(f"[ETA断言] {'✓' if eta_ok2 else '✗'} "
          f"公交 38min 回退当下实测，来源标注「当下实测」")
    if not eta_ok2:
        fails += 1

    # ---- v16.0 专项：日期编码 + 攒批清理（平时零删除，满 7 只弹菜单）----
    store = []
    e1, err1 = run_case(cfg(), alarm_store=store)
    n1 = len(store)
    e2, err2 = run_case(cfg(), alarm_store=store)
    n2 = len(store)
    enabled2 = [a for a in store if a[2]]
    repl_ok = (not err1 and not err2 and n1 == 1 and n2 == 2
               and len(enabled2) == 1 and enabled2[0][1] == "11.07廴07:19"
               and len(e1.menu_calls) == 0 and len(e2.menu_calls) == 0
               and sum(len(d) for d in e1.delete_alarm_calls) == 0
               and sum(len(d) for d in e2.delete_alarm_calls) == 0
               and len(e2.toggle_alarm_calls) == 1)
    print(f"[攒批·平时] {'✓' if repl_ok else '✗'} "
          f"双次运行零删除零菜单（<7 不弹），旧 1 只停用+新 1 只启用（共 {n2} 只，启用 {len(enabled2)}）")
    if not repl_ok:
        fails += 1

    # ---- v14.4 专项：旧版遗留保护（含「通勤」的非本版闹钟绝不触碰）----
    store2 = [("07:30", "通勤", True)]
    e3, err3 = run_case(cfg(), alarm_store=store2)
    labels2 = sorted(l for _, l, _ in store2)
    legacy_ok = (not err3 and len(store2) == 2
                 and labels2 == sorted(["通勤", "11.07廴07:19"])
                 and sum(len(d) for d in e3.delete_alarm_calls) == 0
                 and len(e3.toggle_alarm_calls) == 0
                 and len(e3.menu_calls) == 0)
    print(f"[遗留保护] {'✓' if legacy_ok else '✗'} "
          f"v10.5 遗留「通勤」保留不动（零 toggle/删除/菜单），新增「11.06廴」（现 {labels2}）")
    if not legacy_ok:
        fails += 1

    store3 = [("07:19", "通勤 07:19", True)]
    e4, err4 = run_case(cfg(), alarm_store=store3)
    labels3 = sorted(l for _, l, _ in store3)
    legacy_ok2 = (not err4 and len(store3) == 2
                  and labels3 == sorted(["通勤 07:19", "11.07廴07:19"])
                  and len(e4.toggle_alarm_calls) == 0)
    print(f"[遗留保护] {'✓' if legacy_ok2 else '✗'} "
          f"v11 遗留「通勤 07:19」保留不动，新增「11.06廴」（现 {labels3}）")
    if not legacy_ok2:
        fails += 1

    # ---- v14.4 专项：误触防护 —— 只碰「廴」标记的本产品闹钟 ----
    store4 = [("07:23", "闹钟", True), ("07:29", "通勤", True), ("07:44", "11.05廴", True)]
    e5, err5 = run_case(cfg(), alarm_store=store4)
    labels5 = sorted(l for _, l, _ in store4)
    old5 = [a for a in store4 if a[1] == "11.05廴"][0]
    keep_ok = (not err5 and len(store4) == 4
               and labels5 == sorted(["闹钟", "通勤", "11.05廴", "11.07廴07:19"])
               and old5[2] is False                  # 旧「廴」停用攒批，<7 不删
               and sum(len(d) for d in e5.delete_alarm_calls) == 0
               and len(e5.menu_calls) == 0
               and len(e5.toggle_alarm_calls) == 1)
    print(f"[误触防护] {'✓' if keep_ok else '✗'} "
          f"手动闹钟+手动「通勤」全保留，旧「11.05廴」停用攒批（<7 不删不弹菜单）（现 {labels5}）")
    if not keep_ok:
        fails += 1

    # 手动闹钟名含「通勤」也绝不触碰（v14.4 核心诉求）
    store5 = [("06:30", "起床 通勤", True), ("07:00", "通勤 带娃", True)]
    e6, err6 = run_case(cfg(), alarm_store=store5)
    labels5b = sorted(l for _, l, _ in store5)
    keep_ok2 = (not err6 and len(store5) == 3
                and labels5b == sorted(["起床 通勤", "通勤 带娃", "11.07廴07:19"])
                and len(e6.toggle_alarm_calls) == 0)
    print(f"[误触防护] {'✓' if keep_ok2 else '✗'} "
          f"名字含「通勤」的手动闹钟也全部保留（现 {labels5b}）")
    if not keep_ok2:
        fails += 1

    # ---- v16.0 攒批：6 只旧「廴」< 7 不弹菜单 ----
    store6 = [("07:23", "闹钟", True), ("07:29", "通勤", True),
              ("07:00", "11.01廴", True), ("07:10", "11.02廴", True), ("07:20", "11.03廴", True),
              ("07:30", "11.04廴", True), ("07:40", "11.05廴", True), ("07:50", "11.06廴", True)]
                                                            # 6 只「廴」+ 2 手动
    e7, err7 = run_case(cfg(), alarm_store=store6)
    labels7 = sorted(l for _, l, _ in store6)
    n6_ok = (not err7 and len(store6) == 9
             and len(e7.menu_calls) == 0                   # 6 < 7 不弹菜单
             and sum(len(d) for d in e7.delete_alarm_calls) == 0
             and len(e7.toggle_alarm_calls) == 6)
    print(f"[攒批·未满] {'✓' if n6_ok else '✗'} "
          f"6 只旧「廴」< 7：零菜单零删除（停 {len(e7.toggle_alarm_calls)}），共 {len(store6)} 只继续攒")
    if not n6_ok:
        fails += 1

    # ---- v16.0 攒批：7 只弹菜单，点「取消」保留 ----
    store7 = [("07:23", "闹钟", True), ("07:29", "通勤", True),
              ("07:00", "11.01廴", True), ("07:10", "11.02廴", True), ("07:20", "11.03廴", True),
              ("07:30", "11.04廴", True), ("07:40", "11.05廴", True), ("07:50", "11.06廴", True),
              ("08:00", "11.07廴", True)]                  # 7 只「廴」+ 2 手动
    e8, err8 = run_case(cfg(), alarm_store=store7, menu_choice="取消")
    n7_cancel_ok = (not err8 and len(store7) == 10
                    and len(e8.menu_calls) == 1
                    and e8.menu_calls[0][0] == "是否删除累计闹钟?"
                    and sum(len(d) for d in e8.delete_alarm_calls) == 0  # 取消=零删除
                    and len(e8.toggle_alarm_calls) == 7)
    print(f"[攒批·取消] {'✓' if n7_cancel_ok else '✗'} "
          f"7 只弹「是否删除累计闹钟?」菜单，点取消零删除继续攒（共 {len(store7)} 只）")
    if not n7_cancel_ok:
        fails += 1

    # ---- v16.0 攒批：7 只弹菜单，点「删除」批量清旧（手动绝不触碰）----
    store8 = [("07:23", "闹钟", True), ("07:29", "通勤", True),
              ("07:00", "11.01廴", True), ("07:10", "11.02廴", True), ("07:20", "11.03廴", True),
              ("07:30", "11.04廴", True), ("07:40", "11.05廴", True), ("07:50", "11.06廴", True),
              ("08:00", "11.07廴", True)]                  # 7 只「廴」+ 2 手动
    e9, err9 = run_case(cfg(), alarm_store=store8, menu_choice="删除")
    labels9 = sorted(l for _, l, _ in store8)
    n_del9 = sum(len(d) for d in e9.delete_alarm_calls)
    n7_del_ok = (not err9 and len(store8) == 3
                 and labels9 == sorted(["闹钟", "通勤", "11.07廴07:19"])
                 and len(e9.menu_calls) == 1
                 and n_del9 == 7                           # 删 7 只旧「廴」
                 and len(e9.toggle_alarm_calls) == 7)
    print(f"[攒批·删除] {'✓' if n7_del_ok else '✗'} "
          f"7 只弹菜单点「删除」→ 清 7 只旧「廴」（停 {len(e9.toggle_alarm_calls)} 删 {n_del9}），"
          f"手动 2 只保留（现 {labels9}）")
    if not n7_del_ok:
        fails += 1

    # ---- v17.0 晨检二次校准：起床前约 1 小时复查路况天气 ----
    # 场景基线：now=2026-11-07 06:00，今早闹钟「11.07廴07:15」（标签=响铃日+起床时刻）
    # 校准查询出发 07:45（原计划出发=旧起床+准备 30）-> rush 33min
    # -> 理想起床 07:19，比原 07:15 晚 4 分 = 变短（绝不动闹钟）
    store_m1 = [("07:15", "11.07廴07:15", True)]
    em1, erm1 = run_case(cfg(), alarm_store=store_m1, now=datetime(2026, 11, 7, 6, 0))
    m1_ok = (not erm1 and len(store_m1) == 1
             and store_m1[0] == ("07:15", "11.07廴07:15", True)
             and len(em1.notifies) == 0
             and len(em1.toggle_alarm_calls) == 0
             and sum(len(d) for d in em1.delete_alarm_calls) == 0
             and len(em1.menu_calls) == 0)
    print(f"[晨检·变短] {'✓' if m1_ok else '✗'} "
          f"路况变短（需晚起 4 分）-> 零动作零通知，原闹钟原样保留")
    if not m1_ok:
        fails += 1

    # 明显变长（rush 45min）-> 理想起床 07:07，比原 07:15 早 8 分 ≥5 -> 补设提前闹钟
    store_m2 = [("07:15", "11.07廴07:15", True)]
    em2, erm2 = run_case(
        cfg(), alarm_store=store_m2, now=datetime(2026, 11, 7, 6, 0),
        directions_map={("当前位置", "示例市示例区演示公园东1门", "AUTOMOBILE"):
                        {"rush": 2700, "offpeak": 2700, "normal": 2700}})
    m2_ok = (not erm2 and len(store_m2) == 2
             and ("07:07", "11.07提前廴07:07", True) in store_m2
             and ("07:15", "11.07廴07:15", True) in store_m2   # 原起床闹钟不动
             and any("已增设提前闹钟 07:07" in b for _, b in em2.notifies)
             and len(em2.toggle_alarm_calls) == 0
             and len(em2.menu_calls) == 0)
    print(f"[晨检·变长] {'✓' if m2_ok else '✗'} "
          f"路程明显变长（提前 8 分 ≥5）-> 补设「11.07提前廴07:07」，原闹钟不动")
    if not m2_ok:
        fails += 1

    # 持平（rush 38min -> 理想 07:14，只差 1 分 <5）-> 不动
    store_m3 = [("07:15", "11.07廴07:15", True)]
    em3, erm3 = run_case(
        cfg(), alarm_store=store_m3, now=datetime(2026, 11, 7, 6, 0),
        directions_map={("当前位置", "示例市示例区演示公园东1门", "AUTOMOBILE"):
                        {"rush": 2280, "offpeak": 2280, "normal": 2280}})
    m3_ok = (not erm3 and len(store_m3) == 1
             and store_m3[0] == ("07:15", "11.07廴07:15", True)
             and len(em3.notifies) == 0
             and len(em3.toggle_alarm_calls) == 0)
    print(f"[晨检·持平] {'✓' if m3_ok else '✗'} "
          f"路程差不多（差 1 分 <5）-> 绝不动闹钟（阈值防抖）")
    if not m3_ok:
        fails += 1

    # 防重：已设提前闹钟 -> 本次晨检静默跳过（绝不重复补设）
    store_m4 = [("07:07", "11.07提前廴07:07", True), ("07:15", "11.07廴07:15", True)]
    em4, erm4 = run_case(
        cfg(), alarm_store=store_m4, now=datetime(2026, 11, 7, 6, 30),
        directions_map={("当前位置", "示例市示例区演示公园东1门", "AUTOMOBILE"):
                        {"rush": 2700, "offpeak": 2700, "normal": 2700}})
    m4_ok = (erm4 == "stop" and len(store_m4) == 2
             and ("07:07", "11.07提前廴07:07", True) in store_m4
             and ("07:15", "11.07廴07:15", True) in store_m4
             and len(em4.notifies) == 0
             and len(em4.toggle_alarm_calls) == 0)
    print(f"[晨检·防重] {'✓' if m4_ok else '✗'} "
          f"已设提前闹钟 -> 静默跳过，零新建零触碰（重复晨检安全）")
    if not m4_ok:
        fails += 1

    # 兜底：清晨无今早闹钟（昨晚未跑）-> 转主流程补设（事故免疫）
    store_m5 = [("07:00", "11.01廴", False)]
    em5, erm5 = run_case(cfg(), alarm_store=store_m5, now=datetime(2026, 11, 7, 6, 0))
    labels_m5 = sorted(l for _, l, _ in store_m5)
    m5_ok = (not erm5 and len(store_m5) == 2
             and labels_m5 == sorted(["11.01廴", "11.07廴07:19"])
             and any("起床 07:19" in b for _, b in em5.notifies)
             and len(em5.toggle_alarm_calls) == 1)
    print(f"[晨检·兜底] {'✓' if m5_ok else '✗'} "
          f"清晨无今早闹钟 -> 自动转主流程补设「11.07廴07:19」（现 {labels_m5}）")
    if not m5_ok:
        fails += 1

    # 理想起床时刻已过（跑晚了）-> 警示立即出门，绝不建过去时间的闹钟
    store_m6 = [("07:15", "11.07廴07:15", True)]
    em6, erm6 = run_case(
        cfg(), alarm_store=store_m6, now=datetime(2026, 11, 7, 7, 30),
        directions_map={("当前位置", "示例市示例区演示公园东1门", "AUTOMOBILE"):
                        {"rush": 2700, "offpeak": 2700, "normal": 2700}})
    m6_ok = (not erm6 and len(store_m6) == 1
             and store_m6[0] == ("07:15", "11.07廴07:15", True)
             and any("立即出门" in b for _, b in em6.notifies)
             and len(em6.notifies) == 1)
    print(f"[晨检·已过] {'✓' if m6_ok else '✗'} "
          f"理想起床 07:07 已过（07:30 才跑）-> 只警示立即出门，不建过去闹钟")
    if not m6_ok:
        fails += 1

    # 雨天 + 路程未变长 -> 仅提示带伞（不动物、轻量单条）
    store_m7 = [("07:15", "11.07廴07:15", True)]
    em7, erm7 = run_case(cfg(), alarm_store=store_m7, now=datetime(2026, 11, 7, 6, 0),
                         weather="rain")
    m7_ok = (not erm7 and len(store_m7) == 1
             and store_m7[0] == ("07:15", "11.07廴07:15", True)
             and len(em7.notifies) == 1
             and "带伞" in em7.notifies[0][1]
             and len(em7.toggle_alarm_calls) == 0)
    print(f"[晨检·雨天] {'✓' if m7_ok else '✗'} "
          f"雨天且路程未变长 -> 仅「带伞」单条提示，闹钟绝不动")
    if not m7_ok:
        fails += 1

    # ---- v14.4 通知精简断言：2-3 行核心信息 ----
    notify_ok = False
    for _, body in e_d.notifies:
        if ("⏰ 起床 07:19" in body and "07:49 出发" in body
                and "预估 33 分" in body and "未来路况" in body
                and "目的地" not in body and "降水概率" not in body
                and "此刻实测" not in body and "已写入" not in body):
            notify_ok = True
    print(f"[通知格式] {'✓' if notify_ok else '✗'} "
          f"通知精简：起床/出发/预估 3 行核心，无冗余段落")
    if not notify_ok:
        fails += 1

    # ---- v17.1 温度行断言：天气+温度同一行，雨天带伞同行，不再单独换行 ----
    e_w, _ = run_case(cfg(), weather="default")
    e_r, _ = run_case(cfg(), weather="rain")
    wb = "\n".join(b for _, b in e_w.notifies)
    rb = "\n".join(b for _, b in e_r.notifies)
    # 默认 晴 15~22°C；雨天 小雨 14~19°C
    temp_ok = ("15~22°C" in wb and "晴" in wb
               and "14~19°C" in rb and "小雨" in rb and "带伞" in rb
               and "\n🌧" not in rb)   # 带伞不得单独成行
    print(f"[温度行] {'✓' if temp_ok else '✗'} "
          f"天气后接温度同一行（晴 15~22°C / 小雨 14~19°C，带伞同行不换行）")
    if not temp_ok:
        fails += 1

    # ---- 双次运行：改配置 -> 结果必须不同 ----
    e1b, _ = run_case(cfg(start="示例家园1区"))
    e2b, _ = run_case(cfg(start="当前位置"))
    ok_start = (e1b.travel_calls and e2b.travel_calls
                and e1b.travel_calls != e2b.travel_calls)
    print(f"[双次运行] {'✓' if ok_start else '✗'} 改起点 -> 行程参数必须变化")
    if not ok_start:
        fails += 1

    # ---- v14 专项：directions HTTP 调用在位 ----
    http_ok = len(e_d.http_calls) > 0 and "directions" in e_d.http_calls[0] and "departureDate=" in e_d.http_calls[0]
    print(f"[HTTP调用] {'✓' if http_ok else '✗'} "
          f"directions URL 含 departureDate 参数（{e_d.http_calls[0][:80] if e_d.http_calls else '-'}...）")
    if not http_ok:
        fails += 1

    # ---- 汇总 ----
    total = len(CASES) + len(v12_audits) + len(core_audits) + len(v14_audits) + 15
    print(f"\n== 结论: {'全部通过' if fails == 0 else f'{fails} 项失败'} ==")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
