---
name: web-research
description: Research a topic on the web, gather sources with links, and produce a concise, cited brief. Use when a question needs current or factual information.
version: 1.0
---

# Web Research

## When to use
The user asks about something time-sensitive, factual, or broad — news, a
product comparison, "what's the latest on X", or background on a company or
technology.

## Procedure
1. **Decompose** the question into 2-5 concrete sub-questions.
2. **Search** with `web_search` for each sub-question. Prefer recent, primary
   sources (official docs, the project's own site, reputable news).
3. **Fetch** the most promising 2-4 results with `web_fetch` to read the actual
   content — do not answer from snippets alone.
4. **Cross-check** any surprising or load-bearing claim against a second source.
5. **Write the brief** using the output format below.

## Output format
- **Answer** — 1-3 sentences answering the actual question.
- **Key points** — 3-6 bullets with the concrete facts.
- **Sources** — a bulleted list of `title — URL` for everything used.
- **Confidence** — high / medium / low, plus what is unverified.

## Rules
- Always include source URLs. Never fabricate a link or a statistic.
- Prefer fewer, better sources over a wall of links.
- If the answer is contested or uncertain, say so and give the competing views.
- Keep the whole brief under ~400 words unless the user asked for depth.
