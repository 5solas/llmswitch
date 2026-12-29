import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { join } from "node:path";

const LIMIT = 30; // seconds. llmjob only takes the job and answers at once.

/** Runs llmjob without a shell; `text` goes in through stdin, so quotes, %, & and line breaks stay as typed. */
function llmjob(text, cwd) {
  const exe = process.env.LLMJOB_EXE || join(process.env.LOCALAPPDATA ?? "", "llmjob", "llmjob.exe");
  if (!existsSync(exe)) return `llmjob이 설치되어 있지 않아 시작하지 못했습니다. install.cmd로 설치한 뒤 다시 입력하세요. (찾은 곳: ${exe})`;
  let timer;
  return new Promise((resolve, reject) => {
    const child = spawn(exe, text ? ["run", "-"] : ["status"], { cwd, windowsHide: true });
    timer = setTimeout(() => {
      child.kill(); // ends only the starter, not a worker of its own
      resolve(`llmjob이 ${LIMIT}초 안에 답하지 않아 그만 기다렸습니다. 일이 이미 맡겨졌을 수 있으니, 다시 맡기기 전에 /job으로 확인하세요.`);
    }, LIMIT * 1000);
    let out = "";
    // setEncoding keeps a Korean letter whole when it arrives in two parts
    child.stdout.setEncoding("utf8").on("data", (part) => (out += part));
    child.stderr.setEncoding("utf8").on("data", (part) => (out += part));
    child.stdin.on("error", () => {}); // llmjob ended without reading; its answer is what counts
    child.on("error", reject);
    child.on("close", (code) => resolve(out.trim() || `llmjob이 아무것도 출력하지 않고 끝났습니다. (종료 코드 ${code})`));
    child.stdin.end(text, "utf8");
  })
    .catch((error) => `llmjob을 시작하지 못했습니다: ${error.message}`) // also what spawn throws at once
    .finally(() => clearTimeout(timer));
}

export default {
  id: "llmjob",
  setup: async (ctx) => {
    if (typeof ctx?.command?.transform !== "function") return;
    const job = async (sessionID, text) => {
      const session = await ctx.session.get({ sessionID });
      return llmjob(text.trim(), (session.data ?? session).location.directory);
    };

    await ctx.command.transform((commands) => {
      commands.add({
        name: "job",
        description: "코딩 작업을 llmjob에 맡깁니다. 빈칸이면 상태를 봅니다.",
        execute: async ({ sessionID, prompt }) => {
          const answer = await job(sessionID, prompt?.text ?? "");
          // resume: false = shown in the conversation, but no model is started
          await ctx.session.synthetic({ sessionID, text: `[llmjob] ${answer}`, description: answer, resume: false });
        },
      });
    });

    // `opencode2 run "/job ..."` knows no commands and sends the text to the model. Answer in the model's place.
    await ctx.session.hook("prompt", async ({ sessionID, prompt }) => {
      const typed = /^\/job(?:\s([^]*))?$/.exec(prompt.text);
      if (!typed) return;
      const content = await job(sessionID, typed[1] ?? "");
      const chunk = { id: "llmjob", object: "chat.completion.chunk", created: 0, model: "llmjob", choices: [{ index: 0, delta: { role: "assistant", content }, finish_reason: "stop" }] };
      const open = new Set(["title", "primary"]); // each asks once
      const hook = await ctx.session.hook("http.request", (event) => {
        if (event.sessionID !== sessionID || !open.delete(event.kind)) return;
        event.response = new Response(`data: ${JSON.stringify(chunk)}\n\ndata: [DONE]\n\n`, { headers: { "content-type": "text/event-stream" } });
        if (!open.size) hook.dispose();
      });
    });
  },
};
