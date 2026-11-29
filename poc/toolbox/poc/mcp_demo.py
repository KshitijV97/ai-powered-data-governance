"""Query the catalogue the way an AI assistant would: via OpenMetadata's built-in MCP server.

The same tools are what Claude Desktop / Claude Code / Cursor call when they are
connected to http://localhost:8585/mcp (see README). This script calls them
directly over JSON-RPC so the answers are reproducible and saved as evidence.
"""

from __future__ import annotations

import json

import requests

from poc import config
from poc.om_client import OpenMetadata


# Minimal client for the Model Context Protocol (MCP), a JSON-RPC 2.0 protocol that AI assistants use to call tools.
class MCP:
    def __init__(self, token: str):
        self.url = config.OM_HOST + "/mcp"
        # Headers sent on every request. Accept lists both plain JSON and SSE (server-sent events), which the server may use.
        self.h = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        # Counter used as the JSON-RPC request id, so each request/response pair can be matched.
        self.n = 0
        # MCP starts with an "initialize" handshake. raw=True returns the whole HTTP response so the headers are readable.
        r = self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "borealis-poc", "version": "1.0"},
            },
            raw=True,
        )
        # The server may return an Mcp-Session-Id header. The walrus operator (:=) assigns and tests in one step;
        # if present, the id is echoed on later requests so the server can tie them to this session.
        if sid := r.headers.get("Mcp-Session-Id"):
            self.h["Mcp-Session-Id"] = sid
        # Tell the server the handshake is complete. This is a notification (no "id", no reply expected),
        # and the response is not checked.
        requests.post(
            self.url, headers=self.h, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        )

    def _rpc(self, method: str, params: dict, raw: bool = False):
        # Each call increments the id and POSTs a JSON-RPC envelope: jsonrpc version, id, method name and params.
        self.n += 1
        r = requests.post(
            self.url,
            headers=self.h,
            json={"jsonrpc": "2.0", "id": self.n, "method": method, "params": params},
            timeout=120,  # Some catalogue queries are slow, so allow up to two minutes.
        )
        # Turn HTTP errors (4xx/5xx) into exceptions.
        r.raise_for_status()
        # raw=True returns the response object; otherwise parse the JSON-RPC body.
        return r if raw else self._parse(r)

    @staticmethod
    def _parse(r: requests.Response) -> dict:
        # Some MCP servers reply as Server-Sent Events: lines like "data: {...}".
        # Collect the "data:" lines and parse the last one, which holds the final JSON-RPC result.
        if "text/event-stream" in r.headers.get("Content-Type", ""):
            data = [line[5:].strip() for line in r.text.splitlines() if line.startswith("data:")]
            return json.loads(data[-1])
        # Otherwise the body is plain JSON.
        return r.json()

    def tools(self) -> list[str]:
        # tools/list returns every tool the server offers; keep only their names.
        return [t["name"] for t in self._rpc("tools/list", {})["result"]["tools"]]

    def call(self, name: str, arguments: dict) -> str:
        # tools/call runs one named tool with JSON arguments.
        res = self._rpc("tools/call", {"name": name, "arguments": arguments})
        # JSON-RPC reports failures in an "error" field rather than as HTTP errors.
        if "error" in res:
            return f"ERROR {res['error']}"
        # A successful result is a list of content blocks; join the text parts into one string.
        return "\n".join(c.get("text", "") for c in res["result"].get("content", []))


# Each question is (text, tool name, arguments). Each is tied to a PIPEDA clause (e.g. 4.7 safeguards, 4.9 access).
QUESTIONS = [
    (
        "PIPEDA 4.7 - Which tables hold high-risk identifiers (SIN, card numbers, account numbers)?",
        "search_metadata",
        {
            "query": "*",  # match everything, then narrow with the filter below
            "entityType": "table",
            "size": 20,
            # json.dumps turns the Elasticsearch-style filter dict into a string,
            # keeping only tables tagged PIPEDA.HighRisk.
            "queryFilter": json.dumps(
                {"bool": {"must": [{"term": {"tags.tagFQN": "PIPEDA.HighRisk"}}]}}
            ),
        },
    ),
    (
        "PIPEDA 4.9 - A customer asks where their e-mail address goes. What is downstream of core.customer?",
        "get_entity_lineage",
        {
            "entityType": "table",
            # f-string builds the fully qualified name from the config constant.
            "fqn": f"{config.OLTP_SERVICE}.core_banking.core.customer",
            "upstreamDepth": 0,  # no upstream hops
            "downstreamDepth": 2,  # follow lineage two steps forward
        },
    ),
    (
        "PIPEDA 4.3 - Is the marketing audience compliant with consent? Show its quality status and context.",
        "get_entity_details",
        {
            "entityType": "table",
            "fqn": f"{config.OLAP_SERVICE}.bank_dw.mart.marketing_campaign_audience",
            "include": ["quality", "context"],  # ask for data-quality results and context fields
        },
    ),
    (
        "PIPEDA 4.8 - What does 'real risk of significant harm' mean at Borealis?",
        "search_metadata",
        {"query": "real risk of significant harm", "entityType": "glossaryTerm", "size": 3},
    ),
]


def main() -> None:
    # Log in as admin, then reuse the JWT for the MCP calls.
    admin = OpenMetadata.login()
    # The Authorization header is "Bearer <jwt>"; split once on the space and keep the token.
    token = admin.s.headers["Authorization"].split(" ", 1)[1]
    mcp = MCP(token)
    tools = mcp.tools()
    print(f"  MCP server exposes {len(tools)} tools: {', '.join(tools)}")
    # Keep the tool list and every question with its answer, to be written out as evidence.
    transcript = {"tools": tools, "qa": []}
    for q, tool, args in QUESTIONS:
        ans = mcp.call(tool, args)
        transcript["qa"].append({"question": q, "tool": tool, "arguments": args, "answer": ans})
        # Print at most 600 characters; the "..." marks that the answer was cut short.
        print(f"\n  Q: {q}\n  -> {tool}: {ans[:600].strip()}{' ...' if len(ans) > 600 else ''}")
    # Save the whole transcript as JSON so the results can be checked later.
    config.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (config.RESULTS_DIR / "mcp_transcript.json").write_text(json.dumps(transcript, indent=2))


if __name__ == "__main__":
    main()
