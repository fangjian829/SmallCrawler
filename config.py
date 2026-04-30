"""配置模型 — 使用 Pydantic 验证 YAML 配置文件的结构和数据类型。

所有配置集中在一个 YAML 文件中，通过 CrawlConfig 顶层模型统一加载和验证。
规则与输出字段合二为一：每条 ExtractionRule 自带 name（输出字段名）和 transform（转换方式），
不再像 CrawlerMaterial 那样分离 ExtractionRule + FieldMapping 两层。
"""

import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator


# ========== 会话 / 登录态 ==========

class SessionConfig(BaseModel):
    """登录态配置 — 支持三种方式提供身份凭证。

    优先级：cookie_string > cookies > 自动登录（login_url）
    - cookie_string: 从浏览器 DevTools → Application → Cookies 复制粘贴
    - cookies: 以字典形式指定单个 Cookie 键值对
    - login_url: 自动提交登录表单，从响应中提取 Cookie

    注意：login_data 中的值支持 ${ENV_VAR} 环境变量引用，
    避免将密码明文写入 YAML 配置文件。
    """

    cookies: dict[str, str] | None = None
    """手动指定 Cookie 键值对，如 {"sessionid": "abc123"}"""

    cookie_string: str | None = None
    """直接粘贴完整的 Cookie 字符串，格式: "key1=val1; key2=val2" """

    headers: dict[str, str] | None = None
    """自定义请求头，如 {"Authorization": "Bearer xxx"}"""

    login_url: str | None = None
    """自动登录接口 URL，配合 login_data 使用"""

    login_method: Literal["POST", "GET"] = "POST"
    """登录请求方法"""

    login_data: dict[str, str] | None = None
    """登录表单数据。值支持 ${ENV_VAR} 引用环境变量，如 "password": "${MY_PASS}" """

    login_selector: str | None = None
    """登录成功验证选择器。登录后检查页面是否出现此元素（如 ".user-avatar"），
    未找到则抛出异常。"""

    login_token_path: str | None = None
    """从登录响应 JSON 中提取 token 的路径（点号分隔），如 "data.token"。
    适用于登录 API 返回 JSON 格式 token 而非 Set-Cookie 的场景。"""

    login_cookie_name: str | None = None
    """将 login_token_path 提取的 token 设置为指定名称的 Cookie。
    如 "SMM_auth_token"。不设置则作为 Bearer Authorization header 发送。"""

    @model_validator(mode="after")
    def parse_cookie_string(self):
        """如果提供了 cookie_string，自动解析为 cookies 字典。

        cookie_string 格式: "key1=val1; key2=val2"
        解析后的 cookies 优先级低于显式声明的 cookies 字段。
        """
        if self.cookie_string and not self.cookies:
            parsed = {}
            for part in self.cookie_string.split(";"):
                part = part.strip()
                if "=" in part:
                    key, _, val = part.partition("=")
                    parsed[key.strip()] = val.strip()
            if parsed:
                self.cookies = parsed
        return self

    def has_cookies(self) -> bool:
        """是否配置了有效的 Cookie"""
        return bool(self.cookies)

    def has_auto_login(self) -> bool:
        """是否配置了自动登录"""
        return bool(self.login_url and self.login_data)


# ========== 代理 ==========

class ProxyConfig(BaseModel):
    """免费代理配置"""

    enabled: bool = False
    """是否启用代理"""

    refresh_on_startup: bool = True
    """是否在每次运行时刷新代理列表"""

    validate_timeout: int = 5
    """代理验证超时（秒）"""

    max_proxies: int = 20
    """代理池最大数量"""


# ========== 爬虫引擎 ==========

class CrawlerConfig(BaseModel):
    """爬虫引擎参数 — 控制并发、延迟、重试和超时

    说明：concurrency 配合 Semaphore 限制同时发起的请求数。
    每次请求前会随机延迟 delay_min~delay_max 秒。
    失败后最多重试 max_retries 次（即总共 max_retries+1 次尝试）。
    """

    concurrency: int = Field(default=1, ge=1, le=20)
    """最大并发请求数"""

    delay_min: float = Field(default=1.0, ge=0)
    """请求间最小延迟（秒）"""

    delay_max: float = Field(default=3.0, ge=0)
    """请求间最大延迟（秒）— 实际延迟在 [min, max] 区间随机取值"""

    max_retries: int = Field(default=3, ge=0, le=10)
    """最大重试次数（不含首次请求）"""

    timeout: int = Field(default=30, ge=5, le=300)
    """单次请求超时（秒）"""

    follow_redirects: bool = True
    """是否跟踪 HTTP 重定向。带 Cookie 请求时如遇重定向循环可设为 False"""


# ========== 提取规则 ==========

class ExtractionRule(BaseModel):
    """单条数据提取规则 — 定义从哪里提取、如何转换。

    与 CrawlerMaterial 的关键区别：
    - 不再分离 ExtractionRule（定位）和 FieldMapping（转换），两者合二为一
    - name 直接作为输出字段名，不再需要 _to_camel() 转换
    - group_key 用于表格多行提取时的行对齐（共用一个 key 的多条规则按索引对齐）
    """

    name: str
    """输出字段名，也是 group_key 对齐时的标识"""

    selector: str
    """CSS 或 XPath 选择器表达式"""

    selector_type: Literal["css", "xpath"] = "css"
    """选择器类型"""

    attribute: str = "text"
    """提取的属性。'text'=内部文本, 'html'=内部HTML, 其他=HTML属性名(如href,src,data-*)"""

    is_list: bool = False
    """是否提取所有匹配项。True 时提取全部匹配元素的列表，False 时只取第一个"""

    group_key: str | None = None
    """行对齐分组键。多条规则共用一个 group_key 时，按索引逐行对齐形成记录。
    设为 None 表示这是独立字段，会合并到每一行。"""

    transform: Literal[
        "none", "regex", "number_parse", "date_parse",
        "static_value", "prefix", "suffix", "multiply"
    ] = "none"
    """数据转换类型。支持的转换见 mapper.RowAligner._apply_transform() 的文档"""

    transform_config: dict | None = None
    """转换参数。不同转换类型需要的参数不同：
    - regex: {"pattern": "...", "group": 0}
    - date_parse: {"format": "%Y-%m-%d"}
    - static_value: {"value": "固定值"}
    - prefix/suffix: {"value": "前缀/后缀"}
    - multiply: {"factor": 1.5}
    """

    required: bool = True
    """是否必填。True 时如果该字段取值为空则丢弃整行"""


# ========== 输出 ==========

class OutputConfig(BaseModel):
    """输出配置"""

    format: Literal["json", "csv", "table"] = "json"
    """输出格式: json(默认), csv, table"""

    file: str = ""
    """输出文件路径。空字符串表示输出到 stdout"""


# ========== 顶层配置 ==========

class CrawlConfig(BaseModel):
    """爬虫任务顶层配置 — 对应一个完整的 YAML 配置文件"""

    name: str = ""
    """任务名称（仅用于标识和日志）"""

    url: str
    """目标网页 URL"""

    session: SessionConfig | None = None
    """登录态/会话配置（可选）。不配置则使用无认证的普通请求"""

    proxy: ProxyConfig = ProxyConfig()
    """代理配置（可选）"""

    crawler: CrawlerConfig = CrawlerConfig()
    """爬虫引擎参数（可选，均有默认值）"""

    rules: list[ExtractionRule]
    """提取规则列表。每条规则从页面中提取一个字段"""

    output: OutputConfig = OutputConfig()
    """输出配置（可选）"""

    @model_validator(mode="after")
    def validate_rules(self):
        """验证规则列表不能为空"""
        if not self.rules:
            raise ValueError("至少需要配置一条提取规则 (rules)")
        return self


# ========== YAML 加载器 ==========

_ENV_VAR_RE = re.compile(r"\$\{(\w+)\}")


def _resolve_env_vars(obj):
    """递归解析对象中的 ${ENV_VAR} 环境变量引用。

    支持在 YAML 配置的任意字符串值中使用 ${VAR_NAME} 语法引用环境变量，
    常用于 login_data 中的密码等敏感信息。

    例如 YAML 中写 password: "${DB_PASS}"，
    运行时从环境变量 DB_PASS 读取实际值。
    """
    if isinstance(obj, str):
        def replacer(m):
            return os.environ.get(m.group(1), m.group(0))
        return _ENV_VAR_RE.sub(replacer, obj)
    elif isinstance(obj, dict):
        return {k: _resolve_env_vars(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_resolve_env_vars(item) for item in obj]
    return obj


def load_config(path: str | Path) -> CrawlConfig:
    """加载并验证 YAML 配置文件。

    Args:
        path: YAML 文件路径

    Returns:
        验证后的 CrawlConfig 实例

    Raises:
        FileNotFoundError: 配置文件不存在
        yaml.YAMLError: YAML 语法错误
        pydantic.ValidationError: 配置字段不符合模型定义
    """
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    if not isinstance(raw, dict):
        raise ValueError("配置文件必须是 YAML 字典/映射格式")

    # 解析环境变量引用（在 Pydantic 验证之前）
    raw = _resolve_env_vars(raw)

    return CrawlConfig(**raw)
