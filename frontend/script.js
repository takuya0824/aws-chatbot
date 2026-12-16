const SESSION_KEY = "chatbot_session_id";

function getSessionId() {
  let id = localStorage.getItem(SESSION_KEY);
  if (!id) {
    id = crypto.randomUUID();
    localStorage.setItem(SESSION_KEY, id);
  }
  return id;
}

const messagesEl = document.getElementById("messages");
const form = document.getElementById("chat-form");
const input = document.getElementById("chat-input");
const sendButton = document.getElementById("send-button");
const welcomeEl = document.getElementById("welcome");

function appendMessage(role, text) {
  welcomeEl.hidden = true;
  const el = document.createElement("div");
  el.className = `message ${role}`;
  el.textContent = text;
  messagesEl.appendChild(el);
  messagesEl.scrollTop = messagesEl.scrollHeight;
  return el;
}

// three dots that blink while the reply is on its way
function appendThinking() {
  const el = appendMessage("assistant thinking", "");
  for (let i = 0; i < 3; i++) el.appendChild(document.createElement("span"));
  return el;
}

// grow the input with its text, up to the max-height in style.css
function resizeInput() {
  input.style.height = "auto";
  input.style.height = `${input.scrollHeight}px`;
}

let socket = null;
// the reply currently being streamed: { thinkingEl, replyEl }
let pending = null;
// give up if the server sends nothing for this long (e.g. the Lambda timed out)
const REPLY_TIMEOUT_MS = 60000;
let replyTimer = null;

function waitForServer() {
  clearTimeout(replyTimer);
  replyTimer = setTimeout(() => showError("応答がありません"), REPLY_TIMEOUT_MS);
}

function finishReply() {
  clearTimeout(replyTimer);
  pending = null;
  input.disabled = false;
  sendButton.disabled = false;
  input.focus();
}

function showError(message) {
  if (!pending) return;
  pending.thinkingEl.remove();
  appendMessage("assistant error", `エラー: ${message}`);
  finishReply();
}

function handleServerMessage(event) {
  if (!pending) return;
  waitForServer();
  const data = JSON.parse(event.data);
  if (data.type === "delta") {
    if (!pending.replyEl) {
      pending.thinkingEl.remove();
      pending.replyEl = appendMessage("assistant", "");
    }
    pending.replyEl.textContent += data.text;
    messagesEl.scrollTop = messagesEl.scrollHeight;
  } else if (data.type === "status") {
    // e.g. a web search: show it, then continue the reply in a new bubble below
    pending.thinkingEl.remove();
    appendMessage("status", data.text);
    pending.replyEl = null;
    pending.thinkingEl = appendThinking();
  } else if (data.type === "done") {
    pending.thinkingEl.remove();
    finishReply();
  } else if (data.type === "error") {
    showError(data.error);
  }
}

// Opens the WebSocket on first use, and again if it was closed (e.g. idle timeout).
function getSocket() {
  if (socket && socket.readyState === WebSocket.OPEN) {
    return Promise.resolve(socket);
  }
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(window.WS_URL);
    ws.addEventListener("open", () => {
      socket = ws;
      resolve(ws);
    });
    ws.addEventListener("error", () => reject(new Error("サーバーに接続できませんでした")));
    ws.addEventListener("message", handleServerMessage);
    ws.addEventListener("close", () => {
      if (socket === ws) socket = null;
      showError("接続が切れました");
    });
  });
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = input.value.trim();
  if (!text) return;

  appendMessage("user", text);
  input.value = "";
  resizeInput();
  input.disabled = true;
  sendButton.disabled = true;

  pending = { thinkingEl: appendThinking(), replyEl: null };

  try {
    const ws = await getSocket();
    ws.send(JSON.stringify({ action: "sendMessage", session_id: getSessionId(), message: text }));
    waitForServer();
  } catch (err) {
    showError(err.message);
  }
});

input.addEventListener("input", resizeInput);

// Enter sends, Shift + Enter adds a line (not while converting Japanese input)
input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    form.requestSubmit();
  }
});

for (const button of document.querySelectorAll(".suggestion")) {
  button.addEventListener("click", () => {
    input.value = button.textContent;
    form.requestSubmit();
  });
}
