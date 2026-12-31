"""Field descriptions for desktop.v1. No current values or personal configuration."""

from . import config_schema as config


def field_directory() -> list[dict]:
    fields = []
    defaults = config.EffectivePreferences().to_dict()
    for group, values in defaults.items():
        layers = ["personal", "repo"] if group in config.REPO_TOP_LEVEL_KEYS else ["personal"]
        for leaf, default in (values.items() if isinstance(values, dict) else [("", values)]):
            key = f"{group}.{leaf}" if leaf else group
            fields.append({
                "key": key, "layers": ["personal"] if key == "follow.mode" else layers, "default": default,
                "lock": "", "nullable": default is None, "empty_list": False,
                "remove": "删去本层声明，恢复继承", **_constraints(group, leaf, key),
            })
    for key in (*config.REPO_BOOL_FLAGS, "default_track"):
        track = key == "default_track"
        fields.append({
            "key": key, "type": "track" if track else "bool", "layers": ["registration"],
            "default": None if track else config.resolve_repo_bool_flag({}, key, repo=""),
            "lock": "", "nullable": False, "empty_list": False,
            "constraint": "只能选择本仓已登记轨道" if track else "仅影响所选登记仓，不授予单次权限",
            "remove": "无轨沿用平台默认，单轨自动选择，多轨需指定" if track else "恢复关闭",
        })
    return fields


def _constraints(group: str, leaf: str, key: str) -> dict:
    if key == "confirm.合并主分支":
        return {"type": "enum", "values": ["开"], "lock": "合入主分支必须确认", "remove": "锁定，不能修改"}
    if group in ("confirm", "gates"):
        choices = config.VALID_GATE_VALUES if group == "gates" else config.VALID_CONFIRM_SWITCH_VALUES
        return {"type": "enum", "values": sorted(choices)}
    if group == "models":
        return {"type": "model", "constraint": "单个模型或非空有序候选池，名称不重复，可附 use",
                "null": config.MODEL_ROLE_GUIDANCE[leaf]["trigger"],
                "fallback": "stage" if leaf in config.STAGE_SUBSTAGE_MODEL_KEYS else None}
    if key == "follow.readonly_probe_hints":
        return {"type": "texts", "empty_list": True, "constraint": "非空文字列表，[] 清空继承提示"}
    if key == "follow.mode":
        return {"type": "enum", "values": list(config.FOLLOW_MODES)}
    if key == "follow.work_hours":
        return {"type": "hours", "constraint": "同日 HH:MM-HH:MM，结束晚于开始"}
    if key in ("retro", "prod_verify", "follow.workdays_only"):
        return {"type": "bool"}
    low, high = config.PATROL_RANGES.get(leaf, (1, None)) if group == "patrol" else (1, None)
    number = {"type": "number", "min": low, "max": high}
    if group == "concurrency":
        number["null"] = "无上限"
        if leaf == "max_group_mainline_sessions":
            number["constraint"] = "两者均有限时不能超过全机主线上限"
    if key == "review_limit":
        number["null"] = "遮盖上层整数，按路线档位回退"
    if key == "patrol.unit_context_pct":
        number["null"] = "关闭单元上下文自动发现"
    return number
