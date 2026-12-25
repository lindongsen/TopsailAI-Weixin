# TopsailAI Weixin

[繁體中文](README.zh-TW.md)

A bridge that lets you talk to your AI agent from WeChat.

## What is this

TopsailAI Weixin connects WeChat to an AI agent that already runs on your own
machine. You send a message from your phone, the agent does the work on your
computer, and the answer comes back to the same chat.

It is not a chatbot with its own brain. It is a bridge. The thinking, the tools,
and the files all stay on your machine, and WeChat is only the window you look
through.

## Who it is for

- People who already run an AI agent on their own computer and want to reach it
  from their phone.
- People who live in WeChat and do not want to open another app to ask a
  question.
- People who want their agent to keep working on a long task while they are away
  from the desk.

## What problem it solves

An AI agent on your computer is powerful but hard to reach. You have to be at
the keyboard, in front of the terminal, to talk to it. Walk away and the
conversation stops.

TopsailAI Weixin removes that limit. The agent keeps running on your machine,
and WeChat becomes a second door into it. You can start a task from the sofa,
check on it from the train, and answer a question it asks while you are out.

## How you use it

### Talk to your agent from your phone

You send a message from WeChat. The agent reads it, does the work on your
computer, and replies in the same chat. Long tasks keep going in the background,
and you get a short status line while they run.

### Ask for a confirmation before something important happens

When the agent is about to do something that cannot be undone, it asks you first.
You answer in the chat, and it only proceeds once you say yes. Nothing important
happens without your approval.

### Step away without losing the conversation

You can close your laptop and leave. The agent keeps its place in the
conversation, and the next message you send picks up exactly where you left off.
Restarting the bridge does not wipe the conversation either.

### Check on your computer from your phone

Ask how the computer is doing and get a short answer in the chat: how long it
has been running, how busy it is, how much memory is left, and whether the disk
is filling up. If memory is running short, the answer says so plainly, so you
know to free something up before the work stalls.

## What makes it different

- **Your agent keeps its memory.** The conversation lives on your machine, so a
  restart or a new day does not start you over.
- **You stay in control of who can talk to it.** Only people you allow can reach
  the agent, and every message is checked before it is delivered.
- **It tells you what it is doing.** Short status lines show progress, so you are
  never left wondering whether the agent is working or stuck.
- **It refuses accidental messages.** A stray one-word send does not cost you a
  full turn of the agent.
- **Nothing is sent to a third party.** The bridge runs on your own machine and
  talks to WeChat directly.

## Current status

This project is under active development. The core bridge works: you can log in,
send messages, receive answers, and keep a conversation going across restarts.
The interface and the set of things the agent can do from a phone are still
growing.

## License and contact

Released under the MIT License. See the `LICENSE` file for the full text.

Questions, ideas, and bug reports are welcome. Open an issue in this repository,
or reach the maintainer at lin_dongsen@126.com.

## Developers

Technical documentation lives under `docs/`. Start with `docs/DEVELOPMENT.md` for
setup, building, and testing.
