"""Live check (a few API requests, a few cents with the full system prompt): does the API accept a tool
round sent back as heard (claude_reply.as_heard), with the thinking blocks' binding intact?

    python check_as_heard.py

Uses the agent's own settings and key (private config). For each thinking mode it asks the model
something that makes it call lookup_device, rewrites that round as the caller heard it (its text
removed, "Got it." put before the tool call), sends the tool result back, and reports:
  - accepted or rejected (a 400 naming `signature` means the binding check failed), and
  - input_transformations (with the thinking-binding-controls header): any entry means a thinking
    block failed the history check and would be rejected on an account where the check is enforced.
Adaptive thinking also sets prefix_mismatch_behavior "error", which enforces the check from any account.
"""
import asyncio
import json

import anthropic

import app
import claude_reply
import tools

CONTROLS = 'thinking-binding-controls-2026-08-01'


async def check(cfg, thinking):
    options = claude_reply.request_options({**cfg, 'thinking': thinking})
    question = "Hi, it's Sam. I'm at Royal Adelaide, bed 7G13101. Which screen is that?"
    if thinking == 'adaptive':
        # Enforce the binding check from any account, and make a thinking block likely: the case that
        # matters is a round with thinking, then text (rewritten), then the tool call.
        options['thinking'] = {'type': 'adaptive', 'display': 'summarized',
                               'block_binding': {'prefix_mismatch_behavior': 'error'}}
        options.setdefault('output_config', {})['effort'] = 'high'
        question = ("Hi, it's Sam at Royal Adelaide, bed 7G13101. Before you look it up, tell me briefly what "
                    "you're going to check, then check which screen that is.")
    specs = app.tool_specs(cfg)
    definitions = tools.anthropic_tools(specs)
    messages = [{'role': 'user', 'content': question}]
    async with anthropic.AsyncAnthropic(api_key=cfg['anthropic_api_key'], max_retries=0, timeout=60) as client:
        for attempt in range(4):  # the model doesn't always look the bed up first: try again
            first = await client.beta.messages.create(max_tokens=4000, system=app.system_prompt(cfg), messages=messages,
                                                      tools=definitions, betas=[CONTROLS], **options)
            uses = [b for b in first.content if b.type == 'tool_use']
            kinds = [b.type for b in first.content]
            if uses and (thinking != 'adaptive' or 'thinking' in kinds):
                break
        else:
            return f'{thinking}: INCONCLUSIVE, no first response with the blocks needed in 4 tries (last: {kinds})'
        messages.append({'role': 'assistant', 'content': claude_reply.as_heard(first.content, 'Got it.')})
        messages.append({'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': b.id, 'content': json.dumps({'device_found': True, 'model': 'LSPC15mf'})}
            for b in uses]})
        try:
            second = await client.beta.messages.create(max_tokens=4000, system=app.system_prompt(cfg), messages=messages,
                                                       tools=definitions, betas=[CONTROLS], **options)
        except anthropic.BadRequestError as error:
            return f'{thinking}: REJECTED, first round blocks {kinds}: {error.message}'
        changes = getattr(second, 'input_transformations', None)
        return f'{thinking}: accepted, first round blocks {kinds}, input_transformations {changes}'


async def main():
    cfg = app.config()
    for thinking in ('between_tools', 'adaptive'):
        print(await check(cfg, thinking))


asyncio.run(main())
