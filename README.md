# quota-monitor

本地 LLM 额度监控面板：聚合查询国内大模型服务的余额 / 额度，本地 HTML 面板展示，定时快照与阈值告警。

## 用法

- `python monitor.py` 启动，浏览器打开面板（默认端口见 `config.json`）
- `start.bat` 一键启动；`launch.vbs` 无窗口启动
- `config.json` 含 API Key，**不入库**（自行按 [SPEC.md](SPEC.md) 配置）；用量历史写入 `data/history.jsonl`

## 技术

Python 3.10+，仅标准库（`http.server` / `urllib` / `hmac`）；前端 `panel.html` 单文件原生 JS + CSS，无 CDN，离线可用。详细规格见 [SPEC.md](SPEC.md)。
