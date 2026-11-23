#!/usr/bin/env python3
"""iOS 27 引擎仿真测试（Shortcuts 10.0 / WorkflowKit 10.0 世代）。

基准数据全部来自 Apple 引擎提取，不做猜测：
  - shortcutkit（macOS 27.2 build 26B118 / Shortcuts 10.0 build 5114.0.6.204 提取）：
    PARAM_KINDS / PARAM_VARIABLE_TYPES / LEGACY_KEYS / CONDITION / _check_kind 语义
  - SK_param-enc.json：actionParameters（参数类）/ parameterClasses（stateClass）/
    actionOutputNames（官方输出名）/ actionDefaults（If 的 WFConditions 默认形态）
  - keys.json：iOS 27 Simulator + macOS 27 ToolKit v78 参数键与类型
  - BEST_PRACTICES.md：Apple 全条件码样本验证的 If 规范（WFInput 包装、按码配比较值键）

用法:  python3 simulate_ios27.py file1.plist [file2.plist ...]
退出码: 0 = 全部 PASS（允许 WARN），1 = 存在 FAIL
"""
import json
import plistlib
import sys
import pathlib

HERE = pathlib.Path("/root/.pyenv/versions/3.11.1/lib/python3.11/site-packages/shortcutkit")
sys.path.insert(0, str(HERE.parent))
import shortcutkit as sk  # noqa: E402

REF = pathlib.Path("/root/.codebuddy/artifact/ref")
PARAM_ENC = json.loads((REF / "SK_param-enc.json").read_text())
KEYS78 = json.loads((REF / "keys.json").read_text())["tools"]
DEFS = json.loads((HERE / "data" / "builtin-actions.json").read_text())

OUT_NAMES = PARAM_ENC["actionOutputNames"]
PARAM_CLASSES = PARAM_ENC["parameterClasses"]
ACTION_PARAMS = PARAM_ENC["actionParameters"]

CONDITION = sk.CONDITION
LEGACY_KEYS = sk.LEGACY_KEYS
PARAM_KINDS = sk.PARAM_KINDS
PARAM_VAR_TYPES = sk.PARAM_VARIABLE_TYPES

# 文档权威键补充：Format Date 自定义格式必须设 WFDateFormatString=pattern
# （DATE_TIME.md / PARAMETER_TYPES.md / BEST_PRACTICES.md / SKILL.md 四处一致；
#   keys.json v78 参数表仅收录 UI 参数，未含此键，此处按文档白名单放行）
_EXTRA_KEYS = {
    "is.workflow.actions.format.date": {"WFDateFormatString"},
    # v14.7 UpdateAlarmIntent：shortcutkit ACTIONS 未收录，键表以 keys.json 权威
    # （alarm/isEnabled/time/label/recurrenceDays/allowsSnooze）
    "com.apple.clock.UpdateAlarmIntent": {"alarm", "time", "label",
                                         "isEnabled", "allowsSnooze"},
    # v15.0 MTToggleAlarmIntent：键表以 keys.json/apple-app-intents 权威
    # （operation/state/alarm/ShowWhenRun）；序列化对齐 SK_param-enc 语料
    "com.apple.mobiletimer-framework.MobileTimerIntents.MTToggleAlarmIntent":
        {"operation", "state", "alarm", "ShowWhenRun"},
}

STD_KEYS = {"UUID", "GroupingIdentifier", "WFControlFlowMode", "CustomOutputName"}

# 条件码 -> (比较值键, 主语类型需求)   BEST_PRACTICES.md §条件码规范
CODE_SPEC = {
    0: ("WFNumberValue", "number"), 1: ("WFNumberValue", "number"),
    2: ("WFNumberValue", "number"), 3: ("WFNumberValue", "number"),
    4: ("WFConditionalActionString", "text"), 5: ("WFConditionalActionString", "text"),
    8: ("WFConditionalActionString", "text"), 9: ("WFConditionalActionString", "text"),
    99: ("WFConditionalActionString", "text"), 999: ("WFConditionalActionString", "text"),
    100: (None, "any"), 101: (None, "any"), 1003: ("WFNumberValue", "number"),
}

# 动作输出类型 -> 语义类
NUM_TYPES = {"NSDecimalNumber", "WFNumberContentItem"}
TXT_TYPES = {"NSString", "NSAttributedString", "WFStringContentItem", "WFRichTextContentItem"}
COERCE_CLASS = {"WFNumberContentItem": "number", "WFStringContentItem": "text",
                "WFRichTextContentItem": "text", "WFBooleanContentItem": "number",
                "WFDateContentItem": "date", "WFDictionaryContentItem": "dict",
                "WFLocationContentItem": "location", "WFURLContentItem": "text"}


class Report:
    def __init__(self, path):
        self.path = path
        self.items = []      # (level, section, msg)

    def ok(self, sec, msg):
        self.items.append(("PASS", sec, msg))

    def warn(self, sec, msg):
        self.items.append(("WARN", sec, msg))

    def fail(self, sec, msg):
        self.items.append(("FAIL", sec, msg))

    @property
    def n_fail(self):
        return sum(1 for lv, _, _ in self.items if lv == "FAIL")

    @property
    def n_warn(self):
        return sum(1 for lv, _, _ in self.items if lv == "WARN")

    def dump(self):
        print(f"\n{'='*74}\n== iOS 27 引擎仿真测试 :: {pathlib.Path(self.path).name}\n{'='*74}")
        for lv, sec, msg in self.items:
            mark = {"PASS": " ✓", "WARN": " !", "FAIL": " ✗"}[lv]
            print(f"[{sec}]{mark} {msg}")
        verdict = "PASS" if self.n_fail == 0 else "FAIL"
        print(f"-- 结论: {verdict}（{self.n_fail} FAIL / {self.n_warn} WARN / "
              f"{sum(1 for lv,_,_ in self.items if lv=='PASS')} PASS）")
        return self.n_fail


def walk_refs(obj):
    """产出所有引用 (host_params, key, inner_dict)：WFTextTokenAttachment 的 Value、
    Type=Variable 包装内层、token string 的每个 attachment。"""
    if isinstance(obj, dict):
        st = obj.get("WFSerializationType")
        if st == "WFTextTokenAttachment" and isinstance(obj.get("Value"), dict):
            yield obj["Value"]
        elif st == "WFTextTokenString":
            for a in obj.get("Value", {}).get("attachmentsByRange", {}).values():
                if isinstance(a, dict):
                    yield a
        elif obj.get("Type") == "Variable" and isinstance(obj.get("Variable"), dict):
            inner = obj["Variable"]
            if inner.get("WFSerializationType") == "WFTextTokenAttachment":
                yield inner["Value"]
            else:
                yield from walk_refs(inner)
        else:
            for v in obj.values():
                yield from walk_refs(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk_refs(v)


def ref_type(inner):
    return inner.get("Type")


def coerced(inner):
    ags = inner.get("Aggrandizements") or []
    for a in ags:
        if isinstance(a, dict) and a.get("Type") == "WFCoercionVariableAggrandizement":
            return a.get("CoercionItemClass")
    return None


def out_types(identifier):
    """动作的官方输出类型集合。"""
    d = DEFS.get(identifier, {})
    o = d.get("Output") or {}
    t = list(o.get("Types") or [])
    cat = sk.ACTIONS.get(identifier) or {}
    t += list(cat.get("outputTypes") or [])
    return set(t)


def semantic_class(identifier, inner):
    """引用的语义类: number/text/...  优先强转类，其次输出类型，unknown 视为 None。"""
    c = coerced(inner)
    if c:
        return COERCE_CLASS.get(c, "other")
    if inner.get("Type") == "ActionOutput":
        ts = out_types_by_uuid.get(inner.get("OutputUUID"), set())
        if ts & NUM_TYPES:
            return "number"
        if ts & TXT_TYPES:
            return "text"
        return None
    return None  # Variable/Ask/Clipboard 等命名变量类型引擎不可静态推断


def utf16_units(s):
    return len(s.encode("utf-16-le")) // 2


def simulate(path):
    r = Report(path)
    pl = plistlib.load(open(path, "rb"))
    actions = pl.get("WFWorkflowActions", [])

    # ---- 0. 骨架 ----
    ver = pl.get("WFWorkflowClientVersion")
    if ver == "4018.0.4":
        r.ok("骨架", f"WFWorkflowClientVersion = {ver}（Shortcuts 10.0 权威值）")
    else:
        r.warn("骨架", f"WFWorkflowClientVersion = {ver!r}（权威值 4018.0.4）")
    if pl.get("WFWorkflowTypes") == []:
        r.ok("骨架", "WFWorkflowTypes = []（权威值）")
    else:
        r.warn("骨架", f"WFWorkflowTypes = {pl.get('WFWorkflowTypes')!r}（权威值 []）")

    # 输出类型 / identifier 索引（供主语类型推断与输出名校对）
    global out_types_by_uuid
    out_types_by_uuid = {}
    ident_of_uuid = {}
    for a in actions:
        p = a["WFWorkflowActionParameters"]
        if "UUID" in p:
            out_types_by_uuid[p["UUID"]] = out_types(a["WFWorkflowActionIdentifier"])
            ident_of_uuid[p["UUID"]] = a["WFWorkflowActionIdentifier"]

    ids = set(ident_of_uuid)
    refs = set()

    groups = {}  # gid -> list of (mode, index)
    for i, a in enumerate(actions):
        ident = a["WFWorkflowActionIdentifier"]
        p = a["WFWorkflowActionParameters"]
        sec = f"动作#{i+1}"
        name = (DEFS.get(ident) or {}).get("Name") or ident.split(".")[-1]

        # ---- 1. identifier 合法性 ----
        if ident in DEFS or ident in sk.ACTIONS:
            pass
        elif ident.startswith("com.apple.") and "AppIntentDescriptor" in p:
            desc = p["AppIntentDescriptor"]
            need = {"AppIntentIdentifier", "BundleIdentifier", "Name", "TeamIdentifier"}
            miss = need - set(desc)
            if miss:
                r.fail("AppIntent", f"{sec} {name}: AppIntentDescriptor 缺键 {sorted(miss)}")
        else:
            r.fail("identifier", f"{sec}: 未知动作 {ident}")

        # ---- 2. 参数键合法性（复刻 Shortcut.action 的 known 集合）----
        known = set(STD_KEYS)
        d = DEFS.get(ident) or {}
        for prm in d.get("Parameters", []):
            if isinstance(prm, dict) and prm.get("Key"):
                known.add(prm["Key"])
        inp = d.get("Input")
        if isinstance(inp, dict) and inp.get("ParameterKey"):
            known.add(inp["ParameterKey"])
        known |= LEGACY_KEYS.get(ident, set())
        known |= _EXTRA_KEYS.get(ident, set())
        known |= set((sk.ACTIONS.get(ident) or {}).get("params", []))
        if "AppIntentDescriptor" in p or ident.startswith("com.apple."):
            known.add("AppIntentDescriptor")
        if known - STD_KEYS or LEGACY_KEYS.get(ident):
            unknown = set(p) - known
            if unknown:
                r.fail("参数键", f"{sec} {name}: 引擎不识别的键 {sorted(unknown)}")

        # ---- 3. 参数值类型（PARAM_KINDS + _check_kind 语义；AppIntent 键按 keys.json 放宽）----
        kinds = PARAM_KINDS.get(ident, {})
        is_intent = ident.startswith("com.apple.")
        for k, v in p.items():
            if k in STD_KEYS or k == "AppIntentDescriptor":
                continue
            if is_intent:
                # AppIntent 枚举数组（如 repeats: com_apple_clock_repeat_day）接受 list
                if isinstance(v, (list, dict)) or v is None:
                    continue
            problem = sk._check_kind(kinds.get(k, "any"), v)
            if problem and k == "WFNumberValue" and isinstance(v, str):
                # Apple 样本规范（BEST_PRACTICES §条件码规范）：数字比较值以字符串书写；
                # _check_kind 只认数值，此处按规范放行数字字符串。
                try:
                    float(v)
                    problem = None
                except ValueError:
                    pass
            if problem:
                r.fail("参数类型", f"{sec} {name}.{k}: {problem}")

        # ---- 4. 引用变量类型限制 ----
        restricted = PARAM_VAR_TYPES.get(ident, {})
        for k, v in p.items():
            if k in restricted:
                allow = restricted[k]
                for inner in walk_refs(v):
                    t = ref_type(inner)
                    if t and allow and t not in allow:
                        r.fail("变量类型", f"{sec} {name}.{k}: 不接受 {t} 引用（允许 {sorted(allow)}）")

        # ---- 5. UUID 规范 + 引用闭合 ----
        u = p.get("UUID")
        if u:
            if not (len(u) == 36 and u == u.upper() and u.count("-") == 4):
                r.fail("UUID", f"{sec}: UUID 非大写标准形 {u!r}")
        for inner in walk_refs({k: v for k, v in p.items() if k != "UUID"}):
            if inner.get("Type") == "ActionOutput":
                refs.add(inner.get("OutputUUID"))
        # 控制流收集
        gid = p.get("GroupingIdentifier")
        if gid:
            groups.setdefault(gid, []).append((p.get("WFControlFlowMode"), i, name))

        # ---- 7. token UTF-16 偏移（占位符位置 == 其前缀的 UTF-16 长度）----
        for k, v in p.items():
            if isinstance(v, dict) and v.get("WFSerializationType") == "WFTextTokenString":
                sv = v.get("Value", {})
                s = sv.get("string", "")
                att = sv.get("attachmentsByRange", {})
                slots = [i for i, ch in enumerate(s) if ch == "￼"]
                if len(slots) != len(att):
                    r.fail("token", f"{sec} {name}.{k}: 占位符 {len(slots)} 个 ≠ 附件 {len(att)} 个")
                else:
                    for (rng, a_), pos in zip(sorted(att.items(),
                            key=lambda kv: int(kv[0].split(",")[0].strip("{"))), slots):
                        off, ln = (int(x) for x in rng.strip("{}").split(","))
                        if off != utf16_units(s[:pos]) or ln != 1:
                            r.fail("token", f"{sec} {name}.{k}: 附件偏移 {rng} 应为 {{{utf16_units(s[:pos])}, 1}}")
                        break_ = False  # noqa: F841
        # ---- 17. 空参数检查（BEST_PRACTICES: 不输出空占位动作）----
        if ident == "is.workflow.actions.gettext":
            t = p.get("WFTextActionText")
            empty = (isinstance(t, str) and not t.strip()) or \
                    (isinstance(t, dict) and t.get("WFSerializationType") == "WFTextTokenString"
                     and not t.get("Value", {}).get("string", "").strip()
                     and not t.get("Value", {}).get("attachmentsByRange"))
            if empty:
                r.warn("空参数", f"{sec} Text 动作内容为空")

    # ident_of_uuid：UUID -> identifier（供输出名校对）
    ident_of_uuid = {}
    for a in actions:
        p = a["WFWorkflowActionParameters"]
        if "UUID" in p:
            ident_of_uuid[p["UUID"]] = a["WFWorkflowActionIdentifier"]

    # ---- 5b. 引用闭合 ----
    dangling = refs - ids
    if dangling:
        r.fail("引用闭合", f"OutputUUID 无对应动作: {sorted(dangling)[:5]}（共 {len(dangling)} 处）")
    else:
        r.ok("引用闭合", f"{len(refs)} 处输出引用全部闭合，UUID 全大写")

    # ---- 6b. 输出名逐条校对官方表 ----
    bad_names = []
    for a in actions:
        p = a["WFWorkflowActionParameters"]
        for inner in walk_refs({k: v for k, v in p.items() if k != "UUID"}):
            if inner.get("Type") == "ActionOutput":
                src = ident_of_uuid.get(inner.get("OutputUUID"))
                want = OUT_NAMES.get(src)
                got = inner.get("OutputName")
                if want and got != want:
                    bad_names.append(f"{src.split('.')[-1]}: 引用写 {got!r} 官方 {want!r}")
    if bad_names:
        for b in sorted(set(bad_names)):
            r.fail("输出名", b)
    else:
        r.ok("输出名", "全部 ActionOutput 引用的 OutputName 与官方 actionOutputNames 一致")

    # ---- 8. 控制流配对 ----
    flow_ok = True
    for gid, evs in groups.items():
        modes = [m for m, _, _ in evs]
        if modes[0] != 0 or modes[-1] != 2 or any(m not in (0, 1, 2) for m in modes):
            r.fail("控制流", f"组 {gid[:8]}… 的 mode 序列异常 {modes}")
            flow_ok = False
        elif modes.count(0) != 1 or modes.count(2) != 1:
            r.fail("控制流", f"组 {gid[:8]}… start/end 不配对 {modes}")
            flow_ok = False
    if flow_ok and groups:
        r.ok("控制流", f"{len(groups)} 个控制流组 start/middle/end 配对正确")

    # ---- 9/10/11/12. If 专项 ----
    n_if = 0
    for i, a in enumerate(actions):
        ident = a["WFWorkflowActionIdentifier"]
        p = a["WFWorkflowActionParameters"]
        if ident != "is.workflow.actions.conditional" or p.get("WFControlFlowMode") != 0:
            continue
        n_if += 1
        sec = f"If#{n_if}"
        wi = p.get("WFInput")

        # 9. WFInput 必须 Type=Variable 包装（Apple 全条件码样本规范）
        if not (isinstance(wi, dict) and wi.get("Type") == "Variable"
                and isinstance(wi.get("Variable"), dict)
                and wi["Variable"].get("WFSerializationType") == "WFTextTokenAttachment"):
            r.fail("If输入", f"{sec}: WFInput 必须是 Type=Variable 包装的 WFTextTokenAttachment，实际 {str(wi)[:80]}")
            continue

        inner = wi["Variable"]["Value"]
        cond = p.get("WFCondition")

        # 10. 条件码合法 + 比较值键匹配
        if cond not in CODE_SPEC:
            r.fail("If条件", f"{sec}: 条件码 {cond!r} 不在 Apple 样本码表")
            continue
        key, need = CODE_SPEC[cond]
        if key is None:
            extra = [k for k in ("WFNumberValue", "WFConditionalActionString", "WFAnotherDate", "WFDuration")
                     if k in p]
            if extra:
                r.fail("If比较值", f"{sec}: 存在性条件（码 {cond}）不应带比较值键 {extra}")
            else:
                r.ok("If比较值", f"{sec}: 存在性条件（码 {cond}）无多余比较值")
        else:
            if key not in p:
                r.fail("If比较值", f"{sec}: 条件码 {cond} 需要 {key}，实际缺失（红字「请为此操作中的每个参数选取值」直接来源）")
            else:
                # 11. WFNumberValue 的形态（BEST_PRACTICES: 数字比较值以字符串字面量书写）
                if key == "WFNumberValue":
                    nv = p[key]
                    if isinstance(ni := nv, bool) or not isinstance(ni, (int, float, str)):
                        r.fail("If比较值", f"{sec}: WFNumberValue 类型非法 {nv!r}")
                    elif isinstance(nv, (int, float)):
                        r.warn("If比较值", f"{sec}: WFNumberValue={nv!r} 是数字字面量；Apple 样本规范是字符串 "
                               f"（探针实测整数可用，迁移兼容，保险起见可改 \"{nv}\"）")
                    else:
                        r.ok("If比较值", f"{sec}: WFNumberValue={nv!r} 字符串形态（Apple 样本规范）")
                else:
                    sv = p[key]
                    if not (isinstance(sv, str) or
                            (isinstance(sv, dict) and sv.get("WFSerializationType") == "WFTextTokenString")):
                        r.fail("If比较值", f"{sec}: {key} 形态非法 {str(sv)[:60]}")
                    else:
                        r.ok("If比较值", f"{sec}: {key} 形态正确")

        # 12. 主语类型 × 条件码（红字根因靶：类型不定 → 比较值槽无法确定 → 「请选取值」）
        scls = semantic_class(ident_of_uuid.get(inner.get("OutputUUID")), inner)
        where = ident_of_uuid.get(inner.get("OutputUUID"), "?").split(".")[-1]
        if scls is None:
            r.fail("If主语", f"{sec}: 主语来自 {where}（输出类型引擎不可推断）× 条件码 {cond}（需要 {need}）"
                   f" → 比较值槽类型无法确定，红字「请为此操作中的每个参数选取值」的直接机制。"
                   f" 修复：主语 attachment 加 coerce→{'WFNumberContentItem' if need=='number' else 'WFStringContentItem'}")
        elif need == "number" and scls != "number":
            r.warn("If主语", f"{sec}: 主语 {where} 是 {scls}，条件码 {cond} 需要 number（文本可被引擎强转，但槽类型可能异常；"
                   f"建议 coerce→WFNumberContentItem）")
        elif need == "text" and scls not in ("text", "number"):
            r.warn("If主语", f"{sec}: 主语 {where} 是 {scls}，条件码 {cond} 需要 text（建议 coerce→WFStringContentItem）")
        else:
            r.ok("If主语", f"{sec}: 主语 {where} 类型 {scls} × 条件码 {cond}（{need}）匹配")

        # 13. 编码器对照：shortcutkit.if_ 同语义重建的键集
        try:
            opname = [k for k, v in CONDITION.items() if v == cond][0]
            s2 = sk.Shortcut("t")
            num = p.get("WFNumberValue")
            if isinstance(num, str):  # Apple 样本：数字比较值以字符串书写，编码器入口吃数值
                try:
                    num = float(num) if "." in num else int(num)
                except ValueError:
                    pass
            sref = sk.ref({"WFWorkflowActionParameters": {"UUID": inner.get("OutputUUID")},
                           "_outputName": inner.get("OutputName", "Output")})
            if isinstance(num, (int, float)) and not isinstance(num, bool):
                s2.if_(sref, opname, num)
            elif "WFConditionalActionString" in p:
                s2.if_(sref, opname, p["WFConditionalActionString"])
            else:
                s2.if_(sref, opname)
            expect = set(s2.actions[0]["WFWorkflowActionParameters"])
            got = set(p)
            if expect <= got and got - expect <= {"UUID"}:
                r.ok("If编码", f"{sec}: 与 Apple 引擎编码器（shortcutkit.if_）键集一致 {sorted(expect)}")
            else:
                r.fail("If编码", f"{sec}: 与引擎编码器键集不一致 期望 {sorted(expect)} 实际 {sorted(got)}")
        except Exception as e:  # noqa: BLE001
            r.warn("If编码", f"{sec}: 编码器对照异常 {e}")

    if n_if == 0:
        r.warn("If主语", "文件中没有 If 动作")

    # ---- 14. Aggrandizements 合法性 ----
    for a in actions:
        p = a["WFWorkflowActionParameters"]
        for inner in walk_refs({k: v for k, v in p.items() if k != "UUID"}):
            for ag in inner.get("Aggrandizements") or []:
                t = ag.get("Type")
                if t == "WFCoercionVariableAggrandizement":
                    if ag.get("CoercionItemClass") not in sk.CONTENT_ITEM_CLASSES:
                        r.fail("强转", f"CoercionItemClass {ag.get('CoercionItemClass')!r} 不在引擎类表")
                elif t == "WFDateFormatVariableAggrandizement":
                    bad = set(ag) - {"Type", "WFDateFormatStyle", "WFTimeFormatStyle",
                                     "WFISO8601IncludeTime", "WFRelativeDateFormatStyle"}
                    if bad:
                        r.fail("强转", f"日期格式 aggrandizement 多余键 {sorted(bad)}")
                elif t not in ("WFPropertyVariableAggrandizement",):
                    r.warn("强转", f"未识别的 aggrandizement 类型 {t!r}")

    # ---- 15. AppIntent 参数键 vs iOS 27 ToolKit v78 ----
    for i, a in enumerate(actions):
        ident = a["WFWorkflowActionIdentifier"]
        p = a["WFWorkflowActionParameters"]
        if not ident.startswith("com.apple."):
            continue
        tool = KEYS78.get(ident)
        if not tool:
            r.warn("AppIntent", f"动作#{i+1} {ident}: keys.json 无条目（AppIntent 目录局限，真机可用性另验）")
            continue
        want = {prm["key"] for prm in tool["parameters"]}
        user_keys = set(p) - STD_KEYS - {"AppIntentDescriptor"}
        miss = want - user_keys
        extra = user_keys - want
        if extra:
            r.fail("AppIntent", f"动作#{i+1} {ident}: 多余参数键 {sorted(extra)}（iOS 27 ToolKit v78 键表 {sorted(want)}）")
        if miss:
            r.warn("AppIntent", f"动作#{i+1} {ident}: 未填参数键 {sorted(miss)}（有默认值则可省）")
        if not extra:
            r.ok("AppIntent", f"动作#{i+1} {ident}: 参数键均在 iOS 27 ToolKit v78 键表内")

    # ---- 16. 位置参数专项（真机「无法将文本转换为位置」根因靶）----
    # WFLocationParameter 运行时把值转 Placemark：{isCurrentLocation:bool} 走当前位置；
    # 引用形态 roundtrip 合法但运行时 geocode 文本——空/纯空白文本 geocode 必失败。
    loc_n = 0
    loc_fail = 0
    for i, a in enumerate(actions):
        ident = a["WFWorkflowActionIdentifier"]
        p = a["WFWorkflowActionParameters"]
        loc_keys = {pr["key"] for pr in (ACTION_PARAMS.get(ident) or [])
                    if pr.get("class") == "WFLocationParameter"}
        for k, v in p.items():
            if k not in loc_keys:
                continue
            loc_n += 1
            sec = f"动作#{i+1} {ident.split('.')[-1]}.{k}"
            if isinstance(v, dict) and v.get("WFSerializationType") == "WFTextTokenAttachment":
                inner = v.get("Value") or {}
                if not inner.get("Type"):
                    r.fail("位置参数", f"{sec}: attachment 缺 Type"); loc_fail += 1
                continue  # 变量/输出引用 = roundtrip 合法形态（防呆由执行级仿真保证）
            if isinstance(v, dict) and "isCurrentLocation" in v:
                if set(v) - {"isCurrentLocation"}:
                    r.warn("位置参数", f"{sec}: isCurrentLocation 字典带多余键 {sorted(set(v)-{'isCurrentLocation'})}")
                continue
            if isinstance(v, dict) and "legacyVariableString" in v:
                s = (v.get("legacyVariableString") or {}).get("string", "")
                if not s.strip():
                    r.fail("位置参数", f"{sec}: legacyVariableString 为空/纯空白 → 真机「无法将文本转换为位置」")
                    loc_fail += 1
                continue
            if isinstance(v, dict) and v.get("WFSerializationType") == "WFTextTokenString":
                sv = v.get("Value", {})
                s, att = sv.get("string", ""), sv.get("attachmentsByRange", {})
                if not att and not s.strip():
                    r.fail("位置参数", f"{sec}: 纯空白文本字面量进位置参数 → 「无法将文本转换为位置」")
                    loc_fail += 1
                continue
            if isinstance(v, str):
                if not v.strip():
                    r.fail("位置参数", f"{sec}: 空白裸字符串进位置参数 → 「无法将文本转换为位置」")
                    loc_fail += 1
                else:
                    r.warn("位置参数", f"{sec}: 裸字符串 {v[:24]!r}（引擎 reserialize 为 legacyVariableString，等价 UI 手输）")
                continue
            r.fail("位置参数", f"{sec}: 非法形态 {type(v).__name__}"); loc_fail += 1
    if loc_n:
        if loc_fail == 0:
            r.ok("位置参数", f"{loc_n} 个 WFLocationParameter 值形态全部合法"
                 f"（无空/纯空白文本进入；引用形态 roundtrip 验证）")
    else:
        r.warn("位置参数", "文件中没有 WFLocationParameter")

    # ---- 17. 位置参数来源追踪（v10.3 核心：文本绝不进位置参数）----
    # 真机根因：文本变量（如「示例家园1区」）进 WFLocationParameter 时引擎隐式
    # geocode 失败 -> 「无法将文本转换为位置」。v10.3 要求所有引用形态的位置参数
    # 追溯到 searchlocalbusinesses（Apple Maps 搜索 -> 地图项）或 {isCurrentLocation}。
    u2a = {a["WFWorkflowActionParameters"].get("UUID"): (i, a)
           for i, a in enumerate(actions)}
    var_src = {}  # 变量名 -> 赋值来源 OutputUUID
    for a in actions:
        p = a["WFWorkflowActionParameters"]
        if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.setvariable":
            wi = (p.get("WFInput") or {}).get("Value") or {}
            if wi.get("OutputUUID"):
                var_src[p.get("WFVariableName")] = wi["OutputUUID"]

    def _origin(uu, depth=0):
        """输出 UUID -> 'mapitem' | 'text' | 'other'（地图项来源追踪）"""
        if uu not in u2a or depth > 12:
            return "other"
        _, a = u2a[uu]
        ident = a["WFWorkflowActionIdentifier"]
        p = a["WFWorkflowActionParameters"]
        if ident == "is.workflow.actions.searchlocalbusinesses":
            return "mapitem"
        if ident == "is.workflow.actions.getitemfromlist":
            wi = (p.get("WFInput") or {}).get("Value") or {}
            return _origin(wi.get("OutputUUID"), depth + 1)
        if ident == "is.workflow.actions.location":
            wi = (p.get("WFLocation") or {}).get("Value") or {}
            return _origin(wi.get("OutputUUID"), depth + 1)
        if ident == "is.workflow.actions.getvariable":
            vn = ((p.get("WFVariable") or {}).get("Value") or {}).get("VariableName")
            if vn in var_src:
                return _origin(var_src[vn], depth + 1)
        if ident in ("is.workflow.actions.gettext", "is.workflow.actions.text.replace",
                     "is.workflow.actions.text.split"):
            return "text"
        return "other"

    trace_fail = 0
    trace_n = 0
    has_search = any(a["WFWorkflowActionIdentifier"] ==
                     "is.workflow.actions.searchlocalbusinesses" for a in actions)
    for i, a in enumerate(actions):
        ident = a["WFWorkflowActionIdentifier"]
        p = a["WFWorkflowActionParameters"]
        loc_keys = {pr["key"] for pr in (ACTION_PARAMS.get(ident) or [])
                    if pr.get("class") == "WFLocationParameter"}
        for k, v in p.items():
            if k not in loc_keys or not (isinstance(v, dict)
                    and v.get("WFSerializationType") == "WFTextTokenAttachment"):
                continue
            trace_n += 1
            inner = v.get("Value") or {}
            sec = f"动作#{i+1} {ident.split('.')[-1]}.{k}"
            if inner.get("Type") == "ActionOutput":
                src = _origin(inner.get("OutputUUID"))
            elif inner.get("Type") == "Variable":
                vn = inner.get("VariableName")
                if vn in var_src:
                    src = _origin(var_src[vn])
                else:
                    src = "unassigned"
                    r.fail("来源追踪", f"{sec}: 变量「{vn}」从未被赋值")
                    trace_fail += 1
                    continue
            else:
                src = "other"
            if src == "text":
                r.fail("来源追踪",
                       f"{sec}: 引用的值源自文本链 → 文本进位置参数 = "
                       f"真机「无法将文本转换为位置」根因（须经 searchlocalbusinesses）")
                trace_fail += 1
            elif src != "mapitem":
                r.fail("来源追踪", f"{sec}: 引用来源为 {src}，不是搜索地点产出的地图项")
                trace_fail += 1
    if trace_n:
        if trace_fail == 0 and has_search:
            r.ok("来源追踪", f"{trace_n} 个引用形态位置参数全部追溯到"
                 f" searchlocalbusinesses 地图项（文本零进入）")
        elif not has_search:
            r.fail("来源追踪", "引用形态位置参数存在，但链路中没有 searchlocalbusinesses"
                   "（文本->地图项转换缺失）")
    else:
        if has_search:
            r.ok("来源追踪", "有搜索地点动作（纯 {isCurrentLocation} 位置参数）")
        else:
            r.warn("来源追踪", "无引用形态位置参数且无 searchlocalbusinesses")

    return r.dump()


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    fails = 0
    for f in sys.argv[1:]:
        fails += simulate(f)
    print(f"\n######## 总计: {'全部通过' if fails == 0 else f'{fails} 项失败'} ########")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
