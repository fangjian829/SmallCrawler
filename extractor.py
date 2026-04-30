"""HTML 抽取器 — 基于 parsel (底层 lxml) 执行 CSS / XPath 选择器。

从 CrawlerMaterial 项目简化而来，核心改动：重写 _get_value()，
用 parsel 内置 API 替代原来 53 行的 isinstance/hasattr 分支判断。
"""

from dataclasses import dataclass
from parsel import Selector


@dataclass
class ExtractedField:
    """单条抽取规则的结果。

    Attributes:
        rule_name: 规则名称（对应配置中的 name 字段）
        group_key: 行对齐分组键。多条规则共享同一个 group_key 时，按索引逐行对齐
        values: 从 HTML 中提取到的原始字符串列表
    """
    rule_name: str
    group_key: str | None
    values: list[str]


class HtmlExtractor:
    """基于 CSS 选择器 / XPath 的 HTML 抽取器。

    用法:
        extractor = HtmlExtractor()
        fields = extractor.extract(html_content, rules)

    每条规则需包含以下属性（来自 config.ExtractionRule）:
        - name: str          输出字段名
        - selector: str      CSS 或 XPath 表达式
        - selector_type: str "css" 或 "xpath"
        - attribute: str     要提取的属性: "text"（内部文本）, "html"（内部 HTML）, 或任意 HTML 属性名
        - is_list: bool      是否提取所有匹配项（True）还是只取第一个（False）
        - group_key: str|None 行对齐分组键
    """

    @staticmethod
    def _get_value(el, attribute: str) -> str:
        """从 parsel 返回的元素中提取指定属性的值。

        简化后的实现仅依赖 parsel 内置 API：
        - 文本提取: 使用 css("::text").get()，处理 lxml 的 _Element 和 _ElementUnicodeResult 等内部类型
        - HTML 提取: 使用 .get() 获取 inner HTML
        - 属性提取: 使用 .attrib 字典获取任意 HTML 属性值（href, src, data-* 等）

        原版 CrawlerMaterial 的 _get_value() 有 53 行，6 个 isinstance/hasattr 分支，
        分别处理 str、_ElementStringResult、HtmlElement、etree._Element 等类型。
        parsel 的 css("::text").get() 已经内部处理了所有这些类型差异。
        """
        attr = attribute.strip().lower()
        if attr == "text":
            # parsel 的 ::text 伪元素选择器提取内部文本
            return (el.css("::text").get() or "").strip()
        elif attr == "html":
            # .get() 返回元素的 inner HTML 字符串
            return (el.get() or "").strip()
        else:
            # 提取 HTML 属性值（如 href、src、data-id 等）
            return el.attrib.get(attribute, "") if hasattr(el, "attrib") else ""

    def extract(self, html_content: str, rules: list) -> list[ExtractedField]:
        """根据规则列表从 HTML 中提取所有字段。

        Args:
            html_content: 原始 HTML 字符串
            rules: 规则对象列表，每个 rule 含 name, selector, selector_type, attribute, is_list, group_key

        Returns:
            ExtractedField 列表，每个元素包含一组提取到的值

        注意：
        - 对于 is_list=False 的规则，如果选择器没有匹配到任何元素，仍然产生一个 values=[] 的 ExtractedField
        - 对于 is_list=True 的规则，只有匹配到至少一个元素才产生结果
        - 单条规则的提取异常不会中断整个流程，而是产生一个空的 ExtractedField 继续处理
        """
        sel = Selector(text=html_content)
        results: list[ExtractedField] = []

        for rule in rules:
            try:
                # 根据选择器类型执行对应的选择
                if rule.selector_type == "css":
                    elements = sel.css(rule.selector)
                else:
                    elements = sel.xpath(rule.selector)

                # 对每个匹配的元素调用 _get_value 提取属性值
                values = []
                for el in elements:
                    val = self._get_value(el, rule.attribute)
                    if val:
                        values.append(val)

                # 非列表规则即使无匹配也产生空结果（保持规则数量一致）
                if not rule.is_list and not values:
                    results.append(ExtractedField(
                        rule_name=rule.name,
                        group_key=rule.group_key,
                        values=[],
                    ))
                else:
                    results.append(ExtractedField(
                        rule_name=rule.name,
                        group_key=rule.group_key,
                        values=values,
                    ))
            except Exception:
                # 单条规则解析失败时产生空结果，不中断整个流程
                results.append(ExtractedField(
                    rule_name=rule.name,
                    group_key=rule.group_key,
                    values=[],
                ))

        return results
