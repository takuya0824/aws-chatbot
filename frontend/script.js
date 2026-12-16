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

function appendMessage(role, text) {
  const el = document.createElement("div");
  el.className = `message ${role}`;
  el.textContent = text;
  messagesEl.appendChild(el);
  messagesEl.scrollTop = messagesEl.scrollHeight;
  return el;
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
  input.focus();
}

function showError(message) {
  if (!pending) return;
  pending.thinkingEl.remove();
  appendMessage("assistant", `エラー: ${message}`);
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
    pending.thinkingEl = appendMessage("assistant thinking", "...");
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
  input.disabled = true;

  pending = { thinkingEl: appendMessage("assistant thinking", "..."), replyEl: null };

  try {
    const ws = await getSocket();
    ws.send(JSON.stringify({ action: "sendMessage", session_id: getSessionId(), message: text }));
    waitForServer();
  } catch (err) {
    showError(err.message);
  }
});
