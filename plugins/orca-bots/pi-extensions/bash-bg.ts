/**
 * bash-bg — run shell commands in the background so the agent stays free.
 *
 *   bash_bg         start a command detached; returns a job id at once
 *   bash_bg_output  status + output of a job (optionally wait for it, Esc-able)
 *   bash_bg_stop    SIGTERM the job's process group, SIGKILL after 5 s
 *   bash_bg_list    all jobs of this session
 *
 * When a job exits, a message with its exit code and output tail is sent to
 * the agent (follow-up while busy; starts a turn when idle). Jobs still
 * running when the session ends are killed. /bg lists jobs for the user.
 */

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { spawn, type ChildProcess } from "node:child_process";
import { closeSync, mkdirSync, openSync, readFileSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { isAbsolute, join, resolve } from "node:path";
import { Type } from "typebox";

type Job = {
	id: string;
	command: string;
	cwd: string;
	pid: number;
	log: string;
	started: number;
	ended?: number;
	code?: number | null;
	signal?: string | null;
	child: ChildProcess;
	stopping?: boolean;
};

const MAX_BYTES = 30_000;
const DEFAULT_TAIL = 100;
const MAX_WAIT_S = 600;
const TAIL_ON_EXIT = 30;

const text = (t: string, details: Record<string, unknown> = {}) => ({
	content: [{ type: "text" as const, text: t }],
	details,
});

function readTail(path: string, lines: number): { out: string; bytes: number } {
	let buf: string;
	try {
		buf = readFileSync(path, "utf8");
	} catch {
		return { out: "", bytes: 0 };
	}
	const bytes = Buffer.byteLength(buf);
	let parts = buf.split("\n");
	if (parts.length && parts[parts.length - 1] === "") parts.pop();
	const cut = parts.length > lines;
	parts = parts.slice(-lines);
	let out = parts.join("\n");
	if (Buffer.byteLength(out) > MAX_BYTES) out = out.slice(-MAX_BYTES);
	return { out: (cut ? `…(${bytes} bytes total, showing last ${parts.length} lines)\n` : "") + out, bytes };
}

function status(j: Job): string {
	if (j.ended === undefined) return `running ${Math.round((Date.now() - j.started) / 1000)}s`;
	const dur = Math.round((j.ended - j.started) / 1000);
	if (j.signal) return `killed by ${j.signal} after ${dur}s`;
	return `exited ${j.code} after ${dur}s`;
}

export default function (pi: ExtensionAPI) {
	const jobs = new Map<string, Job>();
	let seq = 0;
	const logDir = join(tmpdir(), "pi-bash-bg", String(process.pid));

	const killGroup = (j: Job, sig: NodeJS.Signals) => {
		try {
			process.kill(-j.pid, sig);
		} catch {
			try {
				j.child.kill(sig);
			} catch {}
		}
	};

	const stop = (j: Job) => {
		if (j.ended !== undefined) return;
		j.stopping = true;
		killGroup(j, "SIGTERM");
		const t = setTimeout(() => j.ended === undefined && killGroup(j, "SIGKILL"), 5000);
		t.unref();
	};

	const get = (id: string): Job => {
		const j = jobs.get(id);
		if (!j) throw new Error(`No background job ${id}. Jobs: ${[...jobs.keys()].join(", ") || "none"}`);
		return j;
	};

	pi.registerTool({
		name: "bash_bg",
		label: "Background Bash",
		description:
			"Start a shell command in the background and return a job id immediately. " +
			"Use for long-running commands (test suites, builds, benchmarks, servers) so you can keep working and the user can keep talking to you. " +
			"You are notified with the exit code and output tail when it finishes.",
		promptSnippet: "Run a long shell command in the background; returns a job id",
		promptGuidelines: [
			"Use bash_bg instead of bash for any command that may take more than about 30 seconds, or that never exits (dev servers, watchers).",
			"After bash_bg, continue other work; check progress with bash_bg_output, wait with bash_bg_output wait_s, and stop jobs you no longer need with bash_bg_stop.",
			"Before reporting a task done, make sure every bash_bg job it depends on has finished and its result was checked.",
		],
		parameters: Type.Object({
			command: Type.String({ description: "Shell command, run with bash -c" }),
			cwd: Type.Optional(Type.String({ description: "Working directory, default the session cwd" })),
		}),
		async execute(_id, params, _signal, _onUpdate, ctx) {
			const cwd = params.cwd ? (isAbsolute(params.cwd) ? params.cwd : resolve(ctx.cwd, params.cwd)) : ctx.cwd;
			if (!statSync(cwd, { throwIfNoEntry: false })?.isDirectory()) throw new Error(`cwd is not a directory: ${cwd}`);
			mkdirSync(logDir, { recursive: true });
			const id = `bg${++seq}`;
			const log = join(logDir, `${id}.log`);
			const fd = openSync(log, "a");
			let child: ChildProcess;
			try {
				child = spawn("bash", ["-c", params.command], {
					cwd,
					detached: true, // own process group, so stop kills the whole tree
					stdio: ["ignore", fd, fd],
					env: process.env,
				});
			} finally {
				closeSync(fd);
			}
			if (child.pid === undefined) throw new Error(`failed to start: ${params.command}`);
			const job: Job = { id, command: params.command, cwd, pid: child.pid, log, started: Date.now(), child };
			jobs.set(id, job);
			child.on("exit", (code, sig) => {
				job.ended = Date.now();
				job.code = code;
				job.signal = sig;
				if (job.stopping) return; // the agent asked for it; no need to wake it
				const { out } = readTail(log, TAIL_ON_EXIT);
				pi.sendMessage(
					{
						customType: "bash-bg",
						content: `[bash_bg ${id} ${status(job)}] $ ${job.command}\n${out}`,
						display: true,
						details: { id, code, signal: sig },
					},
					{ deliverAs: "followUp", triggerTurn: true },
				);
			});
			return text(`Started ${id} (pid ${job.pid}) in ${cwd}\nlog: ${log}`, { id, pid: job.pid, log });
		},
	});

	pi.registerTool({
		name: "bash_bg_output",
		label: "Background Bash Output",
		description:
			"Show a background job's status and the tail of its output. " +
			"With wait_s, block up to that many seconds for the job to finish first (the user can interrupt with Esc).",
		parameters: Type.Object({
			id: Type.String({ description: "Job id from bash_bg" }),
			tail: Type.Optional(Type.Integer({ minimum: 1, maximum: 2000, description: `Lines to show, default ${DEFAULT_TAIL}` })),
			wait_s: Type.Optional(Type.Integer({ minimum: 0, maximum: MAX_WAIT_S, description: "Seconds to wait for exit" })),
		}),
		async execute(_id, params, signal) {
			const j = get(params.id);
			if (params.wait_s && j.ended === undefined) {
				await new Promise<void>((done) => {
					const t = setTimeout(finish, params.wait_s! * 1000);
					function finish() {
						clearTimeout(t);
						j.child.off("exit", finish);
						signal?.removeEventListener("abort", finish);
						done();
					}
					j.child.once("exit", finish);
					signal?.addEventListener("abort", finish, { once: true });
				});
			}
			const { out } = readTail(j.log, params.tail ?? DEFAULT_TAIL);
			return text(`[${j.id} ${status(j)}] $ ${j.command}\n${out}`, { id: j.id, code: j.code, running: j.ended === undefined });
		},
	});

	pi.registerTool({
		name: "bash_bg_stop",
		label: "Stop Background Bash",
		description: "Stop a background job: SIGTERM to its whole process group, SIGKILL after 5 seconds.",
		parameters: Type.Object({ id: Type.String({ description: "Job id from bash_bg" }) }),
		async execute(_id, params) {
			const j = get(params.id);
			if (j.ended !== undefined) return text(`${j.id} already ${status(j)}`);
			stop(j);
			return text(`Stopping ${j.id} (pid ${j.pid})`);
		},
	});

	pi.registerTool({
		name: "bash_bg_list",
		label: "List Background Bash",
		description: "List this session's background jobs and their status.",
		parameters: Type.Object({}),
		async execute() {
			if (!jobs.size) return text("No background jobs.");
			return text([...jobs.values()].map((j) => `${j.id}  ${status(j)}  $ ${j.command}`).join("\n"));
		},
	});

	pi.registerCommand("bg", {
		description: "List background bash jobs; `/bg stop <id>` stops one",
		handler: async (args, ctx) => {
			const [verb, id] = (args ?? "").trim().split(/\s+/);
			if (verb === "stop" && id) {
				const j = jobs.get(id);
				if (!j) return ctx.ui.notify(`No job ${id}`, "error");
				stop(j);
				return ctx.ui.notify(`Stopping ${id}`, "info");
			}
			const lines = [...jobs.values()].map((j) => `${j.id}  ${status(j)}  $ ${j.command}`);
			ctx.ui.notify(lines.length ? lines.join("\n") : "No background jobs.", "info");
		},
	});

	pi.on("session_shutdown", () => {
		for (const j of jobs.values()) stop(j);
	});
}
