"""Script cliente del servidor MCP (PE4): lista las herramientas y llama a una.

Levanta src/mcp_server.py como subproceso (transporte stdio, igual que el agente), imprime cada herramienta
con su descripción, sus parámetros y si es de lectura o de escritura, y después llama a get_products y a
una escritura SIN aprobación, para mostrar que el servidor la rechaza.

Uso:
    python src/mcp_client_demo.py
    python src/mcp_client_demo.py --user ignacio --query coca
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters

SERVER = Path(__file__).resolve().parent / "mcp_server.py"


def server_params() -> StdioServerParameters:
    return StdioServerParameters(command=sys.executable, args=[str(SERVER)])


def result_payload(result) -> dict | str:
    """Contenido de un CallToolResult: el JSON que devolvió la herramienta, o el texto del error."""
    if getattr(result, "structured_content", None):
        return result.structured_content
    text = "\n".join(getattr(c, "text", "") for c in result.content)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


async def main(user: str, query: str) -> None:
    async with Client(server_params()) as client:
        tools = (await client.list_tools()).tools
        print(f"== {len(tools)} herramientas en el servidor MCP 'kiosk-system'\n")
        for t in tools:
            kind = "lectura" if t.annotations and t.annotations.read_only_hint else "ESCRITURA (requiere aprobación)"
            print(f"- {t.name}  [{kind}]")
            print("  " + (t.description or "").strip().splitlines()[0])
            props = t.input_schema.get("properties", {})
            required = set(t.input_schema.get("required", []))
            for name, spec in props.items():
                typ = spec.get("type", "")
                enum = spec.get("enum") or [v for o in spec.get("anyOf", []) for v in o.get("enum", [])]
                if enum:
                    typ = "uno de " + " | ".join(repr(v) for v in enum)
                elif "$ref" in str(spec) or typ == "array":
                    typ = "array de {product_id, bulks}" if name == "items" else typ
                print(f"    · {name}: {typ}{' (obligatorio)' if name in required else ''}")
            print()

        print(f"== call_tool get_products(user_id={user!r}, query={query!r})")
        res = await client.call_tool("get_products", {"user_id": user, "query": query})
        print(json.dumps(result_payload(res), ensure_ascii=False, indent=2))

        print("\n== call_tool update_sale_price SIN aprobación (el servidor tiene que rechazarla)")
        res = await client.call_tool("update_sale_price", {"user_id": user, "product_id": "P015",
                                                           "new_price": 2000, "reason": "prueba sin aprobación"})
        print(f"isError={res.is_error}: {result_payload(res)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--user", default="mabel")
    ap.add_argument("--query", default="coca")
    args = ap.parse_args()
    asyncio.run(main(args.user, args.query))
