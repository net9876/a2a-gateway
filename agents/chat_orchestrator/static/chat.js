"use strict";
// Everything from the server is put on the page as text, never as HTML.
const $ = (id) => document.getElementById(id);
const STAGES = {
  finding: "Finding available agents. After an idle period this can take a minute.",
  choosing: "Choosing an agent.",
  sending: "Sending the request to",
  waiting: "Waiting for",
  saving: "Saving the answer.",
};
const ERRORS = {
  busy: "This chat is still working on the last message.",
  server_busy: "The chat is busy. Try again in a moment.",
  too_many_turns: "You have reached the hourly message limit.",
  too_many_chats: "Too many chats are working. Wait for one to finish.",
  invalid_note: "The note is empty or too long.",
  note_not_allowed: "A note cannot have numbers, IDs, payments, approvals or passwords.",
  too_many_notes: "You have reached the number of notes. Delete one first.",
  notes_unavailable: "Notes cannot be reached. Nothing was changed.",
  not_deleted: "The chat could not be deleted. Try again.",
  chat_full: "This chat is full. Start a new one.",
};
let current = null;
let timer = null;
let shown = "";

function element(tag, className, text) {
  const e = document.createElement(tag);
  if (className) e.className = className;
  if (text !== undefined) e.textContent = text;
  return e;
}

async function api(path, body, method) {
  const options = method ? { method } : body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  if (response.status === 401) {
    welcome("Your session has ended. Sign in to start again.");
    throw new Error("signed out");
  }
  const doc = await response.json();
  if (!response.ok) {
    const error = new Error(ERRORS[doc.error] || "The chat could not do that.");
    error.code = doc.error;
    throw error;
  }
  return doc;
}

function welcome(text) {
  clearTimeout(timer);
  $("app").hidden = $("new").hidden = $("logout").hidden = $("delete").hidden = $("notes-open").hidden = true;
  $("notes").close();
  $("notes-list").replaceChildren();
  $("user").textContent = "";
  if (text) $("welcome-text").textContent = text;
  $("welcome").hidden = false;
}

function evidence(item) {
  const box = element("div", "evidence");
  box.append(element("h2", "", `From the agent: ${item.name}`));
  if (item.data && typeof item.data === "object" && !Array.isArray(item.data)) {
    const list = element("dl");
    for (const [key, value] of Object.entries(item.data)) {
      list.append(element("dt", "", key.replaceAll("_", " ")));
      list.append(element("dd", "", typeof value === "object" ? JSON.stringify(value) : String(value)));
    }
    box.append(list);
  } else {
    box.append(element("p", "", typeof item.data === "string" ? item.data : JSON.stringify(item.data)));
  }
  return box;
}

function message(m) {
  const box = element("div", `message ${m.role} ${m.kind}`);
  if (m.agent) box.append(element("div", "who", `${m.agent.name} (${m.agent.alias})`));
  box.append(element("p", "", m.text));
  for (const item of m.evidence) box.append(evidence(item));
  if (m.agent && m.trace_id) box.append(element("div", "reference", `Trace ${m.trace_id}`));
  return box;
}

function failure(f) {
  const box = $("failure");
  box.replaceChildren();
  box.hidden = !f;
  if (!f) return;
  const notes = {
    again: "No agent worked on it, so it is safe to try again.",
    check: "Nothing is sent again: this only looks for the result.",
    may_repeat: "The agent may already have worked on it. Trying again can run it a second time.",
  };
  box.append(element("p", "", `${f.message} ${notes[f.retry]}`));
  const labels = { again: "Try again", check: "Check for the result", may_repeat: "Send it again" };
  const button = element("button", "", labels[f.retry]);
  button.type = "button";
  button.onclick = () => act(() => api(`/api/chats/${current}/retry`, {}));
  box.append(button, element("div", "reference", `Trace ${f.trace_id}`));
}

function show(chat) {
  if (chat.id !== current) return;
  const state = JSON.stringify(chat);
  if (state !== shown) {
    shown = state;
    $("log").replaceChildren(...chat.messages.map(message));
    $("log").scrollTop = $("log").scrollHeight;
    failure(chat.failure);
    const agent = chat.agent && ["sending", "waiting"].includes(chat.stage) ? ` ${chat.agent.name}.` : "";
    $("status").textContent = chat.stage ? STAGES[chat.stage] + agent : "";
    $("send").disabled = Boolean(chat.stage);
  }
  clearTimeout(timer);
  if (chat.stage) timer = setTimeout(poll, 1500);
}

async function poll() {
  const id = current;
  try {
    show(await api(`/api/chats/${id}`));
  } catch (error) {
    if (error.message === "signed out" || id !== current) return;
    $("status").textContent = "Connection lost. Trying again.";
    shown = "";
    timer = setTimeout(poll, 5000);
  }
}

async function act(call) {
  $("send").disabled = true;
  try {
    show(await call());
    await list();
    return true;
  } catch (error) {
    if (error.message !== "signed out") {
      $("status").textContent = error.code ? error.message : "The chat could not be reached. Try again.";
      $("send").disabled = false;
    }
    return false;
  }
}

async function list() {
  const { chats } = await api("/api/chats");
  $("chats").replaceChildren(...chats.map((c) => {
    const button = element("button", "", c.title);
    button.type = "button";
    button.setAttribute("aria-current", String(c.id === current));
    button.onclick = () => open(c.id);
    return button;
  }));
}

async function open(id) {
  current = id;
  shown = "";
  await act(() => api(`/api/chats/${id}`));
}

async function start() {
  let me;
  try {
    me = await api("/api/me");
  } catch {
    const failed = new URLSearchParams(location.search).get("sign_in") === "failed";
    welcome(failed ? "The sign-in did not work. Try again, or ask for access."
      : "Sign in to ask the agents of the MiniBank lab. The data is synthetic.");
    return;
  }
  $("user").textContent = me.name;
  $("app").hidden = $("new").hidden = $("logout").hidden = $("delete").hidden = false;
  $("notes-open").hidden = !me.notes;
  const { chats } = await api("/api/chats");
  await open(chats.length ? chats[0].id : (await api("/api/chats", {})).id);
}

// The same ID is used until the server has the message, so a repeated click cannot send it twice.
let draft = null;
$("form").onsubmit = async (event) => {
  event.preventDefault();
  const text = $("text").value.trim();
  if (!text || $("send").disabled) return;
  if (!draft || draft.text !== text || draft.chat !== current) {
    draft = { chat: current, text, id: Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("") };
  }
  const { id, chat } = draft;
  if (await act(() => api(`/api/chats/${chat}/messages`, { id, text }))) {
    draft = null;
    $("text").value = "";
  }
  $("text").focus();
};
$("text").onkeydown = (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("form").requestSubmit();
  }
};
$("new").onclick = async () => {
  try {
    await open((await api("/api/chats", {})).id);
  } catch (error) {
    if (error.message !== "signed out") $("status").textContent = error.message;
  }
};
$("delete").onclick = async () => {
  if (!confirm("Delete this chat? This cannot be undone.")) return;
  try {
    await api(`/api/chats/${current}`, undefined, "DELETE");
    const { chats } = await api("/api/chats");
    await open(chats.length ? chats[0].id : (await api("/api/chats", {})).id);
  } catch (error) {
    if (error.message !== "signed out") $("status").textContent = error.message;
  }
};

async function notes(call) {
  try {
    const found = (await call()).notes;
    $("notes-status").textContent = found.length ? "" : "No notes yet.";
    $("notes-list").replaceChildren(...found.map((n) => {
      const item = element("li", "", n.text);
      const until = new Date(n.expires).toLocaleDateString();
      const kind = n.sensitivity === "private" ? "Private. " : "";
      item.append(element("div", "reference", `${kind}Kept until ${until}`));
      const button = element("button", "", "Delete");
      button.type = "button";
      button.setAttribute("aria-label", `Delete note: ${n.text}`);
      button.onclick = () => notes(() => api(`/api/notes/${n.id}`, undefined, "DELETE"));
      item.append(button);
      return item;
    }));
    return true;
  } catch (error) {
    if (error.message !== "signed out") $("notes-status").textContent = error.message;
    return false;
  }
}
$("notes-open").onclick = () => {
  $("notes").showModal();
  notes(() => api("/api/notes"));
};
$("notes-close").onclick = () => $("notes").close();
$("notes-form").onsubmit = async (event) => {
  event.preventDefault();
  const body = {
    id: crypto.randomUUID().replaceAll("-", ""),
    text: $("note").value.trim(),
    sensitivity: $("note-private").checked ? "private" : "normal",
  };
  if (await notes(() => api("/api/notes", body))) $("notes-form").reset();
};
$("logout").onclick = async () => {
  await api("/logout", {}).catch(() => {});
  welcome("You are signed out.");
};
start();
