// Agent Board for OpenCode: passes board news to the model, hands work over when
// the usage limit is reached and wakes an idle session. All logic is in
// board_hook.py; install.py fills in its path.
import { spawn } from "node:child_process"

const SCRIPT = "__BOARD_HOOK__"
const KEEP_MS = 10 * 60 * 1000

function run(event, payload, signal) {
  return new Promise((resolve) => {
    let out = ""
    const child = spawn("python3", [SCRIPT, "opencode", event], {
      stdio: ["pipe", "pipe", "ignore"],
      signal,
    })
    child.stdout.on("data", (chunk) => (out += chunk))
    child.on("error", () => resolve(""))
    child.on("close", () => {
      try {
        resolve(JSON.parse(out).text || "")
      } catch {
        resolve("")
      }
    })
    child.stdin.end(JSON.stringify(payload))
  })
}

export default {
  id: "agent-board",
  async setup(ctx) {
    const cwd = ctx.location.directory
    const stop = new AbortController()
    let session = null
    let waiting = false
    let notes = []

    // Waits in the background and prompts the latest session when something arrives.
    async function watch() {
      if (waiting) return
      waiting = true
      while (!stop.signal.aborted) {
        const text = await run("wait", { cwd }, stop.signal)
        if (!text || !session) break
        await ctx.session.prompt({ sessionID: session, text })
      }
      waiting = false
    }

    await ctx.session.hook("context", async (event) => {
      const first = session !== event.sessionID
      session = event.sessionID
      const text = await run(first ? "session-start" : "context", { cwd }, stop.signal)
      // The system prompt is rebuilt for every call, so keep a note around for a while.
      notes = notes.filter((n) => Date.now() - n.at < KEEP_MS)
      if (text) notes.push({ at: Date.now(), text })
      for (const note of notes) event.system.push({ type: "text", text: note.text })
      watch().catch(() => (waiting = false))
    })

    await ctx.session.hook("retry", async (event) => {
      const message = event.error?.message ?? String(event.error)
      await run("error", { cwd, message }, stop.signal)
    })

    return () => stop.abort()
  },
}
