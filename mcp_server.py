import json
import logging
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

import config

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("flowpilot_mcp")

mcp = MCPServer("flowpilot-control", version="0.1.0")


def _token():
    path = Path(config.CONTROL_TOKEN_FILE)
    if not path.exists():
        raise RuntimeError("控制 token 不存在，请先启动 FlowPilot 服务")
    return path.read_text(encoding="utf-8").strip()


def _request(op, method="GET", params=None, body=None):
    base = "http://127.0.0.1:%d/api/flowpilot" % config.CONTROL_API_PORT
    query = {"op": op}
    query.update(params or {})
    url = base + "?" + urllib.parse.urlencode(query)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Authorization": "Bearer " + _token()}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("error", "")
        except Exception:  # noqa: BLE001
            detail = ""
        raise RuntimeError("控制 API %s: %s" % (exc.code, detail or exc.reason))
    except urllib.error.URLError as exc:
        raise RuntimeError(
            "控制 API 未启动或不可达（127.0.0.1:%d）：%s"
            % (config.CONTROL_API_PORT, exc.reason)
        )
    if not payload.get("ok"):
        raise RuntimeError(payload.get("error") or "控制 API 返回失败")
    return payload.get("data")


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=True),
    description="查看服务健康状态：QQ 连接、待办统计、追踪数量。",
)
def get_health() -> dict:
    return _request("health")


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=True),
    description="列出待办。status 可选 open/done/all，默认 open。",
)
def list_todos(status: str = "open") -> list:
    return _request("todos", params={"status": status})


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False),
    description="新增一条待办。title 必填；deadline 建议绝对 ISO 时间。",
)
def add_todo(title: str, category: str = "其他", deadline: str = "",
             detail: str = "", course: str = "", action: str = "") -> dict:
    body = {"title": title, "category": category}
    for key, value in (("deadline", deadline), ("detail", detail),
                       ("course", course), ("action", action)):
        if value:
            body[key] = value
    return _request("todo_add", method="POST", body=body)


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False),
    description="修改待办字段。只需传要修改的字段。",
)
def update_todo(id: str, title: str = None, deadline: str = None,
                detail: str = None, category: str = None,
                course: str = None, action: str = None) -> dict:
    body = {"id": id}
    for key, value in (("title", title), ("deadline", deadline),
                       ("detail", detail), ("category", category),
                       ("course", course), ("action", action)):
        if value is not None:
            body[key] = value
    return _request("todo_update", method="POST", body=body)


@mcp.tool(
    annotations=ToolAnnotations(destructiveHint=True, readOnlyHint=False),
    description="删除待办（软删除，可从 deleted.json 恢复）。",
)
def delete_todo(id: str) -> dict:
    return _request("todo_delete", method="POST", body={"id": id})


@mcp.tool(
    annotations=ToolAnnotations(idempotentHint=True, readOnlyHint=False),
    description="把待办标记完成。",
)
def mark_done(id: str) -> dict:
    return _request("todo_done", method="POST", body={"id": id})


@mcp.tool(
    annotations=ToolAnnotations(idempotentHint=True, readOnlyHint=False),
    description="把已完成的待办恢复为未完成。",
)
def reopen(id: str) -> dict:
    return _request("todo_reopen", method="POST", body={"id": id})


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=True),
    description="列出当前追踪的会话（微信只读监听范围）。",
)
def list_tracked_chats() -> list:
    return _request("tracked")


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False),
    description="开始追踪一个微信群（按群名、备注或 username）。",
)
def track_chat(query: str) -> dict:
    return _request("track", method="POST", body={"query": query})


@mcp.tool(
    annotations=ToolAnnotations(destructiveHint=True, readOnlyHint=False),
    description="停止追踪一个会话；历史消息、附件和待办保留。",
)
def untrack_chat(query: str) -> dict:
    return _request("untrack", method="POST", body={"query": query})


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=True),
    description="读取最新一次生成的摘要 Markdown。",
)
def get_latest_digest() -> dict:
    return _request("latest_digest")


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=True),
    description="查看未归档附件清单与统计。",
)
def get_attachment_missing() -> dict:
    return _request("missing")


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=True),
    description="读取追踪会话最近消息（hours 默认 24，limit 最大 200）。",
)
def list_recent_messages(chat: str, hours: float = 24, limit: int = 50) -> list:
    return _request("messages", params={
        "chat": chat, "hours": hours, "limit": limit,
    })


if __name__ == "__main__":
    mcp.run(transport="stdio")
