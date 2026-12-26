'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-26
Purpose: Render the single page the web channel serves.

The page is one self-contained document with no external asset: the channel has
no login and no build step, so a page that fetched a script or a stylesheet from
another origin would add a dependency and a leak for nothing.

The page carries no user identity. It shows the conversation the way WeChat
shows it, both the messages received from WeChat and the ones sent to it, plus
one text box that sends a message back. It never names a user id, because the
channel has no user concept: the recipient is the single configured operator,
resolved by the server.

Text is written with `textContent`, never `innerHTML`, so a message body cannot
inject markup into the page. There is no Markdown renderer, which is a stated
non-goal of this project.
'''

PAGE_TITLE = "TopsailAI Weixin"

PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
  :root { color-scheme: light dark; }
  body {
    margin: 0;
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
    display: flex;
    flex-direction: column;
    height: 100vh;
  }
  header {
    padding: 0.6rem 1rem;
    border-bottom: 1px solid #8884;
    display: flex;
    align-items: baseline;
    gap: 0.75rem;
  }
  header h1 { font-size: 1rem; margin: 0; }
  #state { font-size: 0.8rem; opacity: 0.7; }
  #messages {
    flex: 1;
    overflow-y: auto;
    padding: 1rem;
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }
  .message {
    max-width: 42rem;
    padding: 0.5rem 0.75rem;
    border-radius: 0.6rem;
    background: #8881;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .message.outbound {
    align-self: flex-end;
    background: #3b82f633;
  }
  .message .meta {
    display: block;
    font-size: 0.7rem;
    opacity: 0.6;
    margin-bottom: 0.2rem;
  }
  .empty { opacity: 0.6; font-size: 0.9rem; }
  form {
    display: flex;
    gap: 0.5rem;
    padding: 0.75rem 1rem;
    border-top: 1px solid #8884;
  }
  textarea {
    flex: 1;
    resize: vertical;
    min-height: 2.5rem;
    font: inherit;
    padding: 0.4rem;
  }
  button { font: inherit; padding: 0.4rem 1rem; }
  #notice { font-size: 0.8rem; padding: 0 1rem 0.5rem; min-height: 1.2rem; }
</style>
</head>
<body>
<header>
  <h1>__TITLE__</h1>
  <span id="state">connecting…</span>
</header>
<div id="messages"><p class="empty">No messages yet.</p></div>
<form id="send-form">
  <textarea id="text" placeholder="Type a message and press Send" rows="2"></textarea>
  <button type="submit">Send</button>
</form>
<div id="notice"></div>
<script>
(function () {
  "use strict";

  var messagesBox = document.getElementById("messages");
  var stateBox = document.getElementById("state");
  var noticeBox = document.getElementById("notice");
  var form = document.getElementById("send-form");
  var textBox = document.getElementById("text");
  var lastKey = "";

  function formatTime(ms) {
    if (!ms) { return ""; }
    var date = new Date(ms);
    if (isNaN(date.getTime())) { return ""; }
    return date.toLocaleString();
  }

  function render(messages) {
    var key = JSON.stringify(messages);
    if (key === lastKey) { return; }
    lastKey = key;
    messagesBox.textContent = "";
    if (!messages.length) {
      var empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = "No messages yet.";
      messagesBox.appendChild(empty);
      return;
    }
    messages.forEach(function (message) {
      var outbound = message.direction === "out";
      var item = document.createElement("div");
      item.className = outbound ? "message outbound" : "message";
      var meta = document.createElement("span");
      meta.className = "meta";
      meta.textContent = (outbound ? "sent · " : "received · ") +
        formatTime(message.timestamp_ms) +
        (message.kind && message.kind !== "text" ? " · " + message.kind : "");
      var body = document.createElement("span");
      body.textContent = message.text || "";
      item.appendChild(meta);
      item.appendChild(body);
      messagesBox.appendChild(item);
    });
    messagesBox.scrollTop = messagesBox.scrollHeight;
  }

  function refresh() {
    fetch("api/messages", { cache: "no-store" })
      .then(function (response) { return response.json(); })
      .then(function (payload) {
        if (!payload.ok) {
          stateBox.textContent = payload.error || "bridge unavailable";
          return;
        }
        stateBox.textContent = payload.logged_in ? "connected" : "bridge not logged in";
        render(payload.messages || []);
      })
      .catch(function (error) {
        stateBox.textContent = "web channel unreachable: " + error;
      });
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var text = textBox.value;
    if (!text.trim()) { return; }
    noticeBox.textContent = "sending…";
    fetch("api/send", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Requested-With": "topsailai-weixin-web"
      },
      body: JSON.stringify({ text: text })
    })
      .then(function (response) { return response.json(); })
      .then(function (payload) {
        if (!payload.ok) {
          noticeBox.textContent = payload.error || "send failed";
          return;
        }
        textBox.value = "";
        noticeBox.textContent = payload.mirrored
          ? "sent"
          : "sent to the agent, but not mirrored to WeChat: " +
            (payload.mirror_error || "unknown reason");
        refresh();
      })
      .catch(function (error) {
        noticeBox.textContent = "send failed: " + error;
      });
  });

  refresh();
  setInterval(refresh, 2000);
})();
</script>
</body>
</html>
"""


def render_page() -> str:
    """Return the page document.

    Returns:
        str: The complete HTML page.
    """
    return PAGE_HTML.replace("__TITLE__", PAGE_TITLE)
