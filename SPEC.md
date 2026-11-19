# quota-monitor 规格文档（SPEC）

LLM 额度监控器：本地 HTML 面板，聚合查询国内大模型服务的余额/额度。
**所有 provider 接口均已由用户实测验证，按本文档精确实现，不要发明接口。**

## 1. 约束

- Python 3.10+，**仅标准库**（http.server / urllib.request / hmac / hashlib / json / threading / datetime / ssl）。禁止 pip 依赖。
- 前端 `panel.html` 单文件，原生 JS + CSS，**禁止 CDN / 外部资源**（离线可用）。
- 平台：Windows（git-bash 环境）。文件编码 UTF-8（Python 源文件含中文注释没问题）。
- 运行目录：项目根（`C:/Users/CJM/quota-monitor`），`config.json`、`data/` 都在根目录下。
- 网络访问国内站点，直连（不做代理处理，urllib 默认行为即可）。

## 2. 文件结构

```
quota-monitor/
  monitor.py        # 单文件后端（含静态文件 serve）
  panel.html        # 前端面板
  config.json       # 配置 + keys（已由用户生成，不要改动）
  data/history.jsonl  # 历史快照（运行期追加）
  SPEC.md           # 本文档
```

## 3. config.json schema（已存在，只读）

```json
{
  "port": 8866,
  "refresh_seconds": 60,
  "snapshot_interval_minutes": 30,
  "thresholds": {"warn": 10, "danger": 2},
  "providers": {
    "deepseek":   {"enabled": true, "api_key": "sk-..."},
    "moonshot":   {"enabled": true, "api_key": "sk-...", "base_url": "https://api.moonshot.cn/v1"},
    "zhipu":      {"enabled": true, "api_key": "..."},
    "dashscope":  {"enabled": true, "api_key": "sk-...", "ak": "", "sk": ""},
    "volcengine": {"enabled": true, "ark_key": "ark-...", "ak": "", "sk": ""}
  }
}
```

- `ak`/`sk` 为空字符串 = 该 provider 走"无 AK/SK"降级模式。
- 单 provider 失败不得影响其他 provider（并行查询 + 独立 try/except）。

## 4. Provider 适配器精确规格

通用：请求头 `User-Agent: quota-monitor/1.0`，`Authorization: Bearer <key>`，超时 12s。
统一返回结构（后端 `/api/status` 中每个 provider）：

```json
{
  "id": "deepseek",
  "name": "DeepSeek",
  "status": "ok | warn | danger | needs_aksk | error",
  "balance": 32.99,            // 主余额数字（人民币），无则为 null
  "currency": "CNY",
  "detail": { ... },           // 各家特有字段（见下）
  "message": "",               // error/needs_aksk 时的说明
  "updated_at": "2026-11-19T12:00:00"
}
```

status 判定（balance 非 null 时）：`balance <= thresholds.danger` → danger；`<= thresholds.warn` → warn；否则 ok。

### 4.1 DeepSeek（实测通过 ✅）

- `GET https://api.deepseek.com/user/balance`
- 实测响应：
  `{"is_available":true,"balance_infos":[{"currency":"CNY","total_balance":"32.99","granted_balance":"0.00","topped_up_balance":"32.99"}]}`
- 解析：取 `balance_infos[0]`（按 currency=CNY 优先）；balance=float(total_balance)；detail={granted_balance, topped_up_balance}。
- `is_available:false` 或 balance_infos 为空 → status=error, message="账户不可用"。

### 4.2 Moonshot / Kimi（实测通过 ✅）

- `GET {base_url}/users/me/balance`，base_url 来自 config（默认 `https://api.moonshot.cn/v1`）。
- 实测响应：
  `{"code":0,"data":{"available_balance":14.429379,"voucher_balance":0,"cash_balance":14.429379},"scode":"0x0","status":true}`
- 解析：balance=float(data.available_balance)；detail={cash_balance, voucher_balance}。
- `code != 0` → error。

### 4.3 智谱 GLM（实测通过 ✅）

- 账号报表：`GET https://open.bigmodel.cn/api/biz/account/query-customer-account-report`
- 实测响应：
  `{"code":200,"msg":"操作成功","data":{"balance":0E-9,"availableBalance":0E-9,"totalSpendAmount":0E-9,"todaySpendAmount":null,"frozenBalance":0E-9,"creditStatus":"NOT_OPEN","giveAmount":0.0,...},"success":true}`
- 解析：balance=float(data.availableBalance)；detail={cash_balance: data.balance, total_spend: data.totalSpendAmount, today_spend: data.todaySpendAmount, credit_status: data.creditStatus}。
- `success != true` → error，message=msg。
- 智谱按量账户现金余额可为 0，这是正常态（非 error）。

### 4.4 千问 DashScope（混合模式）

**有 ak/sk 时**（查真实余额，阿里云 BSS OpenAPI，HMAC-SHA1 RPC 签名）：
- `GET https://business.aliyuncs.com/?Action=QueryAccountBalance&Format=JSON&Version=2017-12-14&AccessKeyId={ak}&SignatureMethod=HMAC-SHA1&SignatureNonce={uuid}&SignatureVersion=1.0&Timestamp={UTC ISO8601}&Signature={sig}`
- 签名算法（见 §5.1）。
- 返回 `{"Data":{"AvailableAmount":"123.45","Currency":"CNY",...},"Code":"200","Message":"Success"}`。
- 解析：balance=float(Data.AvailableAmount)。Code!=200 → error。
- **注意**：此分支本次未实测（用户尚未提供 AK/SK），实现以算法为准，验收时再验证。

**无 ak/sk 时**（降级，实测通过 ✅）：
- `GET https://dashscope.aliyuncs.com/api/v1/quotas`
- 200 且 body 含 `"success":true` → 该 API Key 有效。返回 status="needs_aksk"，balance=null，
  message="API Key 有效。配置阿里云只读 AK/SK 后可查现金余额"，
  detail={key_valid: true, models_visible: output.total 的数值}。
- 401 → status=error, message="API Key 无效或已过期"。

### 4.5 火山方舟（混合模式）

**有 ak/sk 时**（查账户余额，火山费用中心 OpenAPI，v4 HMAC-SHA256 签名）：
- `POST https://billing.volcengineapi.com/?Action=QueryBalanceAcct&Version=2022-01-01`（body 为空）
- 签名算法（见 §5.2）。Header：`Content-Type: application/x-www-form-urlencoded`，`X-Date`，`X-Content-Sha256`（空 body 的 sha256），`Authorization: HMAC-SHA256 Credential=...`。
- 返回 `{"Result":{"AvailableBalance":"77.01","CashBalance":"83.01","ArrearsBalance":"1.01","FreezeAmount":"5.01","CreditLimit":"0.01",...},"ResponseMetadata":{...}}`。
- 解析：balance=float(Result.AvailableBalance)；detail={cash_balance: CashBalance, arrears: ArrearsBalance, frozen: FreezeAmount, credit_limit: CreditLimit}。
- 失败（ResponseMetadata.Error 或 InvalidCredential 字样）→ error。
- **注意**：此分支本次未实测（用户尚未提供 AK/SK），实现以算法为准，验收时再验证。

**无 ak/sk 时**（降级）：
- 直接返回 status="needs_aksk"，balance=null，
  message="AIRI 正在使用该 Ark Key。配置火山 IAM 只读 AK/SK 后可查账户余额"，
  detail={ark_key_present: bool(config 里有 ark_key), doubao_endpoint: 环境变量 DOUBAO_MODEL 的值或 null}。
- 不要调用任何网络接口（方舟 usage 路由不存在，实测 404）。

### 4.6 通用错误语义

- HTTP 401/403 → "Key 无效或已过期"
- 超时/连接失败 → "网络错误：<原因>"
- 解析失败（结构不符）→ "响应解析失败"
- 所有错误 message 必须带上 provider 可读名。

## 5. 签名算法参考实现

### 5.1 阿里云 BSS RPC 签名（HMAC-SHA1）

```python
import base64, hashlib, hmac, uuid, datetime, urllib.parse

def percent_encode(s):
    # RFC3986：保留 A-Za-z0-9-_.~，其余 %XX 大写
    return urllib.parse.quote(str(s), safe='-_.~')

def aliyun_bss_query_balance(ak, sk):
    params = {
        'Action': 'QueryAccountBalance',
        'Format': 'JSON',
        'Version': '2017-12-14',
        'AccessKeyId': ak,
        'SignatureMethod': 'HMAC-SHA1',
        'SignatureNonce': str(uuid.uuid4()),
        'SignatureVersion': '1.0',
        'Timestamp': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
    canonical = '&'.join(f'{percent_encode(k)}={percent_encode(params[k])}'
                         for k in sorted(params))
    string_to_sign = 'GET&%2F&' + percent_encode(canonical)
    sig = base64.b64encode(hmac.new((sk + '&').encode(), string_to_sign.encode(), hashlib.sha1).digest())
    params['Signature'] = sig.decode()
    qs = urllib.parse.urlencode(params)  # 或手拼
    return f'https://business.aliyuncs.com/?{qs}'
```

### 5.2 火山引擎 v4 签名（HMAC-SHA256，billing 服务）

```python
import base64, hashlib, hmac, datetime

def _sha256_hex(b): return hashlib.sha256(b).hexdigest()

def volc_query_balance(ak, sk):
    host = 'billing.volcengineapi.com'
    method = 'POST'
    path = '/'
    query = 'Action=QueryBalanceAcct&Version=2022-01-01'
    now = datetime.datetime.now(datetime.timezone.utc)
    xdate = now.strftime('%Y%m%dT%H%M%SZ')       # X-Date，注意是 basic 格式
    datestamp = now.strftime('%Y%m%d')           # 派生密钥用
    body = ''
    content_sha256 = _sha256_hex(body.encode())
    region, service = 'cn-north-1', 'billing'

    canonical_headers = (f'content-type:application/x-www-form-urlencoded\n'
                         f'host:{host}\n'
                         f'x-content-sha256:{content_sha256}\n'
                         f'x-date:{xdate}\n')
    signed_headers = 'content-type;host;x-content-sha256;x-date'
    canonical_request = '\n'.join([method, path, query, canonical_headers, signed_headers, content_sha256])
    scope = f'{datestamp}/{region}/{service}/request'
    string_to_sign = '\n'.join(['HMAC-SHA256', xdate, scope, _sha256_hex(canonical_request.encode())])

    k_date = hmac.new(sk.encode(), datestamp.encode(), hashlib.sha256).digest()
    k_region = hmac.new(k_date, region.encode(), hashlib.sha256).digest()
    k_service = hmac.new(k_region, service.encode(), hashlib.sha256).digest()
    k_signing = hmac.new(k_service, b'request', hashlib.sha256).digest()
    signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()

    auth = (f'HMAC-SHA256 Credential={ak}/{scope}, '
            f'SignedHeaders={signed_headers}, Signature={signature}')
    headers = {'Authorization': auth, 'X-Date': xdate,
               'X-Content-Sha256': content_sha256,
               'Content-Type': 'application/x-www-form-urlencoded'}
    url = f'https://{host}/?{query}'
    # POST url，data=b''，headers
```

## 6. 后端设计

### 6.1 HTTP 服务

- `http.server.ThreadingHTTPServer`，绑定 `127.0.0.1:{config.port}`（只监听本机）。
- 路由：
  - `GET /api/status` → 全部 provider 状态（§4 结构）。并行查询（threading），
    内存缓存 TTL 300s（手动加 `?force=1` 跳过缓存）。
  - `GET /api/history?days=30` → 读取 data/history.jsonl 最近 N 天快照，返回
    `{"points": [{"ts": "...", "deepseek": 32.99, ...}, ...]}`（按时间升序）。
  - `GET /` 及其他静态 → panel.html（Content-Type: text/html; charset=utf-8）。
  - 404 其余。
- 启动时打印监听地址。Ctrl+C 优雅退出。

### 6.2 历史快照

- 后台线程：服务启动时立即查一次 + 每 `snapshot_interval_minutes` 分钟查一次，
  把成功/失败状态都追加到 `data/history.jsonl`（一行一个 JSON：
  `{"ts": "ISO8601", "providers": {"deepseek": {"balance": 32.99, "status": "ok"}, ...}}`）。
- 只保留最近 90 天（启动时裁剪）。
- history.jsonl 不存在或损坏 → 返回空列表，不崩溃。
- 注意：/api/status 的手动查询不写 history（只有定时快照写），避免污染趋势。

### 6.3 其他

- 日志：`[时间] provider=deepseek status=ok balance=32.99` 一行一条，stdout。
- 任何 provider 抛异常都不能让整个 /api/status 失败。

## 7. 前端面板规格（panel.html）

- 深色主题，现代简洁（类似 GitHub dark）。中文 UI。
- 布局：
  - 顶栏：标题「LLM 额度监控」+ 总余额（各家 balance 求和，忽略 null/needs_aksk）
    + 最后刷新时间 + 手动刷新按钮。
  - 卡片区：每家一张卡片（CSS grid，窄屏自动降列）。
  - 卡片内容：服务名 + 状态徽标；余额大字（¥，两位小数）；detail 小字段
    （按 provider 不同显示：DeepSeek→充值/赠送，Moonshot→现金/代金券，
    智谱→累计花费/今日花费，DashScope/火山→message）；updated_at。
  - 状态配色：ok 绿、warn 琥珀、danger 红（卡片红边 + 余额抖动动画可选）、
    needs_aksk 蓝灰、error 灰 + 红字。
  - 趋势区：canvas 折线图（手写绘制，无库），X=时间，Y=余额，每家一条彩色线
    + 图例；余额 null 的点断线。图表下方标注"数据每 N 分钟快照一次"。
- 行为：页面加载即 fetch /api/status + /api/history；`setInterval` 每
  `refresh_seconds`（从 /api/status 响应带回或写死 60）刷新。
- danger 时触发浏览器 Notification（首次页面交互后请求权限，被拒绝则静默降级）。
- 所有 fetch 失败 → 顶栏显示"后端未连接"，保持页面可交互。
- 不要引入任何外部字体/图标库；图标用 Unicode（💰⚠️❌ 等）或纯 CSS。

## 8. 验收标准（由用户执行，实现者不要自己跑网络验证）

1. `python monitor.py`（任意 Python 3.10+，如 `E:/py项目/python.exe`）可启动，
   无 import 报错。
2. `curl http://127.0.0.1:8866/api/status` 返回 JSON，含 5 个 provider：
   - deepseek/moonshot/zhipu → 真实余额 + ok/warn/danger
   - dashscope → needs_aksk（key_valid: true）
   - volcengine → needs_aksk
3. 浏览器打开 http://127.0.0.1:8866 显示完整面板。
4. 等待下一次快照后 data/history.jsonl 有记录。
5. Python 语法/静态检查零错误。

## 9. 执行要求（给编码 agent）

- 工作目录是 git repo，只写本文档要求的 2 个文件（monitor.py、panel.html），
  不改 config.json、不动 data/。
- **禁止网络验证**（沙箱无网络）：实现 + 静态检查（py_compile / node --check 或手工审）
  即可，真实验证由用户完成。
- 完成后提交 git（commit message: `feat: quota-monitor 后端+前端初版`）。
- 如 SPEC 有矛盾或缺失，宁可停下来标注，不要自行发明。
