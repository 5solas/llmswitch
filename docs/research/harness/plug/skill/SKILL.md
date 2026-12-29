---
name: llmjob
description: "Any code change beyond a line or two: give it to llmjob. It writes, builds, checks and reviews the change by itself. Use it whenever the user wants code written, changed or fixed."
---

# llmjob

1. Write the task as the user said it into a new file in your temp or scratch folder, for example `llmjob-login.md`. Do not add guesses. Use your file tool, not the shell: the shell refuses or damages some texts. Never write it into the project. If you do not know the temp folder, run `echo $TEMP`.
2. In the project folder, run `llmjob run --file "<full path of that file>"`. It answers at once with a job number and works on in the background.
3. Tell the user the job number. Look with `llmjob status` only when asked.
4. Never edit the files of a running job yourself. The user approves the result in a window; you cannot.
