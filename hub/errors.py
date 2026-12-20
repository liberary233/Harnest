"""Keep CLI arguments and raw provider responses out of the shared chat."""
import re


def error_summary(detail: str) -> str:
    # Match the outer timeout first. Its old command line may contain other errors.
    idle_timeout = re.match(r"(?:Command|Gemini ACP) idle timed out after (\d+)s\b", detail)
    if idle_timeout:
        return f"连续无输出超时（{idle_timeout[1]} 秒无新进展）"
    wall_timeout = re.match(r"(?:Command|Gemini ACP) wall-clock timed out after (\d+)s\b", detail)
    if wall_timeout:
        return f"单轮总时长超限（{wall_timeout[1]} 秒）"
    timeout = re.match(r"Command timed out after (\d+)s\b", detail)
    if timeout:
        return f"调用超时（{timeout[1]} 秒）"
    if re.search(r"RESOURCE_EXHAUSTED|Individual quota reached", detail, re.I):
        reset = re.search(r"Resets in ((?:\d+[dhms])+)", detail, re.I)
        return "额度已用尽（429）" + (f"，预计 {reset[1]} 后重置" if reset else "")
    if re.search(r"ECONNRESET|Connection lost mid-response", detail, re.I):
        return "连接中断，请稍后重试"
    if re.match(r"(?:Claude .*? error|Codex failed|agy failed) \(rc=", detail):
        return detail.partition(":")[0][:100]
    return detail.partition("\n")[0][:120]


def system_message(content: str) -> str:
    prefix, marker, detail = content.partition("⚠️ 调用失败：")
    return prefix + marker + error_summary(detail) if marker else content
