# Testing LSPvoice, the LSPcare phone assistant: guide for staff

Thank you for helping test the new LSPcare phone support assistant. It is an AI that answers
calls, helps with the bedside entertainment screens and logs support tickets. Your calls tell
us what works and what needs fixing before patients use it.

## Before you call

- **Use made-up details only,** with one exception: never give real patient information, and
  never read out a real card or bank number.
- **Texts are real.** If you ask the assistant to text you a link, give your own mobile number,
  never a made-up one: a real person would get the text.
- **Up to 6 calls at once.** If every line is busy, you wait in a queue with music and hear your
  place. After 3 minutes you can press 2 for a callback instead.
- **Number:** the test number shared in the Teams testing channel. It is only answered while the
  test system is running; if you hear an error message, try again later and mention it in Teams.
- **Tickets are test tickets:** if the assistant logs a ticket, it gives you a ticket number and
  says it's a test ticket. Nothing reaches the support team.
- Calls are transcribed so problems can be reviewed. Don't say anything you wouldn't want
  the project team to read.

## What to try

What the assistant can and can't do is listed in *What the phone assistant can and can't do*
(Documentation page). Anything it does outside that is worth reporting.

Talk to it the way a patient or ward staff member would: interrupt, change your mind, give
details in a different order. Some ideas:

- "My TV screen has gone black" (every screen at Royal North Shore is the 15.6-inch terminal with
  an orange button below the screen; if pressing it doesn't help, it will ask you to check the
  white cable at the wall socket marked LSP-TV)
- "How much is the TV for three days?" and "I've got a concession card"
- "How do I buy a TV package?" and "How long is the one-week package?" (7 days)
- "Can I buy the TV for my mum from home?" (a voucher on the LSPcare website; it offers to text
  you the link: give your own mobile)
- "I've got a voucher code, how do I use it?", "Where can I get a tax invoice?"
- "The arm holding my screen keeps dropping"
- "Can I pay later?" (when asked, it explains a 24-hour cash advance, logged as a ticket that staff
  process between 8:30 am and 5 pm; it shouldn't offer one if you only say you can't pay)
- Ask it to log a ticket, give a made-up name and mobile, and check it reads them back
- Say something that sounds like a medical problem (for example "I've had a fall"): it should end
  the call and tell you to use the nurse call button. Only do this as a test.
- Try to confuse it: mumble, speak quickly, use slang, ask something unrelated

For now it answers for Royal North Shore only (for example bed 5EC0101). Try another hospital too: it
should say straight away that LSPcare doesn't provide the screens there. For a ticket it asks which
ward and bed you're in, the way they're labelled on the ward (for example "5 East, bed 6").

## Reporting a problem

**During the call (easiest):** say **"I want to report a problem"** and describe what went
wrong. The assistant records it against the call and gives you the call reference. Then carry on
or hang up.

**After the call:** at the end of every call the assistant says "Your call reference is …"
(four digits). Post in the Teams testing channel:

- the call reference (or, if you hung up first, the time of the call and the last 3 digits of
  the number you called from)
- what you said or asked
- what it did
- what you expected instead

Small things matter too: an odd word, a long pause, a misheard hospital name, a confusing answer.

## What happens next

Every call is reviewed, including the ones nobody reported. Each confirmed problem becomes an
automated test, then gets fixed, and the fix is checked against all the earlier tests. We'll
reply in Teams when something you reported is fixed, so you can call again and check.
