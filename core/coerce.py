"""通用宽松类型转换：把配置里的原始值按字段声明类型转换。

原属 ``core/interfaces/common/coerce.py``；邮件账号模型下沉到 core 后，core 也需要
这套转换，故迁移到这里，接入端改为 re-export。
"""

from __future__ import annotations

INVALID = object()   # 类型不合法的哨兵


def coerce_int(value, default: int, *, minimum: int | None = None,
               maximum: int | None = None) -> int:
    """宽松 int：非法值回落 default，再按上下界收敛（配置脏值不应让启动崩溃）。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = int(default)
    if minimum is not None:
        number = max(minimum, number)
    if maximum is not None:
        number = min(maximum, number)
    return number


def coerce_value(type_name, value):
    """按字段声明的类型做宽松转换；无法转换返回 ``INVALID``。

    ``from __future__ import annotations`` 生效时 ``field.type`` 是字符串，
    所以两种形态都要处理。
    """
    name = type_name if isinstance(type_name, str) else getattr(type_name, "__name__", "")
    if isinstance(value, bool) and name in ("int", "float"):
        return INVALID            # True/False 不是合法的数字配置
    try:
        if name == "bool":
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            if isinstance(value, (int, float)):
                return bool(value)
            return INVALID
        if name == "int":
            return int(value)
        if name == "float":
            return float(value)
        if name == "str":
            # JSON null 表示"清空"，不能落成字符串 "None"（会被 is_ready 误判为已配置）
            if value is None:
                return ""
            return value if isinstance(value, str) else str(value)
    except (TypeError, ValueError):
        return INVALID
    return value

def coerce_persist_fields(cls, data: dict, persist_fields, *, log_tag: str = "",
                          skip: tuple = (), logger=None) -> dict:
    """按字段类型白名单宽松转换账号配置；非法值告警后跳过（用默认值）。"""
    from dataclasses import fields

    types = {f.name: f.type for f in fields(cls)}
    kwargs: dict = {}
    for name in persist_fields:
        if name in skip or name not in data:
            continue
        coerced = coerce_value(types.get(name, "str"), data[name])
        if coerced is INVALID:
            if logger is not None:
                logger.warning(
                    f"[{log_tag}] 配置项 {name}={data[name]!r} 类型不合法，改用默认值"
                )
            continue
        kwargs[name] = coerced
    return kwargs


def persist_dict(obj, persist_fields) -> dict:
    """只序列化白名单字段（运行参数不落盘）。"""
    return {name: getattr(obj, name) for name in persist_fields}
