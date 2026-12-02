"""MCP Client（阶段 3）。

本包把外部 **MCP Server** 接入既有 Tool Runtime，**不新建第二套执行链路**。
分层与职责：

  · :mod:`app.mcp.servers`   —— ``McpServerConfig``：连接配置的**结构**、校验与授权；
  · :mod:`app.mcp.errors`    —— 稳定、可识别的错误分类（调用方据此决策）；
  · :mod:`app.mcp.transport` —— 传输适配接口（Streamable HTTP 已实现；stdio 预留）；
  · :mod:`app.mcp.client`    —— 一条会话：握手 / 能力协商 / ping / 调用；
  · :mod:`app.mcp.manager`   —— 连接**缓存复用 / 健康检查 / 断线重连**；
  · :mod:`app.mcp.names`     —— 工具命名空间 ``mcp__<server>__<tool>``（可逆、不覆盖）；
  · :mod:`app.mcp.discovery` —— ``tools/list`` 分页拉取 + 逐项校验 + 参数翻译；
  · :mod:`app.mcp.registry`  —— 把发现结果**事务化**同步进既有 ``TOOL_REGISTRY``；
  · :mod:`app.mcp.call`      —— **唯一**的执行入口：授权 ∧ 参数 ∧ 调用 ∧ 结果归一。

进度：3A 交付"连得上、握得了手、复用得了、断得掉、连得回"；
3B 交付"发现得了、登记得进、授权得过才暴露给模型"；
3C 交付"调得动、拒得早、错得住"：``tools/call`` 闭环 + 执行侧独立授权校验，
并复用既有分派缝、既有归属边界与既有结果体积收口（未新建第二条执行链路）。
"""
