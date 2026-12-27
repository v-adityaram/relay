# Relay

Relay is my project for the India AI Open, Round 2 (AI Engineer — Scale).

The idea is to give applications one endpoint for working with multiple LLM providers. Instead of every team managing provider keys, retries, spending and logs separately, I want the gateway to handle those concerns in one place. The refund-resolution agent is a practical use case for testing that design.

## Design

I'm taking a Python-first approach with FastAPI, Redis and separate workers for tracing and evaluations. The provider layer is independent of the hosting environment. I plan to use Azure for AI and observability integrations, explore AWS for hosting, and use Cloudflare with my own domain.

The important part is that losing access to one cloud or model provider shouldn't take down the whole platform.

The gateway is designed around:

- One OpenAI-compatible chat completions endpoint, including streaming and tool calls.
- Team-level API keys, routing policies, rate limits and spending limits.
- Provider fallback, retries and circuit breaking.
- Team-isolated caching and PII redaction.
- Prompt versions, evaluation runs and request traces.
- A refund agent that uses mock orders and calls models through the gateway.

## Project status

This repository is being prepared for the competition. The source, setup instructions, architecture document and test results will be added alongside the implementation. Live provider connectivity and public deployment still need verification.

- Planned live URL: https://relay.vaditya.in
- Deployment status: pending

## AI usage

I used ChatGPT to compare architecture options, plan the implementation and assist with development, testing and documentation. I will keep this log updated as the implementation changes. The walkthrough will cover the actual code, its design decisions and limitations.
