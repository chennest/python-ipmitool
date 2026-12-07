"""直接读取 Exporter `/metrics` 端点的客户端（不依赖 Prometheus）。

**背景**：原先通过 Prometheus HTTP API（``/api/v1/query``）间接读取指标，
需要额外部署和维护 Prometheus 服务，且拿到的是上一次 scrape 的快照（存在
``scrape_interval`` 滞后）。现在改为直接请求各 exporter 暴露的 ``/metrics``
HTTP 地址（标准 Prometheus 文本暴露格式），彻底解除对 Prometheus 的依赖：

- 风扇转速：直连 ``ipmi_exporter``（如 ``http://127.0.0.1:9290/metrics``）
- GPU 温度：直连 ``dcgm-exporter``（如 ``http://127.0.0.1:9400/metrics``）
- CPU 温度：直连 ``node_exporter``（如 ``http://127.0.0.1:9100/metrics``）

只用 Python 标准库实现（``urllib`` + ``re``），不引入第三方依赖。
"""

from __future__ import annotations

import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

_SAMPLE_RE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)"
    r"(?:\{(?P<labels>[^}]*)\})?"
    r"[ \t]+(?P<value>[^\s]+)"
)
_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')


class ExporterError(RuntimeError):
    """Exporter 端点读取失败（网络不通、HTTP 错误等）。"""


@dataclass(frozen=True)
class MetricSample:
    """一条从 exporter `/metrics` 解析出来的指标样本。"""

    name: str
    labels: dict[str, str] = field(default_factory=dict)
    value: float = 0.0


def normalize_metrics_url(url: str) -> str:
    """规范化 exporter 地址。

    同时支持写完整路径 ``http://192.0.2.10:9290/metrics`` 与简写
    ``http://192.0.2.10:9290``（自动补齐 ``/metrics``）。
    """
    cleaned = url.strip()
    if not cleaned:
        return ""
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.path in ("", "/"):
        parsed = parsed._replace(path="/metrics")
    return urllib.parse.urlunsplit(parsed)


def parse_metrics(text: str) -> list[MetricSample]:
    """解析 exporter 暴露的 Prometheus 文本格式指标。忽略注释与无法解析的行。"""
    samples: list[MetricSample] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SAMPLE_RE.match(line)
        if not match:
            continue
        try:
            value = float(match.group("value"))
        except ValueError:
            continue
        # 跳过 NaN / Inf
        if value != value or value in (float("inf"), float("-inf")):
            continue
        labels = dict(_LABEL_RE.findall(match.group("labels") or ""))
        samples.append(MetricSample(name=match.group("name"), labels=labels, value=value))
    return samples


class ExporterClient:
    """直连各 exporter `/metrics` 端点的极简 HTTP 客户端。"""

    def __init__(self, timeout: float = 10.0):
        """
        Args:
            timeout: 单次 HTTP 请求超时（秒）。必须带超时，防止阻塞控制线程。
        """
        self.timeout = timeout

    def fetch(self, url: str) -> list[MetricSample]:
        """拉取并解析指定 exporter 地址的指标列表。

        Raises:
            ExporterError: URL 为空或网络请求失败。
        """
        target = normalize_metrics_url(url)
        if not target:
            raise ExporterError("exporter URL 为空")

        request = urllib.request.Request(
            target, headers={"User-Agent": "python-ipmitool/2.0"}
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                text = response.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, OSError) as exc:
            raise ExporterError(f"无法读取 exporter {target}: {exc}") from exc

        return parse_metrics(text)

    # ------------------------------------------------------------ 风扇转速

    def get_fan_speeds_by_name(self, url: str) -> dict[str, float]:
        """从 ipmi_exporter 读取风扇转速，返回 ``{风扇位名: RPM}``。"""
        samples = self.fetch(url)
        readings: dict[str, float] = {}
        for sample in samples:
            if sample.name != "ipmi_fan_speed_rpm":
                continue
            name = sample.labels.get("name", "")
            if name:
                readings[name] = sample.value

        if not readings:
            logger.warning(
                "ipmi_exporter (%s) 中没有 ipmi_fan_speed_rpm 指标", url
            )
        else:
            logger.debug(
                "从 ipmi_exporter 取到 %d 个风扇位: %s",
                len(readings),
                ", ".join(f"{k}={v:.0f}" for k, v in readings.items()),
            )
        return readings

    def get_fan_speeds(self, url: str) -> list[float]:
        """从 ipmi_exporter 读取风扇转速，返回 RPM 列表。"""
        return list(self.get_fan_speeds_by_name(url).values())

    # ------------------------------------------------------------ GPU 温度

    def get_gpu_temperatures(self, url: str) -> list[float]:
        """从 dcgm-exporter 读取 GPU 温度（°C 列表）。"""
        samples = self.fetch(url)
        temperatures = [
            s.value for s in samples if s.name == "DCGM_FI_DEV_GPU_TEMP"
        ]
        if not temperatures:
            logger.warning(
                "dcgm-exporter (%s) 中没有 DCGM_FI_DEV_GPU_TEMP 指标", url
            )
        return temperatures

    # ------------------------------------------------------------ CPU 温度

    def get_cpu_temperatures(self, url: str, label: str = "Tctl") -> list[float]:
        """从 node_exporter 读取 CPU 核心温度（°C 列表）。

        通过 ``node_hwmon_sensor_label`` 做语义关联（默认 ``label="Tctl"``），
        不硬编码 PCI 路径形式的 ``chip`` 名。
        """
        samples = self.fetch(url)
        values: dict[tuple[str, str], float] = {}
        matched_keys: set[tuple[str, str]] = set()

        for sample in samples:
            chip = sample.labels.get("chip", "")
            sensor = sample.labels.get("sensor", "")
            if not chip or not sensor:
                continue
            key = (chip, sensor)
            if sample.name == "node_hwmon_temp_celsius":
                values[key] = sample.value
            elif (
                sample.name == "node_hwmon_sensor_label"
                and sample.labels.get("label") == label
            ):
                matched_keys.add(key)

        temperatures = [values[k] for k in sorted(matched_keys) if k in values]
        if not temperatures:
            logger.warning(
                "node_exporter (%s) 中没有匹配 label=%r 的 hwmon 温度 —— "
                "确认已开启 --collector.hwmon",
                url,
                label,
            )
        return temperatures
