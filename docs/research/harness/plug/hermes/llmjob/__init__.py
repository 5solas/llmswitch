"""/job <text> hands the text to llmjob, without a shell and without a model. /job alone shows the state."""

import os
import subprocess
import tempfile

LIMIT = 30  # seconds. llmjob only takes the job and answers at once.


def folder(source):
    """The folder Hermes was opened in. Never use ctx.session_cwd() instead: it can be the home folder."""
    try:
        from gateway.run import _gateway_runner_ref
        from gateway.session_policy import policy_for_source

        cwd = policy_for_source(_gateway_runner_ref(), source).cwd
    except Exception as error:  # plugins.isolation: host, or another version of Hermes
        raise RuntimeError(
            f"이 대화의 작업 폴더를 알 수 없습니다. 프로젝트 폴더에서 터미널을 열고 llmjob을 직접 실행하세요. (이유: {error})"
        ) from None
    if os.path.samefile(cwd, os.path.expanduser("~")):
        raise RuntimeError("작업 폴더가 홈 폴더입니다. 프로젝트 폴더에서 Hermes를 열고 다시 입력하세요.")
    return cwd


def register(ctx):
    def job(raw_args, source=None):
        exe = os.environ.get("LLMJOB_EXE") or os.path.join(os.environ.get("LOCALAPPDATA", ""), "llmjob", "llmjob.exe")
        if not os.path.isfile(exe):
            return f"llmjob이 설치되어 있지 않아 시작하지 못했습니다. install.cmd로 설치한 뒤 다시 입력하세요. (찾은 곳: {exe})"
        text = raw_args.strip()
        try:
            # Files, not pipes: a pipe that nobody reads or closes would hold /job past the limit.
            with tempfile.TemporaryFile() as given, tempfile.TemporaryFile() as answer:
                given.write(text.encode("utf-8"))
                given.seek(0)
                done = subprocess.run(
                    [exe, "run", "-"] if text else [exe, "status"],
                    stdin=given,
                    stdout=answer,
                    stderr=subprocess.STDOUT,
                    cwd=folder(source),
                    timeout=LIMIT,  # ends only the starter, not a worker of its own
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                answer.seek(0)
                said = answer.read().decode("utf-8", "replace").strip()
        except subprocess.TimeoutExpired:
            return f"llmjob이 {LIMIT}초 안에 답하지 않아 그만 기다렸습니다. 일이 이미 맡겨졌을 수 있으니, 다시 맡기기 전에 /job으로 확인하세요."
        except Exception as error:  # raised, it would become "Unknown command"
            return f"llmjob을 시작하지 못했습니다: {error}"
        return said or f"llmjob이 아무것도 출력하지 않고 끝났습니다. (종료 코드 {done.returncode})"

    ctx.register_command("job", job, "코딩 작업을 llmjob에 맡깁니다. 빈칸이면 상태를 봅니다.", "<시킬 일>")
