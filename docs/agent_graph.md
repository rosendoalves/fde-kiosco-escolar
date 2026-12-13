# Grafo del agente (PE4)

Exportado con `python src/agent.py graph` (`graph.get_graph().draw_mermaid()`).

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	decide(decide)
	execute_tool(execute_tool)
	request_approval(request_approval)
	respond(respond)
	__end__([<p>__end__</p>]):::last
	__start__ --> decide;
	decide -.-> execute_tool;
	decide -.-> request_approval;
	decide -.-> respond;
	execute_tool --> decide;
	request_approval -.-> decide;
	request_approval -.-> execute_tool;
	respond --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```
