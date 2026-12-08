---
name: browser
description: Drive this session's own headed browser. Use whenever a task touches the session's browser (reading a JS-rendered page, filling a form, capturing evidence); never when a plain HTTP fetch will do.
---

# Browser

The session owns one browser:
`$SERVITOR_BROWSER_CDP_URL` is the only one you can reach. Its profile belongs to the **slot** and is durable: the
logins, cookies and saved credentials in it are still there for the next
session on this slot, and everything you change in them stays changed.

`<skill>` below means this skill's directory (where this file lives); every
other path is relative to the session workdir.

## Preflight (fail loudly, do not improvise around a missing piece)

```bash
test -n "$SERVITOR_BROWSER_CDP_URL" && echo "browser url ok"
curl -s --max-time 5 "$SERVITOR_BROWSER_CDP_URL/json/version" | head -c 120
```

- URL set but `/json/version` does not answer → the browser is not up yet. Ask
  the human to start the session's **browser**, then wait and
  retry a few times — it is a real headed browser starting a real profile.
  Never start or kill a browser yourself: it is the human's window too.

## Attaching

Attach once per session; reuse the session name for every later command:

```bash
<skill>/scripts/browser-attach.sh      # attaches via $SERVITOR_BROWSER_CDP_URL; prints the -s=<name>
PW="playwright-cli -s=<name>"        # from here on, every browser command goes through $PW
$PW tab-list
```

Command semantics and the measured gotchas are in
`<skill>/references/browser-cli.md` — read it before the first command, it is
short.

Because the profile outlives you, treat it as the human's long-lived identity
and not scratch space: never delete or clear browsing data, and never save,
change, or export a password — a browser that is not logged in is a handoff
(`outbox/HANDOFF.md`), not a problem you solve. `$PW detach` at the very end
leaves the browser running for the human; never `close` (that ends the human's
session too).

## Handing the browser to a human

Logins, difficult captchas, 2FA, and any field you are not sure about belong to the
human. Say so with one file — it puts a badge on their session list and on the
browser tab, and it is the only summoning channel a session has:

```bash
printf '%s\n' "captcha on the login at greenhouse.example — take over, then tell me to continue" > outbox/HANDOFF.md
```

Then stop touching the browser and wait for the next message. One line, said
plainly: it is what they read on a phone. Writing the file again calls them
again. While a handoff is up, the human may be filling the very form you were
on: re-`$PW snapshot` before you type anything rather than trusting old refs.
