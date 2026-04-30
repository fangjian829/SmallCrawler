# SmallCrawler

动态代理爬虫工具 — 输入 URL + 提取规则，输出结构化数据。支持 FastAPI Web 服务和 CLI 命令行双模式。

## 快速开始

```bash
# 安装依赖
pip install -r requirements.txt

# CLI 模式
python main.py config.yaml

# Web API 模式
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
# 然后访问 http://localhost:8000/docs 查看 Swagger 文档
```

## 核心能力

- **多值提取**：同一页面用多条 CSS/XPath 规则提取多个字段，通过 `group_key` 按行对齐
- **动态代理**：自动从公开源获取免费代理，分批并发验证，按延迟排序，代理耗尽自动降级直连
- **登录态支持**：三种方式 — 粘贴 Cookie 字符串、Cookie 字典、自动登录（含 JSON token 提取）
- **数据转换**：8 种内置转换（正则、数字清洗、日期格式化、前后缀拼接、乘系数等）
- **双模式**：CLI 工具 `python main.py config.yaml` + Web API `POST /api/crawl`

## 配置结构

```yaml
name: "任务名称"            # 可选，日志标识
url: "https://目标网址"      # 必填

session:                   # 可选，登录态配置
  # ... 见下方登录态章节

proxy:                     # 可选，免费代理
  enabled: false
  max_proxies: 10
  validate_timeout: 3

crawler:                   # 可选，爬虫引擎参数
  concurrency: 1           # 并发数
  delay_min: 1.0           # 请求前最小延迟（秒）
  delay_max: 3.0           # 请求前最大延迟（秒），实际在 [min, max] 随机
  max_retries: 3           # 失败重试次数
  timeout: 30              # 请求超时（秒）
  follow_redirects: true   # 是否跟踪 HTTP 重定向

rules:                     # 必填，提取规则列表
  - name: "字段名"
    selector: "CSS或XPath表达式"
    selector_type: "css"   # css 或 xpath
    attribute: "text"      # text | html | HTML属性名
    is_list: false         # 是否提取所有匹配项
    group_key: null        # 行对齐分组键
    transform: "none"      # 转换类型
    transform_config: {}   # 转换参数
    required: true         # 必填字段为空时丢弃该行

output:                    # 可选，输出配置
  format: "json"           # json | csv | table
  file: ""                 # 空=stdout，填路径=写入文件
```

## 提取规则（rules）

每条规则从页面提取一个字段。

| 参数 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `name` | string | 必填 | 输出字段名 |
| `selector` | string | 必填 | CSS 选择器或 XPath 表达式 |
| `selector_type` | string | `css` | `css` 或 `xpath` |
| `attribute` | string | `text` | `text`=内部文本，`html`=内部HTML，其他值=HTML属性名（如 `href`、`src`、`data-id`） |
| `is_list` | bool | false | `true` 时提取所有匹配元素，配合 `group_key` 做表格多行提取 |
| `group_key` | string | null | 行对齐分组键。相同 key 的规则按索引逐行对齐；null 表示独立字段（合并到每行） |
| `transform` | string | `none` | 数据转换类型，见下方转换章节 |
| `transform_config` | object | null | 转换参数 |
| `required` | bool | true | 必填字段为空时丢弃整行 |

## 数据转换（transform）

对提取到的原始值做加工处理，共 8 种。

### 1. none — 原样返回

```yaml
transform: "none"
```
无需 `transform_config`。提取什么就输出什么。

### 2. regex — 正则提取

```yaml
transform: "regex"
transform_config:
  pattern: "\\d+\\.\\d+"    # 正则表达式
  group: 0                   # 捕获组编号，默认 0
```
从原始值中匹配并提取指定部分。示例：`"价格: 12.50元"` + `pattern: "\\d+\\.\\d+"` → `"12.50"`

### 3. number_parse — 数字清洗

```yaml
transform: "number_parse"
```
无需 `transform_config`。去除所有非数字字符（货币符号、千分位逗号等）后转为浮点数。示例：`"¥1,234.56"` → `1234.56`

### 4. date_parse — 日期格式化

```yaml
transform: "date_parse"
transform_config:
  format: "%Y/%m/%d"         # strptime 格式
```
按指定格式解析日期，统一输出 `yyyy-MM-dd`。示例：`"2026/04/29"` + `format: "%Y/%m/%d"` → `"2026-04-29"`

### 5. static_value — 固定值

```yaml
transform: "static_value"
transform_config:
  value: "元/吨"
```
忽略提取的原始值，直接使用 `value`。适用于单位、数据来源等固定字段。

### 6. prefix — 加前缀

```yaml
transform: "prefix"
transform_config:
  value: "https://example.com"
```
在原始值前面拼接文本。示例：`"/page/1"` → `"https://example.com/page/1"`

### 7. suffix — 加后缀

```yaml
transform: "suffix"
transform_config:
  value: "元"
```
在原始值后面拼接文本。示例：`"12.5"` → `"12.5元"`

### 8. multiply — 乘系数

```yaml
transform: "multiply"
transform_config:
  factor: 0.001
```
先执行 `number_parse`，再乘以系数。适用于单位换算。示例：`"68,500"` + `factor: 0.001` → `68.5`

## group_key 行对齐机制

当页面上有列表/表格，需要从每一行提取多个字段时使用。

**页面结构：**
```html
<div class="item"><h2>螺丝钉</h2><span class="price">12.50</span></div>
<div class="item"><h2>螺母</h2>  <span class="price">8.80</span></div>
<span class="currency">CNY</span>
```

**配置：**
```yaml
rules:
  - name: "product"
    selector: ".item h2"
    is_list: true
    group_key: "row"

  - name: "price"
    selector: ".item .price"
    is_list: true
    group_key: "row"

  - name: "currency"
    selector: ".currency"
    is_list: false
    group_key: null        # 独立字段，合并到每一行
```

**提取过程：**
```
规则 product  → ["螺丝钉", "螺母"]
规则 price    → ["12.50", "8.80"]
规则 currency → ["CNY"]
```

**对齐输出：**
```json
[
  {"product": "螺丝钉", "price": "12.50", "currency": "CNY"},
  {"product": "螺母",   "price": "8.80",  "currency": "CNY"}
]
```

**规则：**
- `group_key` 相同的规则 → 按索引 0,1,2... 逐行对齐
- `group_key` 为 null 的规则 → 独立字段，合并到每一行
- `required: true` 的字段缺失 → 丢弃整行
- 取所有分组中 values 最长的长度为总行数

## 登录态（session）

支持三种方式，按需选一种。不需要登录则不配置 `session`。

### 方式一：粘贴 Cookie 字符串

从浏览器 DevTools → Application → Cookies，复制整个 Cookie 字符串。

```yaml
session:
  cookie_string: "sessionid=abc123; csrftoken=xyz789; _ga=GA1.2.456"
```

### 方式二：Cookie 字典

逐条写 Name 和 Value，一一对应。

```yaml
session:
  cookies:
    SMM_auth_token: "eyJhbGciOiJIUzI1NiIs..."
    other_cookie: "value"
```

### 方式三：自动登录

提交登录接口，从 JSON 响应中提取 token，自动转为 Cookie。

```yaml
session:
  login_url: "https://user.example.com/api/login"   # 登录接口地址
  login_method: "POST"                               # POST 或 GET
  login_data:                                        # 登录表单数据
    user_name: "your_phone"                          #   支持 ${ENV_VAR} 引用环境变量
    password: "${MY_PASSWORD}"                       #   避免密码明文写配置
  login_token_path: "data.token"                     # JSON 响应中 token 的路径（点号分隔）
  login_cookie_name: "auth_token"                    # 将 token 设为此名称的 Cookie
  login_selector: ".user-avatar"                     # 可选：登录成功验证元素
  headers:                                           # 可选：自定义请求头
    Authorization: "Bearer xxx"
```

**`login_token_path` 说明：**

假设登录 API 返回：
```json
{"code": 0, "data": {"token": "eyJhbGciOi..."}}
```
配置 `login_token_path: "data.token"` 就会取到 `eyJhbGciOi...`。

## 免费代理（proxy）

```yaml
proxy:
  enabled: true            # 启用代理
  max_proxies: 10          # 代理池大小，取验证通过中最快的 N 个
  validate_timeout: 3      # 单个代理验证超时（秒）
```

**工作流程：** 从多个公开源获取数千候选 → 随机采样 500 个 → 用目标 URL 并发验证 → 按延迟排序取最快的 N 个 → 引擎使用时轮换 → 单个代理失败自动标记移除 → 全部耗尽自动降级为直连。

**注意：** 免费 HTTP 代理通常无法转发 HTTPS 请求。目标为 HTTPS 时，代理大概率失败 → 引擎自动降级为直连。如需可靠的 HTTPS 代理，建议使用付费代理服务。

## 爬虫引擎（crawler）

| 参数 | 默认 | 说明 |
|------|------|------|
| `concurrency` | 1 | 最大并发请求数。单 URL 保持 1 即可 |
| `delay_min` | 1.0 | 请求前最小延迟（秒） |
| `delay_max` | 3.0 | 请求前最大延迟（秒），实际在 [min, max] 区间随机取值 |
| `max_retries` | 3 | 连接失败重试次数（不含首次请求）。每次重试自动切换 UA 和代理 |
| `timeout` | 30 | 单次请求超时（秒） |
| `follow_redirects` | true | 是否跟踪 HTTP 重定向。带 Cookie 遇到重定向循环时可设为 false |

## 完整示例

### 示例 1：公开页面简单提取

```yaml
name: "页面标题提取"
url: "https://httpbin.org/"

rules:
  - name: "title"
    selector: "title"
    attribute: "text"

  - name: "heading"
    selector: "h1"
    required: false

output:
  format: "json"
```

运行：`python main.py config.yaml`

输出：
```json
[{"title": "httpbin.org", "heading": null}]
```

### 示例 2：多字段表格爬取

```yaml
name: "产品价格爬取"
url: "https://example.com/products"

rules:
  - name: "product"
    selector: "h2.name"
    is_list: true
    group_key: "row"

  - name: "price"
    selector: "span.price"
    is_list: true
    group_key: "row"
    transform: "number_parse"

  - name: "unit"
    selector: "span.unit"
    is_list: true
    group_key: "row"

  - name: "data_source"
    selector: ".footer"
    transform: "static_value"
    transform_config:
      value: "example.com"

output:
  format: "table"
```

### 示例 3：自动登录 + Cookie 提取

```yaml
name: "SMM 价格爬取"
url: "https://hq.smm.cn/tungsten/category/201308090022"

session:
  login_url: "https://user.smm.cn/api/usercenter/post_auth"
  login_method: "POST"
  login_data:
    user_name: "your_phone"
    password: "${SMM_PASSWORD}"
  login_token_path: "data.token"
  login_cookie_name: "SMM_auth_token"

crawler:
  follow_redirects: false

rules:
  - name: "material_name"
    selector: "h1.page-title"
    transform: "none"

  - name: "avg_price"
    selector: "span.avg-price"
    transform: "number_parse"

  - name: "price_unit"
    selector: "span.unit-label"
    transform: "none"

  - name: "update_date"
    selector: "span.update-time"
    transform: "date_parse"
    transform_config:
      format: "%Y-%m-%d"

output:
  format: "table"
```

## Web API

启动：`uvicorn main:app --host 0.0.0.0 --port 8000 --reload`

### POST /api/crawl

请求体为上述 YAML 配置的 JSON 格式，Pydantic 自动验证。

```bash
curl -X POST http://localhost:8000/api/crawl \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://httpbin.org/",
    "rules": [{"name": "title", "selector": "title", "attribute": "text"}]
  }'
```

响应：
```json
{
  "success": true,
  "data": [{"title": "httpbin.org"}],
  "stats": {
    "url": "https://httpbin.org/",
    "status_code": 200,
    "duration_ms": 875,
    "items_fetched": 1,
    "rules_count": 1,
    "content_hash": "7c7b091e...",
    "error": null
  },
  "error": null
}
```

- `success`：请求是否成功
- `data`：提取的结构化数据数组
- `stats`：统计信息（状态码、耗时、哈希等）
- Pydantic 验证失败返回 HTTP 422

### GET /health

```json
{"status": "ok"}
```

Swagger 文档：`http://localhost:8000/docs`

## 项目结构

```
SmallCrawler/
├── main.py              FastAPI 应用 + CLI 入口 + 编排 + 输出格式化
├── config.py            Pydantic 配置模型 + YAML 加载器
├── engine.py            aiohttp 异步爬虫引擎（UA 轮换/延迟/重试/代理降级）
├── extractor.py         CSS/XPath HTML 抽取器（parsel 底层 lxml）
├── mapper.py            group_key 行对齐 + 8 种数据转换管道
├── anti_crawl.py        反爬组件（100+ UA 池/随机延迟/指数退避/代理池）
├── session_store.py     Cookie 管理（粘贴/字典/自动登录 JSON token 提取）
├── proxy_fetcher.py     免费代理获取器（多源并发获取 + 分批验证）
├── config.example.yaml  完整配置示例（含所有参数说明）
├── requirements.txt     Python 依赖
└── README.md            本文件
```

## 依赖

- **aiohttp** — 异步 HTTP 客户端
- **parsel + lxml** — CSS / XPath 选择器
- **pydantic** — 配置模型验证
- **pyyaml** — YAML 配置文件解析
- **fastapi + uvicorn** — Web API 服务
- **rich** — 终端表格输出
- **free-proxy** — 免费代理补充获取（可选）

Python >= 3.11
