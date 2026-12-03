# Using the dashboard

The dashboard shows how the phone assistant is doing: every call, what went wrong, and what is
being fixed. This page explains each page and the words used on them.

## Who can do what

You sign in with your own login, or a shared viewer login. Each login has one of three roles; your
name and role show at the bottom of the sidebar.

| Role | Can |
|---|---|
| **Viewer** | See everything on the dashboard except the technical documents. |
| **Admin** | Everything a viewer can, plus triage issues (confirm or dismiss them, add issues), review a single call, and turn a call into a test. |
| **Owner** | Everything, including running reviews and tests, changing settings, editing flows and knowledge, the technical documents, and the Accounts page. |

Buttons and forms you can't use are hidden; settings show their current value instead.

## The pages

**Monitor**

The **Live call** tab on the right edge of every page turns red while a call is in progress, and shows
how many calls there are when there is more than one. Click it to open a panel that follows the call
as it happens; with several calls, choose which one to follow. It stays open from page to page until
you close it. The agent takes up to 6 calls at once. A caller beyond that waits in a queue with hold music,
hearing their place, and after 3 minutes can choose a callback instead: the tab shows how many
are waiting, and the panel lists them. The Overview shows today's waits (answered, hung up,
callbacks, longest wait) and the callback requests of the last 7 days, with the number to call
for admins and owners and the ticket logged for each (urgent, "Callback request from the call queue"). More than 10 waiting hear that the lines are busy, also counted there.

- **Overview:** what needs attention (new issues, calls not yet reviewed, problems reported by
  voice, the last test run), trends over the last weeks, and the latest calls.
- **Calls:** every call, newest first, with filters, grouped by day: click a day to show or hide its
  calls (the dashboard remembers which you hid). The first column is the caller's name, as the
  assistant recorded it on a ticket, or as the caller gave it when greeted. Open a call to read the
  whole conversation, see how long each reply took, and read its automatic review. Times are shown in
  the time zone set under Settings → Deployment → Time zone shown.
- **Reports:** problems testers reported during a call by saying "I want to report a problem".
- **Reviews:** the automatic review marks each new call against the assistant's rules (for
  example: one question at a time, no invented steps, honest about what it can't do). Calls with
  a possible issue are listed first, with each finding and its reason; tabs show the calls not yet
  reviewed and all calls. The full report of each run is under "Review reports".

**Improve**

- **Issues:** one list of every problem found, from reviews, spoken reports, or added by hand.
  Each moves from *new* to *open* to *fixed* (or *dismissed*). A fixed issue linked to a test
  shows as *verified* once that test passes after the fix.
- **Tests:** test conversations run through the same assistant as the phone, with a scripted or
  simulated caller, and the results of each run.
- **Flows:** the fixed series of steps the assistant must follow for some jobs, such as logging a
  ticket, drawn as a flowchart, with what the caller hears at the read-back.
- **Knowledge:** the reviewed documents the assistant answers from (prices, buying, the screen
  guides), and whether each one is in use.

**Reference and Configure**

- **Documentation:** this guide, the testing guide, what the assistant can and can't do, and the
  test scenarios.
- **Settings:** the assistant's settings, such as test or live tickets (only owners can change
  them).
- **Accounts** (owners only): the logins and their roles, signing everyone out, and a log of
  sign-ins and changes.

## Words used on the dashboard

| Word | Meaning |
|---|---|
| **Call reference** | The four-digit number the assistant says at the end of each call. Use it to find a call or report a problem. |
| **First word** | How long the caller waited, after they stopped speaking, before the assistant started to answer. Under 2.5 seconds is good. |
| **Holding line** | A short fixed line the system says while the assistant works, such as "Got it." or "One moment while I log that for you." |
| **Flow** | A fixed series of steps the system makes the assistant follow, such as logging a ticket. |
| **Read-back** | Reading the ticket details back to the caller before logging it. The caller must say yes first. |
| **Test ticket** | A ticket logged during testing that doesn't reach the support team. |
| **Review** | The automatic check of a call against the assistant's rules. |
| **Issue** | A problem found in a call, tracked until it is fixed and verified. |
| **Scenario** | A test conversation: what the caller says, and what the assistant must and must not do. |
| **Verified** | The scenario linked to a fixed issue passed in every test run after the fix. |
| **Guide** | A reviewed step-by-step document for one type of screen, which the assistant opens once it knows the screen. |
