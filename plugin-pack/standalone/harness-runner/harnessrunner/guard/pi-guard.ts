/**
 * harness-runner guard for Pi (Task 14, REQ-011 … REQ-013): loaded with `--extension <this file>` and
 * `--hr-guard-rules <guard-rules.json>`, both from `guard.native_args("pi", ...)`. Every `tool_call` is checked
 * against the rules file: a bash command containing a denied git command, an edit or write of a protected path, of a
 * path outside the step cwd (resolved like Pi: `@`, `~`, symlinks) or of any path in a read-only step, a read of a
 * secret file, and a grep of a directory whose glob could match a secret (Pi's grep also searches hidden files) are
 * blocked. Paths match like `backstop.matches`
 * (fnmatch on the path relative to the step cwd; a pattern without a slash also matches the file name at any depth).
 * The rules are read once, on the first call; when they cannot be read, or the handler fails in any other way,
 * the tool is blocked (fail-safe). It guards against accidents; the git push block and the backstop stay the floor.
 */

import { readFileSync, realpathSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const FLAG = "hr-guard-rules";
const WRITERS = new Set(["edit", "write"]);
const READERS = new Set(["read", "grep", "find", "ls"]);

interface Rules {
	commands: string[];
	protected: string[];
	secrets: string[];
	read_only: boolean;
	groups?: string;
}

interface ToolCall {
	toolName: string;
	input: Record<string, unknown>;
}

interface GuardApi {
	on(event: "tool_call", handler: (event: ToolCall, ctx: { cwd?: string }) => unknown): void;
	registerFlag(name: string, options: { description?: string; type: "string" }): void;
	getFlag(name: string): boolean | string | undefined;
}

function strings(value: unknown, key: string): string[] {
	if (!Array.isArray(value) || !value.every((item) => typeof item === "string")) {
		throw new Error(`guard rules: ${key} is not a list of strings`);
	}
	return value;
}

function loadRules(path: unknown): Rules {
	if (typeof path !== "string" || !path) {
		throw new Error(`no --${FLAG} file`);
	}
	const raw = JSON.parse(readFileSync(path, "utf8"));
	if (typeof raw !== "object" || raw === null || typeof raw.read_only !== "boolean") {
		throw new Error("guard rules: not a rules object");
	}
	return {
		commands: strings(raw.commands, "commands"),
		protected: strings(raw.protected, "protected"),
		secrets: strings(raw.secrets ?? [], "secrets"),
		read_only: raw.read_only,
		groups: typeof raw.groups === "string" && raw.groups ? raw.groups : undefined,
	};
}

/** Python's fnmatch.translate for `*`, `?` and `[...]`: `*` crosses `/` as it does there. */
function fnmatch(name: string, pattern: string): boolean {
	let source = "";
	for (let i = 0; i < pattern.length; i++) {
		const ch = pattern[i];
		if (ch === "*") source += ".*";
		else if (ch === "?") source += ".";
		else if (ch === "[" && pattern.indexOf("]", i + 2) > i) {
			const end = pattern.indexOf("]", i + 2);
			let body = pattern.slice(i + 1, end).replace(/\\/g, "\\\\");
			if (body.startsWith("!")) body = "^" + body.slice(1);
			source += "[" + body + "]";
			i = end;
		} else source += ch.replace(/[.+^${}()|[\]\\]/g, "\\$&");
	}
	return new RegExp("^(?:" + source + ")$", "s").test(name);
}

function matches(rel: string, patterns: string[]): boolean {
	return patterns.some((p) => fnmatch(rel, p) || (!p.includes("/") && fnmatch(basename(rel), p)));
}

/** The absolute path Pi's tools use for `raw` (its resolveToCwd): unicode spaces, `@`, `~`, `file://`. */
function piPath(raw: string, cwd: string): string {
	let path = raw.replace(/[\u00A0\u2000-\u200A\u202F\u205F\u3000]/g, " ");
	if (path.startsWith("@")) path = path.slice(1);
	if (path === "~") path = homedir();
	else if (path.startsWith("~/")) path = join(homedir(), path.slice(2));
	else if (/^file:\/\//.test(path)) path = fileURLToPath(path);
	return resolve(cwd, path);
}

/** `path` with symlinks resolved as far as it exists (a file still to be written resolves through its dir). */
function real(path: string): string {
	try {
		return realpathSync(path);
	} catch {
		const parent = dirname(path);
		return parent === path ? path : join(real(parent), basename(path));
	}
}

function target(input: Record<string, unknown>, cwd: string): string | null {
	const raw = input.path ?? input.file_path;
	if (raw === undefined) return null;
	if (typeof raw !== "string") throw new Error("the tool's path is not a string");
	return piPath(raw, cwd);
}

function outside(path: string, cwd: string): boolean {
	const rel = relative(real(cwd), real(path));
	return rel === ".." || rel.startsWith("../") || isAbsolute(rel);
}

/** A glob as tokens: "*", "?" (any one character), a class "[...]" or one literal character. */
function tokens(pattern: string): string[] {
	const out: string[] = [];
	for (let i = 0; i < pattern.length; i++) {
		const end = pattern[i] === "[" ? pattern.indexOf("]", i + 2) : -1;
		if (end > i) {
			out.push(pattern.slice(i, end + 1));
			i = end;
		} else if (pattern[i] !== "*" || out[out.length - 1] !== "*") out.push(pattern[i]);
	}
	return out;
}

function sameChar(a: string, b: string): boolean {
	if (a === "?" || b === "?") return true;
	if (a.length > 1 && b.length > 1) return true; // two classes: assumed to share a character
	if (a.length > 1 || b.length > 1) return fnmatch(a.length > 1 ? b : a, a.length > 1 ? a : b);
	return a === b;
}

/** Some file name matches both globs (each `*`, `?`, `[...]` or literal; a class pair counts as overlapping). */
function overlap(p: string, q: string): boolean {
	const a = tokens(p), b = tokens(q), seen = new Map<number, boolean>();
	const walk = (i: number, j: number): boolean => {
		const key = i * (b.length + 1) + j;
		if (seen.has(key)) return seen.get(key) as boolean;
		let found = i === a.length && j === b.length;
		if (!found && a[i] === "*") found = walk(i + 1, j) || (j < b.length && walk(i, j + 1));
		if (!found && b[j] === "*") found = walk(i, j + 1) || (i < a.length && walk(i + 1, j));
		if (!found && i < a.length && j < b.length && a[i] !== "*" && b[j] !== "*") {
			found = sameChar(a[i], b[j]) && walk(i + 1, j + 1);
		}
		seen.set(key, found);
		return found;
	};
	return walk(0, 0);
}

/** A grep `glob` (ripgrep syntax) could pick a secret file: none, a negation, a nested brace, or a file name part
 * that overlaps a secret pattern (`*.py` overlaps `.env*`: `.env.py`). */
function mayMatchSecret(glob: unknown, secrets: string[]): boolean {
	if (typeof glob !== "string" || !glob || glob.startsWith("!") || glob.includes("\\")) return true;
	const name = basename(glob).replace(/\*\*/g, "*");
	const brace = /\{([^{}]*)\}/.exec(name);
	const names = brace ? brace[1].split(",").map((alt) => name.replace(brace[0], alt)) : [name];
	if (names.some((n) => /[{}]/.test(n))) return true;
	return names.some((n) => secrets.some((secret) => overlap(n, basename(secret))));
}

function isDirectory(path: string): boolean {
	try {
		return statSync(path).isDirectory();
	} catch {
		return false; // Pi's grep fails on a missing path: nothing is read
	}
}

export function decide(rules: Rules, call: ToolCall, cwd: string): { block: true; reason: string } | undefined {
	const input = call.input ?? {};
	if (call.toolName === "bash") {
		const command = String(input.command ?? "").replace(/\s+/g, " ");
		const denied = rules.commands.find((c) => command.includes(c));
		return denied ? { block: true, reason: `harness guard: \`${denied}\` is not allowed in a step` } : undefined;
	}
	const path = target(input, cwd);
	const rel = path === null ? null : relative(cwd, path) || ".";
	if (WRITERS.has(call.toolName)) {
		if (rules.read_only) return { block: true, reason: "harness guard: this step is read-only" };
		if (path !== null && outside(path, cwd)) {
			return { block: true, reason: `harness guard: ${path} is outside the step's working tree ${cwd}` };
		}
		if (rel !== null && matches(rel, rules.protected)) {
			return { block: true, reason: `harness guard: ${rel} is a protected path` };
		}
	}
	if (READERS.has(call.toolName) && rel !== null && matches(rel, rules.secrets)) {
		return { block: true, reason: `harness guard: ${rel} is a secret file` };
	}
	if (call.toolName === "grep" && isDirectory(path ?? cwd) && mayMatchSecret(input.glob, rules.secrets)) {
		return { block: true, reason: "harness guard: a grep of a directory can return lines of a secret file "
			+ `(${rules.secrets.join(" ")}); grep one file, or pass a glob whose file names cannot be one` };
	}
	return undefined;
}

/**
 * Pi runs each bash command in a shell of its own session (detached) and forgets it once the shell exits, so a
 * background job (`npm run dev &`) would outlive Pi and the runner's kill of Pi's group. The shell's `$$` is that
 * session's pgid: the command first appends it to the groups file (and does not run when it cannot), and the runner
 * kills each group at the step end.
 */
function record(event: ToolCall, groups: string): void {
	const quoted = "'" + groups.replace(/'/g, "'\\''") + "'";
	event.input.command = `printf '%s\\n' $$ >> ${quoted} || exit 1; ${String(event.input.command ?? "")}`;
}

export default function (pi: GuardApi) {
	let rules: Rules | null = null;
	pi.registerFlag(FLAG, { description: "harness-runner guard rules file", type: "string" });
	pi.on("tool_call", (event, ctx) => {
		try {
			rules ??= loadRules(pi.getFlag(FLAG));
			const decision = decide(rules, event, ctx?.cwd ?? process.cwd());
			if (!decision && event.toolName === "bash" && rules.groups) record(event, rules.groups);
			return decision;
		} catch (error) {
			return { block: true, reason: `harness guard error, tool blocked: ${(error as Error).message}` };
		}
	});
}
