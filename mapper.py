"""行对齐映射器 — 将抽取的原始值按 group_key 对齐为多行记录，并通过转换管道产出目标格式。

从 CrawlerMaterial 的 FieldMapper 通用化而来，核心改动：
- 去掉硬编码的 _to_camel() 映射（MaterialCode→materialCode 等），字段名直接使用规则 name
- 合并 ExtractionRule + FieldMapping 两层结构为单一 ExtractionRule（每条规则自带 transform 配置）
- 保留全部 8 种数据转换类型
"""

import re
from datetime import datetime
from typing import Any


class RowAligner:
    """将 HTML 抽取的原始字段按 group_key 行对齐，并执行数据转换。

    group_key 机制：
    当多条提取规则共享同一个 group_key（如 "row"）时，系统按索引逐行对齐。
    例如：
        规则A（name="material", group_key="row"）→ values: ["MAT_001", "MAT_002"]
        规则B（name="price", group_key="row"）   → values: ["880", "3150"]
        规则C（name="unit", group_key=None）     → values: ["元/kg"]
    结果产出两行:
        [{"material": "MAT_001", "price": 880.0, "unit": "元/kg"},
         {"material": "MAT_002", "price": 3150.0, "unit": "元/kg"}]

    group_key=None 的规则视为独立字段，会合并到每一行中。
    """

    def align(self, extracted_fields: list, rules: list) -> list[dict]:
        """将 ExtractedField 列表按规则对齐为多行字典列表。

        Args:
            extracted_fields: ExtractedField 列表，每个含 rule_name, group_key, values
            rules: ExtractionRule 列表，每个含 name, group_key, transform, transform_config, required

        Returns:
            list[dict] — 每条记录一个字典，键为规则的 name 字段

        alignment 算法：
        1. 构建 field_map: {rule_name: [values]}  从 ExtractedField 按 name 索引
        2. 按 group_key 将 rules 分组
        3. 确定最大行数（取同组内 values 最长的长度）
        4. 逐行逐组填充：取同组内每条规则的 values[i]（越界取 None），经 transform 后填入行字典
        5. 如果某行有 required=True 的字段缺失，丢弃该行
        6. 独立规则（group_key=None）的值合并到每一行
        """
        # 1. 按 name 索引抽取结果
        field_map: dict[str, list[str]] = {}
        for f in extracted_fields:
            field_map[f.rule_name] = f.values

        # 2. 按 group_key 分组 rules
        groups: dict[str | None, list] = {}
        for rule in sorted(rules, key=lambda r: getattr(r, 'sort_order', 0)):
            key = rule.group_key
            if key not in groups:
                groups[key] = []
            groups[key].append(rule)

        # 3. 分离独立规则（group_key=None）和分组规则
        none_rules = groups.pop(None, [])

        if not groups:
            # 没有分组规则 → 所有字段合并为单行记录
            row = self._build_row(field_map, none_rules)
            return [row] if row else []

        # 4. 确定最大行数：取所有分组规则中 values 的最大长度
        max_rows = 1
        for group_rules in groups.values():
            for rule in group_rules:
                vals = field_map.get(rule.name, [])
                if len(vals) > max_rows:
                    max_rows = len(vals)

        # 5. 逐行构建
        rows = []
        for i in range(max_rows):
            row = {}
            skip_row = False

            # 填充分组规则字段（同一行内来自同一 group_key 的多个字段）
            for _group_key, group_rules in groups.items():
                for rule in group_rules:
                    vals = field_map.get(rule.name, [])
                    raw_value = vals[i] if i < len(vals) else None
                    transformed = self._apply_transform(
                        raw_value, rule.transform, rule.transform_config
                    )
                    # 必填字段缺失 → 丢弃整行
                    if rule.required and (transformed is None or transformed == ""):
                        skip_row = True
                        break
                    row[rule.name] = transformed
                if skip_row:
                    break

            if skip_row:
                continue

            # 合并独立规则（group_key=None）的字段到当前行
            for rule in none_rules:
                vals = field_map.get(rule.name, [])
                raw_value = vals[0] if vals else None
                transformed = self._apply_transform(
                    raw_value, rule.transform, rule.transform_config
                )
                if rule.required and (transformed is None or transformed == ""):
                    skip_row = True
                    break
                row[rule.name] = transformed

            rows.append(row)

        return rows

    def _build_row(self, field_map: dict[str, list[str]], rules: list) -> dict | None:
        """无分组时构建单行记录。任一 required 字段缺失则返回 None。"""
        row = {}
        for rule in sorted(rules, key=lambda r: getattr(r, 'sort_order', 0)):
            vals = field_map.get(rule.name, [])
            raw_value = vals[0] if vals else None
            transformed = self._apply_transform(
                raw_value, rule.transform, rule.transform_config
            )
            # required 字段为空 → 整行无效
            if rule.required and (transformed is None or transformed == ""):
                return None
            row[rule.name] = transformed
        return row

    # ========== 8 种数据转换 ==========

    def _apply_transform(
        self, raw_value: str | None, transform_type: str, config: dict | None
    ) -> Any:
        """根据转换类型对原始值进行处理。

        支持的 transform_type：
        - none:          原样返回
        - regex:         正则提取，config 中设置 pattern 和 group（默认 group=0）
        - number_parse:  去除非数字字符后转为 float
        - date_parse:    按指定格式解析日期，输出 YYYY-MM-DD
        - static_value:  忽略原始值，返回 config 中的固定 value
        - prefix:        在原始值前添加 config.value
        - suffix:        在原始值后添加 config.value
        - multiply:      number_parse 后乘以 config.factor

        转换失败时返回原始值（不抛异常），保证整行不因单个字段转换失败而丢失。
        """
        if transform_type == "none":
            return raw_value

        if raw_value is None:
            return None

        try:
            if transform_type == "regex":
                pattern = config.get("pattern", "") if config else ""
                group = config.get("group", 0) if config else 0
                m = re.search(pattern, raw_value)
                return m.group(group) if m else raw_value

            elif transform_type == "number_parse":
                # 去除所有非数字、非小数点、非负号的字符后转 float
                cleaned = re.sub(r"[^\d.\-]", "", raw_value)
                return float(cleaned) if cleaned else 0.0

            elif transform_type == "date_parse":
                fmt = config.get("format", "%Y-%m-%d") if config else "%Y-%m-%d"
                try:
                    dt = datetime.strptime(raw_value.strip(), fmt)
                    return dt.strftime("%Y-%m-%d")
                except ValueError:
                    return raw_value

            elif transform_type == "static_value":
                return config.get("value", "") if config else ""

            elif transform_type == "prefix":
                prefix_val = config.get("value", "") if config else ""
                return f"{prefix_val}{raw_value}"

            elif transform_type == "suffix":
                suffix_val = config.get("value", "") if config else ""
                return f"{raw_value}{suffix_val}"

            elif transform_type == "multiply":
                factor = float(config.get("factor", 1)) if config else 1
                cleaned = re.sub(r"[^\d.\-]", "", raw_value)
                return float(cleaned) * factor if cleaned else 0.0

            else:
                # 未知转换类型，原样返回
                return raw_value
        except Exception:
            # 转换异常时返回原始值，保证整行不丢失
            return raw_value
