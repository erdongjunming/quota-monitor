"""Local LLM quota monitor backend.

The server deliberately uses only Python's standard library.  Provider
requests are isolated from one another so a failure at one service cannot
prevent the other balances from being displayed.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
PANEL_PATH = ROOT / "panel.html"
HISTORY_PATH = ROOT / "data" / "history.jsonl"
REQUEST_TIMEOUT = 12
CACHE_TTL = 300

PROVIDER_ORDER = ("deepseek", "moonshot", "zhipu", "dashscope", "volcengine")
PROVIDER_NAMES = {
    "deepseek": "DeepSeek",
    "moonshot": "Moonshot",
    "zhipu": "智谱 GLM",
    "dashscope": "千问 DashScope",
    "volcengine": "火山方舟",
}


class ProviderRequestError(Exception):
    """Base class for errors that can be translated into a provider status."""


class ProviderHTTPError(ProviderRequestError):
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"HTTP {status_code}")


class ProviderNetworkError(ProviderRequestError):
    pass


class ProviderParseError(ProviderRequestError):
    pass


class ProviderResponseError(ProviderRequestError):
    pass


def _load_config() -> dict:
    with CONFIG_PATH.open("r", encoding="utf-8") as handle:
        config = json.load(handle)
    if not isinstance(config, dict):
        raise ValueError("config.json 必须是 JSON 对象")
    return config


CONFIG = _load_config()
THRESHOLDS = CONFIG.get("thresholds") or {}
WARN_THRESHOLD = float(THRESHOLDS.get("warn", 10))
DANGER_THRESHOLD = float(THRESHOLDS.get("danger", 2))
REFRESH_SECONDS = max(1, int(CONFIG.get("refresh_seconds", 60)))
SNAPSHOT_INTERVAL_MINUTES = max(1, int(CONFIG.get("snapshot_interval_minutes", 30)))
HISTORY_DAYS = max(1, int(CONFIG.get("history_days", 90)))

_cache_lock = threading.Lock()
_cache_at = 0.0
_cache_data: dict | None = None
_history_lock = threading.Lock()


def _iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: object) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _provider_result(
    provider_id: str,
    status: str,
    balance: float | None = None,
    detail: dict | None = None,
    message: str = "",
) -> dict:
    return {
        "id": provider_id,
        "name": PROVIDER_NAMES[provider_id],
        "status": status,
        "balance": balance,
        "currency": "CNY",
        "detail": detail or {},
        "message": message,
        "updated_at": _iso_now(),
    }


def _classify_balance(balance: float) -> str:
    if balance <= DANGER_THRESHOLD:
        return "danger"
    if balance <= WARN_THRESHOLD:
        return "warn"
    return "ok"


def _as_number(value: object) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ProviderParseError("响应解析失败") from exc
    if not math.isfinite(number):
        raise ProviderParseError("响应解析失败")
    return number


def _request_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
) -> object:
    request_headers = {"User-Agent": "quota-monitor/1.0"}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise ProviderHTTPError(exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ProviderNetworkError(str(reason)) from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderParseError("响应解析失败") from exc


def _bearer_headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def _error_result(provider_id: str, error: Exception) -> dict:
    name = PROVIDER_NAMES[provider_id]
    if isinstance(error, ProviderHTTPError) and error.status_code in (401, 403):
        message = f"{name}：Key 无效或已过期"
    elif isinstance(error, ProviderNetworkError):
        message = f"{name}：网络错误：{error}"
    elif isinstance(error, ProviderParseError):
        message = f"{name}：响应解析失败"
    elif isinstance(error, ProviderResponseError):
        message = f"{name}：{error}"
    else:
        message = f"{name}：{error or '未知错误'}"
    return _provider_result(provider_id, "error", message=message)


def _provider_settings(provider_id: str) -> dict:
    settings = CONFIG.get("providers") or {}
    value = settings.get(provider_id) or {}
    return value if isinstance(value, dict) else {}


def _is_enabled(provider_id: str) -> bool:
    return bool(_provider_settings(provider_id).get("enabled", True))


def _disabled_result(provider_id: str) -> dict:
    name = PROVIDER_NAMES[provider_id]
    return _provider_result(provider_id, "error", message=f"{name}：服务未启用")


def _query_deepseek() -> dict:
    provider_id = "deepseek"
    settings = _provider_settings(provider_id)
    api_key = str(settings.get("api_key", ""))
    payload = _request_json(
        "https://api.deepseek.com/user/balance",
        headers=_bearer_headers(api_key),
    )
    if not isinstance(payload, dict) or payload.get("is_available") is not True:
        return _provider_result(provider_id, "error", message="DeepSeek：账户不可用")
    infos = payload.get("balance_infos")
    if not isinstance(infos, list) or not infos:
        return _provider_result(provider_id, "error", message="DeepSeek：账户不可用")
    selected = next(
        (item for item in infos if isinstance(item, dict) and item.get("currency") == "CNY"),
        infos[0],
    )
    if not isinstance(selected, dict):
        raise ProviderParseError("响应解析失败")
    balance = _as_number(selected.get("total_balance"))
    detail = {
        "granted_balance": _as_number(selected.get("granted_balance")),
        "topped_up_balance": _as_number(selected.get("topped_up_balance")),
    }
    return _provider_result(provider_id, _classify_balance(balance), balance, detail)


def _query_moonshot() -> dict:
    provider_id = "moonshot"
    settings = _provider_settings(provider_id)
    base_url = str(settings.get("base_url") or "https://api.moonshot.cn/v1").rstrip("/")
    payload = _request_json(
        f"{base_url}/users/me/balance",
        headers=_bearer_headers(str(settings.get("api_key", ""))),
    )
    if not isinstance(payload, dict):
        raise ProviderParseError("响应解析失败")
    if payload.get("code") != 0:
        message = payload.get("message") or payload.get("msg") or "响应返回错误"
        raise ProviderResponseError(str(message))
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ProviderParseError("响应解析失败")
    balance = _as_number(data.get("available_balance"))
    detail = {
        "cash_balance": _as_number(data.get("cash_balance")),
        "voucher_balance": _as_number(data.get("voucher_balance")),
    }
    return _provider_result(provider_id, _classify_balance(balance), balance, detail)


def _query_zhipu() -> dict:
    provider_id = "zhipu"
    settings = _provider_settings(provider_id)
    payload = _request_json(
        "https://open.bigmodel.cn/api/biz/account/query-customer-account-report",
        headers=_bearer_headers(str(settings.get("api_key", ""))),
    )
    if not isinstance(payload, dict):
        raise ProviderParseError("响应解析失败")
    if payload.get("success") is not True:
        message = payload.get("msg") or "响应返回错误"
        raise ProviderResponseError(str(message))
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ProviderParseError("响应解析失败")
    balance = _as_number(data.get("availableBalance"))
    detail = {
        "cash_balance": _as_number(data.get("balance")),
        "total_spend": _as_number(data.get("totalSpendAmount")),
        "today_spend": None if data.get("todaySpendAmount") is None else _as_number(data.get("todaySpendAmount")),
        "credit_status": data.get("creditStatus"),
    }
    return _provider_result(provider_id, _classify_balance(balance), balance, detail)


def _percent_encode(value: object) -> str:
    return urllib.parse.quote(str(value), safe="-_.~")


def _aliyun_bss_url(ak: str, sk: str) -> str:
    params = {
        "Action": "QueryAccountBalance",
        "Format": "JSON",
        "Version": "2017-12-14",
        "AccessKeyId": ak,
        "SignatureMethod": "HMAC-SHA1",
        "SignatureNonce": str(uuid.uuid4()),
        "SignatureVersion": "1.0",
        "Timestamp": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    canonical = "&".join(
        f"{_percent_encode(key)}={_percent_encode(params[key])}" for key in sorted(params)
    )
    string_to_sign = "GET&%2F&" + _percent_encode(canonical)
    signature = base64.b64encode(
        hmac.new((sk + "&").encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")
    params["Signature"] = signature
    return "https://business.aliyuncs.com/?" + urllib.parse.urlencode(params)


def _query_dashscope_with_aksk(settings: dict) -> dict:
    provider_id = "dashscope"
    payload = _request_json(_aliyun_bss_url(str(settings["ak"]), str(settings["sk"])))
    if not isinstance(payload, dict):
        raise ProviderParseError("响应解析失败")
    if str(payload.get("Code")) != "200":
        raise ProviderResponseError(str(payload.get("Message") or "响应返回错误"))
    data = payload.get("Data")
    if not isinstance(data, dict):
        raise ProviderParseError("响应解析失败")
    balance = _as_number(data.get("AvailableAmount"))
    return _provider_result(provider_id, _classify_balance(balance), balance)


def _query_dashscope_without_aksk(settings: dict) -> dict:
    provider_id = "dashscope"
    payload = _request_json(
        "https://dashscope.aliyuncs.com/api/v1/quotas",
        headers=_bearer_headers(str(settings.get("api_key", ""))),
    )
    if not isinstance(payload, dict):
        raise ProviderParseError("响应解析失败")
    if payload.get("success") is not True:
        message = payload.get("message") or payload.get("msg") or "API Key 无效或已过期"
        raise ProviderResponseError(str(message))
    output = payload.get("output")
    if not isinstance(output, dict):
        raise ProviderParseError("响应解析失败")
    models_visible = _as_number(output.get("total"))
    return _provider_result(
        provider_id,
        "needs_aksk",
        detail={"key_valid": True, "models_visible": models_visible},
        message="API Key 有效。配置阿里云只读 AK/SK 后可查现金余额",
    )


def _sha256_hex(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _volcengine_request(settings: dict) -> object:
    host = "billing.volcengineapi.com"
    method = "POST"
    path = "/"
    query = "Action=QueryBalanceAcct&Version=2022-01-01"
    now = dt.datetime.now(dt.timezone.utc)
    xdate = now.strftime("%Y%m%dT%H%M%SZ")
    datestamp = now.strftime("%Y%m%d")
    body = b""
    content_sha256 = _sha256_hex(body)
    region, service = "cn-north-1", "billing"
    canonical_headers = (
        f"content-type:application/x-www-form-urlencoded\n"
        f"host:{host}\n"
        f"x-content-sha256:{content_sha256}\n"
        f"x-date:{xdate}\n"
    )
    signed_headers = "content-type;host;x-content-sha256;x-date"
    canonical_request = "\n".join(
        [method, path, query, canonical_headers, signed_headers, content_sha256]
    )
    scope = f"{datestamp}/{region}/{service}/request"
    string_to_sign = "\n".join(
        ["HMAC-SHA256", xdate, scope, _sha256_hex(canonical_request.encode("utf-8"))]
    )
    k_date = hmac.new(str(settings["sk"]).encode("utf-8"), datestamp.encode("utf-8"), hashlib.sha256).digest()
    k_region = hmac.new(k_date, region.encode("utf-8"), hashlib.sha256).digest()
    k_service = hmac.new(k_region, service.encode("utf-8"), hashlib.sha256).digest()
    k_signing = hmac.new(k_service, b"request", hashlib.sha256).digest()
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    authorization = (
        f"HMAC-SHA256 Credential={settings['ak']}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    url = f"https://{host}/?{query}"
    return _request_json(
        url,
        method="POST",
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Date": xdate,
            "X-Content-Sha256": content_sha256,
            "Authorization": authorization,
        },
    )


def _query_volcengine_with_aksk(settings: dict) -> dict:
    provider_id = "volcengine"
    payload = _volcengine_request(settings)
    if not isinstance(payload, dict):
        raise ProviderParseError("响应解析失败")
    serialized = json.dumps(payload, ensure_ascii=False)
    metadata = payload.get("ResponseMetadata")
    if (isinstance(metadata, dict) and metadata.get("Error")) or "InvalidCredential" in serialized:
        error = metadata.get("Error") if isinstance(metadata, dict) else "凭证无效"
        raise ProviderResponseError(str(error))
    result = payload.get("Result")
    if not isinstance(result, dict):
        raise ProviderParseError("响应解析失败")
    balance = _as_number(result.get("AvailableBalance"))
    detail = {
        "cash_balance": _as_number(result.get("CashBalance")),
        "arrears": _as_number(result.get("ArrearsBalance")),
        "frozen": _as_number(result.get("FreezeAmount")),
        "credit_limit": _as_number(result.get("CreditLimit")),
    }
    return _provider_result(provider_id, _classify_balance(balance), balance, detail)


def _query_volcengine_without_aksk(settings: dict) -> dict:
    return _provider_result(
        "volcengine",
        "needs_aksk",
        detail={
            "ark_key_present": bool(settings.get("ark_key")),
            "doubao_endpoint": os.environ.get("DOUBAO_MODEL") or None,
        },
        message="AIRI 正在使用该 Ark Key。配置火山 IAM 只读 AK/SK 后可查账户余额",
    )


def _query_provider(provider_id: str) -> dict:
    if not _is_enabled(provider_id):
        return _disabled_result(provider_id)
    if provider_id == "deepseek":
        return _query_deepseek()
    if provider_id == "moonshot":
        return _query_moonshot()
    if provider_id == "zhipu":
        return _query_zhipu()
    if provider_id == "dashscope":
        settings = _provider_settings(provider_id)
        if settings.get("ak") and settings.get("sk"):
            return _query_dashscope_with_aksk(settings)
        return _query_dashscope_without_aksk(settings)
    if provider_id == "volcengine":
        settings = _provider_settings(provider_id)
        if settings.get("ak") and settings.get("sk"):
            return _query_volcengine_with_aksk(settings)
        return _query_volcengine_without_aksk(settings)
    raise ProviderResponseError("未知 provider")


def _query_all_uncached() -> dict:
    results: dict[str, dict] = {}
    result_lock = threading.Lock()

    def worker(provider_id: str) -> None:
        try:
            result = _query_provider(provider_id)
        except Exception as exc:  # Every provider is deliberately isolated.
            result = _error_result(provider_id, exc)
        with result_lock:
            results[provider_id] = result
        balance = result.get("balance")
        balance_text = "null" if balance is None else f"{balance:.2f}"
        print(
            f"[{result['updated_at']}] provider={provider_id} status={result['status']} balance={balance_text}",
            flush=True,
        )

    threads = [threading.Thread(target=worker, args=(provider_id,), daemon=True) for provider_id in PROVIDER_ORDER]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    ordered = {provider_id: results[provider_id] for provider_id in PROVIDER_ORDER}
    return {
        "providers": ordered,
        "refresh_seconds": REFRESH_SECONDS,
        "snapshot_interval_minutes": SNAPSHOT_INTERVAL_MINUTES,
        "updated_at": _iso_now(),
    }


def query_all(force: bool = False) -> dict:
    global _cache_at, _cache_data
    now = dt.datetime.now().timestamp()
    with _cache_lock:
        if not force and _cache_data is not None and now - _cache_at < CACHE_TTL:
            return json.loads(json.dumps(_cache_data, ensure_ascii=False))
    fresh = _query_all_uncached()
    with _cache_lock:
        _cache_at = dt.datetime.now().timestamp()
        _cache_data = fresh
        return json.loads(json.dumps(fresh, ensure_ascii=False))


def _read_history_records() -> list[dict]:
    if not HISTORY_PATH.exists():
        return []
    try:
        with HISTORY_PATH.open("r", encoding="utf-8") as handle:
            records = []
            for line in handle:
                if not line.strip():
                    continue
                record = json.loads(line)
                if not isinstance(record, dict) or _parse_timestamp(record.get("ts")) is None:
                    return []
                if not isinstance(record.get("providers"), dict):
                    return []
                records.append(record)
            return records
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []


def _trim_history() -> None:
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=HISTORY_DAYS)
    with _history_lock:
        records = _read_history_records()
        kept = [record for record in records if _parse_timestamp(record.get("ts")) and _parse_timestamp(record["ts"]) >= cutoff]
        try:
            HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
            with HISTORY_PATH.open("w", encoding="utf-8", newline="\n") as handle:
                for record in kept:
                    handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError:
            pass


def _append_snapshot(status_data: dict) -> None:
    providers = status_data.get("providers") if isinstance(status_data, dict) else {}
    snapshot = {
        "ts": _iso_now(),
        "providers": {
            provider_id: {
                "balance": result.get("balance"),
                "status": result.get("status"),
            }
            for provider_id, result in (providers or {}).items()
            if isinstance(result, dict)
        },
    }
    with _history_lock:
        try:
            HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
            with HISTORY_PATH.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError:
            return
    _trim_history()


def _history_points(days: int) -> list[dict]:
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    points = []
    for record in _read_history_records():
        timestamp = _parse_timestamp(record.get("ts"))
        if timestamp is None or timestamp < cutoff:
            continue
        providers = record.get("providers") or {}
        point = {"ts": record["ts"]}
        for provider_id in PROVIDER_ORDER:
            entry = providers.get(provider_id)
            value = entry.get("balance") if isinstance(entry, dict) else None
            if value is not None:
                try:
                    value = _as_number(value)
                except ProviderParseError:
                    value = None
            point[provider_id] = value
        points.append(point)
    points.sort(key=lambda point: _parse_timestamp(point["ts"]) or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    return points


def _snapshot_loop(stop_event: threading.Event) -> None:
    _trim_history()
    while not stop_event.is_set():
        try:
            _append_snapshot(query_all(force=True))
        except Exception as exc:
            print(f"[{_iso_now()}] snapshot error={exc}", flush=True)
        stop_event.wait(SNAPSHOT_INTERVAL_MINUTES * 60)


class MonitorHandler(BaseHTTPRequestHandler):
    server_version = "quota-monitor/1.0"

    def _send_json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_panel(self) -> None:
        try:
            body = PANEL_PATH.read_bytes()
        except OSError:
            self._send_json({"error": "panel.html 不可用"}, status=500)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urllib.parse.urlsplit(self.path)
        try:
            if parsed.path == "/api/status":
                query = urllib.parse.parse_qs(parsed.query)
                self._send_json(query_all(force=query.get("force") == ["1"]))
            elif parsed.path == "/api/history":
                query = urllib.parse.parse_qs(parsed.query)
                try:
                    days = int(query.get("days", ["30"])[0])
                except (TypeError, ValueError):
                    days = 30
                days = max(1, min(days, HISTORY_DAYS))
                self._send_json({"points": _history_points(days)})
            elif parsed.path in ("/", "/panel.html"):
                self._send_panel()
            else:
                self._send_json({"error": "Not Found"}, status=404)
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=500)

    def log_message(self, format: str, *args: object) -> None:
        # Provider logs are the useful operational log; avoid duplicate access noise.
        return


def main() -> int:
    port = int(CONFIG.get("port", 8866))
    stop_event = threading.Event()
    snapshot_thread = threading.Thread(target=_snapshot_loop, args=(stop_event,), daemon=True)
    snapshot_thread.start()
    server = ThreadingHTTPServer(("127.0.0.1", port), MonitorHandler)
    print(f"quota-monitor listening on http://127.0.0.1:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止 quota-monitor...", flush=True)
    finally:
        stop_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
