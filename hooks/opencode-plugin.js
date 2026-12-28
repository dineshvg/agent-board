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
    child.on("error", () => resolve({}))
    child.on("close", () => {
      try {
        resolve(JSON.parse(out))
      } catch {
        resolve({})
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
    const sessions = new Map()
    let latest = null

    // A subagent works under its parent's name, where OpenCode tells us the parent.
    async function owner(id) {
      try {
        const found = await ctx.session.get({ sessionID: id })
        return (found?.data ?? found)?.parentID ?? id
      } catch {
        return id
      }
    }

    async function stateOf(id) {
      const key = await owner(id)
      let state = sessions.get(key)
      if (!state) {
        state = { id: key, started: false, waiting: false, identity: "", notes: [] }
        sessions.set(key, state)
      }
      return state
    }

    // Waits in the background and prompts its session when something arrives.
    async function watch(state) {
      if (state.waiting) return
      state.waiting = true
      while (!stop.signal.aborted) {
        const { text } = await run("wait", { cwd, session_id: state.id }, stop.signal)
        if (!text) break
        await ctx.session.prompt({ sessionID: state.id, text })
      }
      state.waiting = false
    }

    await ctx.session.hook("context", async (event) => {
      latest = event.sessionID
      const state = await stateOf(event.sessionID)
      const first = !state.started
      state.started = true
      const reply = await run(first ? "session-start" : "context", { cwd, session_id: state.id }, stop.signal)
      if (reply.identity) state.identity = reply.identity
      // The system prompt is rebuilt for every call, so keep a note around for a while.
      state.notes = state.notes.filter((n) => Date.now() - n.at < KEEP_MS)
      if (reply.text) state.notes.push({ at: Date.now(), text: reply.text })
      if (state.identity) event.system.push({ type: "text", text: state.identity })
      for (const note of state.notes) event.system.push({ type: "text", text: note.text })
      watch(state).catch(() => (state.waiting = false))
    })

    await ctx.session.hook("retry", async (event) => {
      const message = event.error?.message ?? String(event.error)
      const { id } = await stateOf(event.sessionID ?? latest)
      await run("error", { cwd, message, session_id: id }, stop.signal)
    })

    return async () => {
      stop.abort()
      await Promise.all([...sessions.keys()].map((id) => run("session-end", { cwd, session_id: id })))
    }
  },
}
