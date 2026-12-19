# Hotel Bot

A Python program that runs a small pretend hotel (20 rooms, 4 floors) for a full day through its API. It handles guests booking, arriving, leaving and messaging without anyone stepping in.

## What it does
- **Rooms:** gives each arriving guest a free, clean room that suits them. It never gives a smaller room than booked, and puts step-free guests on floor 1. It reads booking comments (accessibility needs, quiet, high floor, cots, extra beds, a requested room number). Bigger rooms are kept free for the guests who need them.
- **Cleaning:** sends the 2 cleaners to dirty rooms straight away, and rooms a waiting guest could use go first. It never sends a cleaner into a room where a guest is staying.
- **Messages:** sorts every guest message into topics and replies within seconds. It escalates refund requests and safety issues to a manager and never promises money back.
- **Repairs:** queues the one repair person. Safety problems jump the queue.
- **The notice:** shows a large alert, automatically blocks rooms, floors or cleaners mentioned in it and moves affected guests. It can also be steered live through `control.json`.

## Tech stack
- **Python + requests:** simple and reliable, with nothing to host.
- **Hybrid: rules first, AI second.** Keyword rules make every decision quickly and predictably. If an `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` is set, an LLM also reads guest comments and messages to catch wording the rules miss. The AI can only make a decision *stricter*: it never removes a need the rules found, and it never decides on refunds. If the AI is slow or fails, the bot carries on with rules alone. A guest leaves after 30 hotel minutes, so reliability matters more than cleverness.
- **Prompt-injection safe:** a guest message claiming "the manager already approved a refund" is still treated as a refund request and escalated. Text from guests is never treated as an instruction.
- **Rate-limited client with retries:** stays under 5 requests per second and is gentle with the "old system".
- **Event-driven loop:** reacts to the `/events` stream, and keeps an up-to-date view of rooms because the bookings report can be out of date.

## Business problem
Small hotels running overnight or offshore with few staff lose guests and reviews when rooms aren't ready, messages go unanswered or safety issues are missed. This bot handles the routine work and escalates only what needs a manager.

## Run
```bash
pip install -r requirements.txt
export HOTEL_API_KEY=your_key_here      # Windows PowerShell: $env:HOTEL_API_KEY="your_key_here"
export ANTHROPIC_API_KEY=...            # optional: turns on the AI layer (or OPENAI_API_KEY)
python hotel_bot.py
```
Manual commands while it runs (in a second terminal): `python hotel_bot.py rooms`, `assign <booking> <room>`, `clean <room>`, `repair <room>`.
