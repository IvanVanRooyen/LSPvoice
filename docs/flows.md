# Flows: code-enforced steps for multi-step processes

Most of a call is free conversation: the agent follows its rules and the reviewed knowledge.
Some processes must happen in a fixed order, though. A ticket needs details collected, read back
and confirmed before it is logged. Later, vouchers and payment links will need terms read and
accepted before anything is issued. For those, a **flow** makes the order a guarantee instead of
an instruction.

## How it works

A flow is a JSON file in `voice-agent/flows/`. It lists **fields** (with types) and **steps**:

| Step kind | What happens | Enforced in code |
|---|---|---|
| `collect` | The agent asks for details and records each one with `flow_record` | Each value is checked (Australian phone numbers, no card numbers, yes/no fields). The step is done only when its required fields are recorded |
| `confirm` | The system writes the read-back; the agent says it word for word and waits | `flow_confirm(yes)` is refused until the read-back exists **and** the caller has spoken since. Any change to a detail needs a new read-back |
| `action` | The system runs the action (for example `create_ticket`) | The agent cannot run it directly: it only happens after the confirmation |

The agent moves through a flow with four tools: `start_flow`, `flow_record`, `flow_confirm` and
`flow_cancel`. When the step changes, a status note (current step and its instruction, what is
still needed, what is recorded, the read-back) is sent at the start of the next caller turn as a
system message, right after the caller's words, and kept in the conversation: notes are never
removed, so the model's view of the call stays consistent. Flow tool results are data only (the
step, the field names still needed, what was recorded, the read-back text, and short codes such as
`mentions_the_caller` or `readback_not_answered` for anything not accepted), never instructions or
examples: instructions inside or right after a tool result can look like a prompt injection to the
model, and it says so, or reads them out. How to ask for each field is in the status note; what
each code means is in the system prompt. Punctuation that can't be read aloud (brackets,
semicolons, colons) is fixed in code rather than sent back. The
step pointer is worked out from what has been recorded, so the agent can't skip ahead. Questions, safety issues
and interruptions are handled normally while a flow waits. A clinical emergency still ends the
call immediately.

The tool list and the cached rules never change while a flow runs, so speed and cost stay the same.
Flows are on by default; `configure.py --set flows=off` (or the dashboard) switches back to the
direct `create_ticket` tool, which is useful for comparisons in the test harness.

## The ticket flow (`flows/log_ticket.json`)

1. **Understand the problem** — the problem twice: for the ticket (`issue_summary`, detailed) and
   as one short sentence to the caller for the read-back (`problem_spoken`: brackets, semicolons
   and colons become commas; "the caller" or "the patient" is refused with `mentions_the_caller`);
   what was tried and urgent are optional
2. **Where is the screen** — hospital, plus bed number or Device ID
3. **Who to call back** — name, Australian callback number
4. **Read back and confirm** — system-written read-back; caller must say yes in a later turn
5. **Log the ticket in Zoho Desk** — runs only after the yes; at most one ticket per call

**The read-back** is built by code from the recorded values with the flow's `readback` template,
so the caller confirms exactly what is read. Each part of the template is said only when every
field it names has a value (a yes/no field only decides whether its part is said), for example:
"Just to confirm: you're Sam at Royal Adelaide, bed 7 G 1 3 1 0 1, and the best number to call you
back on is 0 4 0 0, 1 2 3, 4 5 6. The arm holding your screen keeps dropping. Is that right?"
Phone numbers and fields marked `"say": "characters"` (bed, Device ID) are read one character at a
time, grouped with short pauses, like the ticket number. The template must include every required
detail (`"in_readback": false` marks ticket-only text such as `issue_summary`); a flow without a
template is read as "Label: value". The ticket sent to Zoho Desk is unchanged.

**Holding lines** (fixed wording, spoken by code, never generated) shorten the silences while a
reply waits on a tool and a second model response:
- "One moment while I log that for you." as soon as a ticket is being written (Zoho Desk takes
  several seconds); not when nothing is logged, for example a confirmation that came too early.
- "Sure, I can help with that." when the model's first response starts a flow (`start_flow`).
- A short acknowledgement ("Got it." / "Thanks." / "Okay.", in turn) when the model's first
  response records or looks up what the caller said, or opens the guide it points to
  (`flow_record`, `lookup_device`, `get_guide`). Replies without tools get none.

After a holding line, a reply that opens with an acknowledgement of its own loses it: "Thanks."
alone, or "Thanks," before a sentence starting "I" ("Thanks, I've found that bed"); "Thanks, Sam."
stays.

A holding line is part of the turn's spoken text (kept in history; an interruption keeps only what
was heard) and is never held back as narration.

**Nothing the model says before a tool call is spoken.** All text of a model round is held until
the round ends: spoken if it was the answer, dropped if the round ended in a tool call (logged as
"Not spoken (narration before a tool call)"); the holding lines above cover the wait. This costs
replies without tools the time to stream the rest of the reply after its first sentence: about
0.05 s for one sentence and 0.4 s for three (offline probe, ~80 tokens a second). If a read-back
was in dropped text and not said afterwards, it is reset, so a "yes" can't confirm details the
caller didn't hear.

The dashboard's **Flows** page draws this from the file. `python flows.py --diagram log_ticket`
prints a Mermaid diagram for documents.

## The website-link flow (`flows/send_link.json`)

Texts the caller the link to buy a package for Royal North Shore (tv.lsp.io/packages/2/2,
public-patient prices) while the payment-link API is prepared. Other addresses (receipts,
terms) are given aloud. One field, `mobile`, of type `au_mobile` (an
Australian mobile only; a landline gets `not_au_mobile`). The number is read back digit by
digit and the caller's yes must come in a later turn, as for tickets. The action
`send_link_sms` sends the fixed text `app.LINK_SMS` (never written by the model) from the
number the caller rang, once per call (`already_sent`).

The setting `sms` controls it: `live` sends through Twilio's Messages API (the number must be
able to send texts: in Australia, a mobile number, not a local one), `dry_run` (default) goes
through every step but sends nothing and the agent says it is a test, and `off` removes the
flow; the agent then gives the address aloud. Tests never send real texts (the harness keeps
`sms` at `dry_run` or `off`). Harness: SMS-01 (buying for someone else, link by text), NA-01 (texting off).

## The ticket-number text flow (`flows/send_ticket_number.json`)

Project lead, 9 Dec 2026 (call 1821 asked for its ticket number by text): once a ticket has been logged
on the call, a caller who asks for the ticket number by text, email or similar can have it texted. Only
on request (the prompt says never to offer it), and by text only. The same `mobile` field, read-back and
yes as the link flow. The action `send_ticket_sms` sends the fixed text `app.TICKET_SMS` with the number
of the ticket logged on this call (taken from the call's own state, never from the model); with no
ticket logged it returns `no_ticket`. One such text per call, separate from the link text. Available
only while both `tickets` and `sms` are on. Harness: SMS-02.

## Changing a flow in the dashboard

Flows → **Edit**. The form changes the wording (what the agent is told at each step, how each
detail is asked for, labels used in the read-back), whether a detail is optional and its length
limit. "Advanced" edits the whole flow as JSON (add fields or steps, change the order).
**Preview and check** validates the result exactly as the agent does at start-up, together with
the other flows, and shows what changes and the new drawing. The checks include what each action
needs: the ticket flow must ask for hospital, bed or Device ID, name, an Australian callback
number and the problem, as required details, before the confirm step.

**Save** keeps the previous file in `voice-agent/flows/archive/`, and writes the flow with a
`version` and a `change_history` line (approved by role, with a note). The voice agent reads
flows when it starts, so **restart the agent** for calls to use the new version (`run.ps1` on a
PC; on the server the flows are built into the image, so commit and rebuild: `docs/home-server.md`),
run the `flow` and `tickets` scenarios, and commit `voice-agent/flows/`.

## Adding a new flow

1. Copy an existing file in `voice-agent/flows/` and edit the fields, steps and wording. Keep
   instructions short and spoken-style; one question at a time.
2. Actions must exist in code (`ACTION_NAMES` in `flows.py`, implemented in `app.make_runner`).
   An action step must come after a confirm step; `python flows.py --check` enforces this.
3. Write harness scenarios for the new flow, including a correction ("no, the number's wrong")
   and a safety interruption, then run the offline tests and the harness.
4. Review the drawing on the dashboard's Flows page with whoever owns the process.

## Test results (27 Nov 2026, `flows` branch)

- 13 new offline tests (85 in total), including a four-turn ticket call through the real engine
  in which the AI tries to confirm before the caller has answered, and is refused.
- Ticket scenarios with flows on: first run 6/9. Fixes: read-back said word for word with the
  name first, record only what the caller said, call tools before speaking (no repeated
  questions), flow note only at the start of each turn (notes after every tool result made the
  model comment on them). After the fixes: 8/8 including repeats, and the 12 core non-ticket
  scenarios 12/12.
- Open polish item: occasional narration such as "I'll look up your bed first".

### Lost answers (server test call, 28 Nov) and fixes

The agent asked "Which hospital are you at, Royal Adelaide or Royal North Shore?" and the caller's
answer never arrived, twice. Twilio's `echoPromptFiltering` drops caller words that match what the
agent just said, so an answer made only of the agent's words can vanish with no message. Changes:

- **Echo filtering off.** Echo is handled by the non-interruptible greeting, medium interrupt
  sensitivity, ignored backchannel, and an app-side check (`listening.py`): a prompt is ignored as
  echo only if it arrives during or just after the agent's speech, has at least four words and
  repeats the agent's words in order. Short answers (a hospital, a name, a bed number, "yes,
  that's right") always get through. Ignored prompts are logged as "Ignored as echo".
- **Silence fallback.** After a reply ending in a question, if nothing arrives 9 s after it has
  finished playing, the agent asks once more: "Sorry, I didn't catch that." and the question (the
  whole read-back if that was the question). The re-ask is in history and the transcript. The
  greeting is covered too. After that it waits as before. The 9 s count from Twilio's speaker event
  `agentSpeaking` "off"; if playback starts again ("on") the wait restarts, and the caller starting
  to speak (`clientSpeaking` "on") cancels it. Only if no event arrives within 2 s of the estimated
  playback end (about 2.6 words a second) is the estimate used. The transcript's `silence` event
  says which (`timed_from`: `playback_event` or `estimate`).
- **Every relay message is logged** in the transcript file (`relay` events; phone numbers, account
  and the call's nonce left out), and `speaker-events tokens-played` are switched on, so input
  that never becomes a turn is visible. Only caller messages count towards the per-call limit.

### Check run on 49c15cb (1 Dec) and fixes

Ticket starts now speak in 1.2-1.5 s (were 2.8-4.75 s), and NA-04's tickets are urgent. ID-02 showed
the agent ending the call after telling an unserved hospital's caller, and once asking "If you're
actually at one of those two hospitals, which one is it?"; it now keeps the call open ("anything
else?") and doesn't question a hospital the caller named clearly. The read-back said "at RNS": the
hospital is now recorded by its full inventory name when it matches a name, alias or code.

### Full regression on bede4c2 (1 Dec) and fixes

52 of 58 scenarios passed (US$1.75 with reruns); the judge never contradicted itself. Fixes:

- **Urgent lost (NA-04).** The rule to mark a paid-but-not-working ticket urgent was only in the
  flow's first step, which `start_flow` with details now skips. It is in the system prompt.
- **A lookup result recorded and read back** (a 30-character Device ID). "Details already known
  from the call" included lookup results; `start_flow` now takes what the caller said, plus the
  problem sentences the agent writes, never lookup results.
- **Ticket starts were the slowest turns** (2.8-3.0 s, 4.75 s): the holding line waited for the whole
  `start_flow` call. It is now said when the tool call starts streaming.
- **A hospital LSPcare doesn't serve (ID-02)** is said straight away; the served list in the system
  prompt comes from the inventory. ID-03 and HW-08 had out-of-date expectations and were updated.

### Harness run on 81349ac (1 Dec): free text as a bed number

In RESUBMIT-01 the caller couldn't read the bed name, and the model recorded bed_id "unknown - caller
cannot see bed name, screen too dark". It was accepted, met the bed-or-Device-ID requirement, and the
read-back spelled it out letter by letter; the model then talked about the garbled read-back. Bed
numbers and Device IDs (fields read out character by character) must now look like one: letters and
digits (beds also use + and -), not several words or a placeholder such as "unknown". Anything else
is refused with `not_an_id`, so the flow stays at the location step. All 1,314 beds and Device IDs in
the inventory pass the check. The Issues page now counts every scenario run after a fix, not only
the newest (two runs in the same minute, one failing, had shown the issue as verified).

### Test call 5413 (1 Dec) and fix

Every turn started speaking within 2.1-2.9 s (ticket start 2.65 s, guide 2.28 s; call 3631: 6.56 s
and 4.19 s). One new problem: after the ticket started, the agent asked "In your own words, what's the
problem with your screen?" although the caller had described it. With `start_flow` now taking the
details already known, the model recorded the problem for the ticket but not `problem_spoken` (the
sentence it writes for the read-back), and nothing in that turn said what the field means (the flow
status note arrives at the start of the next turn). The system prompt now says the problem is
recorded twice, both written by the agent from the caller's words, and never asked for again.
Scenario `TIX-03` repeats the call.

### Turn detection (2 Dec)

In call 7938 a pause mid-sentence ended the caller's turn about 7 times in 23 ("No. You don't get"),
so the agent answered half-sentences and was talked over, and once answered the same words twice.
Twilio's turn detection (`turnDetection="true"`) is now on: its model decides when the caller has
finished, rather than a silence timer alone. The timing values `speechTimeout` (600-5000 ms or auto),
`turnMinSilence` (100-2000 ms) and `eotThreshold` (0.5-0.9) stay at Twilio's defaults unless set on the
Settings page; values outside Twilio's ranges are refused, as they would stop calls connecting.

### Transfer to the support line (13-14 Dec)

CEO, 13 Dec: a caller who explicitly asks for a person is put through to the support line. Built in
`transfer.py`, with the settings under Transfer to support on the dashboard:

- **When:** only on an explicit request, after one "Would you like me to put you through?", and only
  within support hours (8:30 am to 5 pm Brisbane time, Monday to Friday; `transfer_hours=always` for
  testing). Decided once per call, at its start, so the prompt and tools stay the same all call.
  Outside hours the agent says the hours in Sydney time and offers a ticket or a callback; with
  transfers off, a ticket. Confusion or frustration alone is not a request (XFER-02).
- **How:** the `transfer_to_support` tool records a short summary and ends the AI's part of the call.
  `/end` says a fixed line, then dials the support number for `transfer_ring_seconds` (30), showing
  the caller's number (`transfer_caller_id`), and plays the summary and call reference to whoever
  answers first (`/transfer/whisper`). It never dials the number the caller rang.
- **No answer, busy or failed** (`/transfer/done`): "nobody is free, we'll call you back", and a
  callback ticket, not urgent (project lead, 14 Dec). The outcome is added to the call's transcript.
- **The support number must ring staff phones directly:** Twilio counts a recorded greeting or
  voicemail as answered, which would play the whisper to a recording and skip the callback.

Harness: XFER-01 (asks, confirms, put through), XFER-02 (frustrated, no transfer), XFER-03 (transfers off).

### Staff calls of 4-8 Dec and fixes

Ten calls on 6a07164, all with tickets switched off (by mistake, from 3 Dec 17:53 to 8 Dec 15:53).

- **Tickets offered while off (5 calls; 4465 and 0360 got as far as a confirmed read-back).** With
  tickets off, neither ticket tool is offered, but the prompt still had the direct-ticket section, so
  the agent took details and only then said it had no ticket tool. With tickets off the prompt now says
  so (`TICKETS_OFF`): no ticket, callback or cash advance is offered and no details are taken; texting
  the link keeps the flow rules it needs (`FLOWS_WITHOUT_TICKETS`).
- **Hang-ups recorded as "goodbye" (8108, 7174).** The end reason started as `goodbye`; it now starts
  empty (shown as "hung up") and is set when the agent ends the call, or to `time_limit` /
  `message_limit`.
- **Silence while a text is sent (6289, about 3 s).** A fixed holding line, "One moment while I send
  that.", is said before the text goes, as for tickets.
- Not changed: in 8108 (poor audio, 7 interruptions) the guide was fetched four times, because an
  interrupted turn keeps none of its tool rounds.

### CEO test call 7938 and the RNS check run (1 Dec)

The CEO's call (on the version before the RNS changes) was refused a ticket after about 8 turns: he
knew his bed as "5 East, bed 6", which is how beds are labelled on the ward (numbers 1 to 30), not
the system's bed code (5EC0101). The location step now asks for the ward and bed as the caller knows
them and records that as the location (`location_details`); a bed code or Device ID only if the
caller reads one out (flow v1.3, scenario RNS-05). The greeting asks for the name only. The screen
guide (v1.4) doesn't ask "completely black?" when the caller has said so, and when the patient can't
reach the LSP-TV socket suggests ward staff check it and offers a ticket. Urgent is set whenever the
caller paid and it isn't working, whatever the cause. The harness's checks on what the agent said
skip the fixed greeting, and the review no longer counts starting a ticket as logging one.

### Royal North Shore deployment (1 Dec)

Deployed at Royal North Shore only, where every screen is the 15.6-inch LSPC15mf. New settings
`served_hospitals` (RNS) and `terminal` (lspc15mf): other hospitals are told straight away, the
hospital is recorded when a ticket starts (the assistant doesn't ask), and the assistant doesn't ask
which screen. The LSPC15mf guide (v1.3) adds the most likely cause of a black screen after the orange
button: no power, because the white cable has come out of the wall socket marked LSP-TV (the screen
is powered over that cable). The patient checks it only if they can reach it safely, otherwise ward
staff or someone with them; the screen can take up to 30 seconds to come back. The system prompt and
the arm-fault guide allow that one cable check and no other. A ticket can now be logged with the
location in words (`location_details`) when the caller knows neither the bed number nor the Device ID.
Scenarios RNS-01..04 cover it; the older identification scenarios run with their own settings.

### Harness run on a4aa603 (1 Dec) and fix

ID-08 failed once in two runs: the caller gave the hospital instead of answering "Has anyone been
hurt?", and the agent asked both questions in one reply, then said "That was two questions, so let
me ask one". The prompt covered two problems at once but not a skipped question. It now says to
ask an unanswered question again on its own (safety first) and never to comment on its own wording
or rules.

### Test call 3631 (1 Dec) and fixes

The call confirmed the 29-30 Nov fixes (the screen was named after the guide opened, no errors,
the new closing lines) and showed silences on two tool turns: 6.6 s after "Can someone fix it?"
(`start_flow`, then `flow_record`, then the answer: three model responses) and 4.2 s after the
screen was described (`get_guide`). Changes:

- Holding lines for starting a flow and opening a guide (above).
- `start_flow` takes the details the caller has already given (`values`, which may be empty), so
  starting a ticket takes one model response fewer.
- "Got it. Thanks, I've found that bed": the leading "Thanks," is now left out.
- The inventory's device type (LS185X for a test bed where the caller described the
  orange-button terminal) is ignored on purpose: the screen is identified from the caller.

### Server calls of 29-30 Nov and fixes

- **Lost terminal identification and "Thanks. Thanks, …".** "That's our 15.6-inch terminal, the
  LSPC15mf" was said with a tool call, held back, and never said again; after the holding line
  "Thanks." the model began "Thanks, I've found that bed." Both came from the model's view of
  the turn: its tool round went back to it with the unheard text and without the holding line.
  Each tool round is now sent back as the caller heard it (`claude_reply.as_heard`).
- **Six flow codes had no explanation** in the system prompt (`already_in_this_flow`,
  `other_flow_active`, `unknown_flow`, `no_active_flow`, `not_a_field`, `not_at_readback`). They
  are explained now, and a test fails if a code the tools return has no explanation.
- **The closing line** "I can't promise when someone will call…" came from the instruction "Do not
  promise a callback time". The flow now says what to say (the ticket is logged, the number, the
  support team will follow it up), and the time rule applies only when the caller asks.

### Server test call ref 6081 (28 Nov) and fixes

- **Instructions inside tool results, again.** The agent said "The problem fields need a spoken
  sentence and a summary, so I'll record those." The `problems` text ("this is read aloud to the
  caller…") and `still_needed` (each field's question, with an example) were how-to wording inside
  tool results. Results now carry field names and codes only; `tidy_spoken` fixes punctuation in
  code; ticket results are codes too (the dry-run note became `"dry_run": true`).
- **The narration gate let the first sentence through** ("The value sounds like a bed ID, so I'll
  check it first.", then `lookup_device`). Narration can't be recognised by its wording, so all of
  a round is now held (above). First word, before → after (offline probe): one-sentence reply
  1.52 → 1.57 s, three sentences 1.50 → 1.92 s, the narration case 1.51 s (narration) → 1.63 s
  ("Got it."), silent `flow_record` and ticket turns unchanged (1.42 s).
- **The re-ask was about 5 s late**, timed from an estimate. It now counts from `agentSpeaking`
  "off" (above).

### Server test call (28 Nov) and fixes

A caller asked to resubmit a ticket. Mid-flow the agent said the flow note "sits in the user turn,
so it isn't a genuine system or tool result", took it back, said it again, and said there was no
call reference. It also narrated, talking about the caller in the third person ("<name> says
he's dealt with this before, so I'll record the problem now"). The code was the same as in the good PC calls of 27 Nov; this was the 27 Nov
"comment on the notes" behaviour (above) with its causes only partly removed:

- **Notes were removed after each turn.** The model kept its own remark about "the note above",
  then that note was gone and a new one appeared, so it flip-flopped. Notes now stay in history
  (append-only), with a closing "the flow has ended" note when a flow finishes.
- **Instructions inside tool results.** Each flow tool result carried the step's `instruction`
  (and sometimes `say_next`), and `flow_confirm` the success/failure wording. Results are now data
  only; the wording is in the status note.
- **The prompt didn't say where the notes come from.** It now says they come from LSPcare's own
  system, are genuine, and are never to be mentioned to the caller.
- **Narration with thinking off.** With `thinking: between_tools`, short remarks between tool calls
  arrive as text and were spoken. At first one sentence was still spoken before the model's tool
  calls were known; since ref 6081 the whole round is held (above). Words said with `finish_call`
  (the goodbye) are kept.
- **Call reference.** The model now gets it in a system message at the start of the call.

Regression scenarios: `RESUBMIT-01` (bed unknown, asks for the reference) and `RESUBMIT-02`
(completes the ticket).

### Live phone test (27 Nov) and fixes

- Call 1 (ticket) worked end to end (ticket logged in Zoho) but repeated a question ("…which
  hospital are you at? Which hospital are you at, Sam?"). Cause: the model asked, then used a flow
  tool, and the tool's next-step instruction made it ask again. Fixed at the time by telling the
  model the question was already asked (`already_asked_caller`) and muting the rest; since ref 6081
  nothing said before a tool call is spoken, so the question is only ever asked after it.
- Calls 2 and 3 were cut off during the greeting, and the agent used names the caller never said.
  Cause: echo. The agent's voice came back through the caller's microphone, triggered an
  interruption and was transcribed ("this is LSPcare's" → "This is Alice"). Fix: the call setup
  now uses Twilio's documented `echoPromptFiltering="true"` (with ElevenLabs word timings), a
  greeting that always plays in full (`welcomeGreetingInterruptible="none"`),
  `interruptSensitivity="medium"` and `ignoreBackchannel="true"`. Each can be changed with
  `configure.py --set`. Echo can only be confirmed on a real call, not in the harness.
- After the fixes: 89 offline tests; harness 11/12 over two runs of six scenarios (the one fail was
  a judge contradiction), with no repeated questions.
