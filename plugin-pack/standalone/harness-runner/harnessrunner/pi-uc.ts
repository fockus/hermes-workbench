/**
 * harness-runner uc bridge for Pi (Task 15, REQ-021): Pi reads MCP servers only from its global and project
 * mcp.json, so the uc hook loads this extension with `--extension` and points HR_UC_MCP at the step's uc-mcp.json
 * (`{"mcpServers": {"uc": {...}}}`, the same file Claude Code gets as `--mcp-config`); the server is registered
 * for this session only and never saved.
 */

import { readFileSync } from "node:fs";

interface BridgeApi {
	registerMcpServer(name: string, config: Record<string, unknown>): void;
}

export default function (pi: BridgeApi) {
	const path = process.env.HR_UC_MCP;
	if (!path) return;
	// direct: Pi's default exposure (codemode) would hide the uc tools behind tools the guard's --tools list omits
	pi.registerMcpServer("uc", { ...JSON.parse(readFileSync(path, "utf8")).mcpServers.uc, exposure: "direct" });
}
