import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { join } from "node:path";

const LIMIT = 30; // seconds. llmjob only takes the job and answers at once.

/** Runs llmjob without a shell; `text` goes in through stdin, so quotes, %, & and line breaks stay as typed. */
function llmjob(text: string, cwd: string): Promise<string> {
	const exe = process.env.LLMJOB_EXE || join(process.env.LOCALAPPDATA ?? "", "llmjob", "llmjob.exe");
	if (!existsSync(exe)) return Promise.resolve(`llmjob이 설치되어 있지 않아 시작하지 못했습니다. install.cmd로 설치한 뒤 다시 입력하세요. (찾은 곳: ${exe})`);
	let timer: NodeJS.Timeout | undefined;
	return new Promise<string>((resolve, reject) => {
		const child = spawn(exe, text ? ["run", "-"] : ["status"], { cwd, windowsHide: true });
		timer = setTimeout(() => {
			child.kill(); // ends only the starter, not a worker of its own
			resolve(`llmjob이 ${LIMIT}초 안에 답하지 않아 그만 기다렸습니다. 일이 이미 맡겨졌을 수 있으니, 다시 맡기기 전에 /job으로 확인하세요.`);
		}, LIMIT * 1000);
		let out = "";
		// setEncoding keeps a Korean letter whole when it arrives in two parts
		child.stdout.setEncoding("utf8").on("data", part => (out += part));
		child.stderr.setEncoding("utf8").on("data", part => (out += part));
		child.stdin.on("error", () => {}); // llmjob ended without reading; its answer is what counts
		child.on("error", reject);
		child.on("close", code => resolve(out.trim() || `llmjob이 아무것도 출력하지 않고 끝났습니다. (종료 코드 ${code})`));
		child.stdin.end(text, "utf8");
	})
		.catch(error => `llmjob을 시작하지 못했습니다: ${error.message}`) // also what spawn throws at once
		.finally(() => clearTimeout(timer));
}

export default function (pi: ExtensionAPI) {
	const job = async (text: string, ctx: any) => {
		const answer = await llmjob(text.trim(), ctx.cwd);
		if (ctx.hasUI) ctx.ui.notify(answer, "info");
		else console.log(answer);
	};
	pi.registerCommand("job", { description: "코딩 작업을 llmjob에 맡깁니다. 빈칸이면 상태를 봅니다.", handler: job });
	// omp wants a space after the name: with a line break there, the text would go to the model.
	pi.on("input", async (event, ctx) => {
		if (!event.text.startsWith("/job\n")) return;
		await job(event.text.slice(4), ctx);
		return { handled: true };
	});
}
