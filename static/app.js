"use strict";

const state = {
  csrfToken: "",
  rooms: [],
  drafts: new Map(),
  quoteDrafts: new Map(),
  pendingQuote: null,
  activeRoomId: null,
  activeRoom: null,
  agents: [],
  busy: false,
  activeWorkId: null,
  activeWorkRoomId: null,
  stopRequested: false,
  messageSyncTimer: null,
  messageSyncRoomId: null,
  messageSyncLastId: 0,
  historyBefore: null,
  hasMore: false,
  roomDialogMode: "create",
  dialogRoomId: null,
  deletingRoomIds: new Set(),
  agentDialogMode: "create",
  dialogAgentId: null,
  mentionStart: null,
};

const ACTIVE_ROOM_STORAGE_KEY = "chatroom.activeRoomId";

const ui = {
  app: document.getElementById("app"),
  appError: document.getElementById("appError"),
  sidebar: document.getElementById("sidebar"),
  roomList: document.getElementById("roomList"),
  newRoomButton: document.getElementById("newRoomButton"),
  welcomeNewButton: document.getElementById("welcomeNewButton"),
  welcomeView: document.getElementById("welcomeView"),
  conversationView: document.getElementById("conversationView"),
  conversationTitle: document.getElementById("conversationTitle"),
  mobileMenuButton: document.getElementById("mobileMenuButton"),
  agentList: document.getElementById("agentList"),
  newAgentButton: document.getElementById("newAgentButton"),
  loadOlderButton: document.getElementById("loadOlderButton"),
  messages: document.getElementById("messages"),
  streamError: document.getElementById("streamError"),
  composerNote: document.getElementById("composerNote"),
  composeForm: document.getElementById("composeForm"),
  quoteDraft: document.getElementById("quoteDraft"),
  quoteDraftAuthor: document.getElementById("quoteDraftAuthor"),
  quoteDraftText: document.getElementById("quoteDraftText"),
  clearQuoteButton: document.getElementById("clearQuoteButton"),
  messageInput: document.getElementById("messageInput"),
  mentionMenu: document.getElementById("mentionMenu"),
  stopButton: document.getElementById("stopButton"),
  sendButton: document.getElementById("sendButton"),
  roomDialog: document.getElementById("roomDialog"),
  roomForm: document.getElementById("roomForm"),
  roomDialogTitle: document.getElementById("roomDialogTitle"),
  roomNameInput: document.getElementById("roomNameInput"),
  maxAgentFanoutInput: document.getElementById("maxAgentFanoutInput"),
  maxAgentChatTurnsInput: document.getElementById("maxAgentChatTurnsInput"),
  roomDialogError: document.getElementById("roomDialogError"),
  saveRoomButton: document.getElementById("saveRoomButton"),
  cancelRoomButton: document.getElementById("cancelRoomButton"),
  agentDialog: document.getElementById("agentDialog"),
  agentForm: document.getElementById("agentForm"),
  agentDialogTitle: document.getElementById("agentDialogTitle"),
  agentNameInput: document.getElementById("agentNameInput"),
  agentRuntimeInput: document.getElementById("agentRuntimeInput"),
  agentRuntimeHelp: document.getElementById("agentRuntimeHelp"),
  agentModelInput: document.getElementById("agentModelInput"),
  agentModelHelp: document.getElementById("agentModelHelp"),
  agentReasoningEffortInput: document.getElementById("agentReasoningEffortInput"),
  agentReasoningEffortHelp: document.getElementById("agentReasoningEffortHelp"),
  agentSandboxField: document.getElementById("agentSandboxField"),
  agentSandboxInput: document.getElementById("agentSandboxInput"),
  agentSandboxHelp: document.getElementById("agentSandboxHelp"),
  agentApprovalField: document.getElementById("agentApprovalField"),
  agentApprovalInput: document.getElementById("agentApprovalInput"),
  agentApprovalHelp: document.getElementById("agentApprovalHelp"),
  agentDialogError: document.getElementById("agentDialogError"),
  saveAgentButton: document.getElementById("saveAgentButton"),
  cancelAgentButton: document.getElementById("cancelAgentButton"),
};

async function request(path, options) {
  const settings = options || {};
  const method = settings.method || "GET";
  const headers = new Headers(settings.headers || {});
  if (settings.body !== undefined) {
    headers.set("Content-Type", "application/json");
  }
  if (method !== "GET" && state.csrfToken) {
    headers.set("X-CSRF-Token", state.csrfToken);
  }
  const response = await fetch(path, {
    ...settings,
    method,
    headers,
    credentials: "same-origin",
    cache: "no-store",
  });
  if (response.status === 204) {
    return null;
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(typeof data.error === "string" ? data.error : "The request could not be completed.");
  }
  return data;
}

function createWorkId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function getSavedActiveRoomId(rooms) {
  try {
    const savedId = window.localStorage.getItem(ACTIVE_ROOM_STORAGE_KEY);
    return rooms.some((room) => room.id === savedId) ? savedId : null;
  } catch (error) {
    console.warn("Could not read the saved chatroom selection.");
    return null;
  }
}

function saveActiveRoomId(roomId) {
  try {
    window.localStorage.setItem(ACTIVE_ROOM_STORAGE_KEY, roomId);
  } catch (error) {
    console.warn("Could not save the selected chatroom.");
  }
}

function showApp(csrfToken) {
  state.csrfToken = csrfToken;
  ui.app.hidden = false;
}

async function initialize() {
  try {
    const session = await request("/api/session");
    showApp(session.csrfToken);
    await refreshRooms();
  } catch (error) {
    ui.app.hidden = false;
    ui.appError.textContent = error.message || "The server could not be reached. Refresh the page to try again.";
    ui.appError.hidden = false;
  }
}

async function refreshRooms() {
  const result = await request("/api/rooms");
  state.rooms = result.rooms;
  renderRooms();
  const activeExists = state.rooms.some((room) => room.id === state.activeRoomId);
  if (!activeExists) {
    state.activeRoomId = null;
    state.activeRoom = null;
    state.agents = [];
    state.pendingQuote = null;
    state.quoteDrafts.clear();
    renderQuoteDraft();
  }
  if (state.activeRoomId) {
    showConversationHeader();
  } else if (state.rooms.length > 0) {
    await selectRoom(getSavedActiveRoomId(state.rooms) || state.rooms[0].id);
  } else {
    showWelcome();
  }
}

function renderRooms() {
  ui.roomList.replaceChildren();
  for (const room of state.rooms) {
    const row = document.createElement("div");
    row.className = "room-row";
    row.dataset.roomId = room.id;
    if (room.id === state.activeRoomId) {
      row.classList.add("active");
    }

    const openButton = document.createElement("button");
    openButton.className = "room-open";
    openButton.type = "button";
    openButton.dataset.action = "open";
    openButton.setAttribute("aria-current", room.id === state.activeRoomId ? "page" : "false");
    const name = document.createElement("span");
    name.className = "room-name";
    name.textContent = room.name;
    openButton.append(name);

    const renameButton = document.createElement("button");
    renameButton.className = "room-action";
    renameButton.type = "button";
    renameButton.dataset.action = "rename";
    renameButton.setAttribute("aria-label", "Settings for " + room.name);
    renameButton.title = "Settings";
    renameButton.textContent = "✎";
    const deleteButton = document.createElement("button");
    deleteButton.className = "room-action delete-action";
    deleteButton.type = "button";
    deleteButton.dataset.action = "delete";
    deleteButton.setAttribute("aria-label", "Delete " + room.name);
    deleteButton.title = "Delete chatroom";
    deleteButton.textContent = "×";
    deleteButton.disabled = state.deletingRoomIds.has(room.id);
    row.append(openButton, renameButton, deleteButton);
    ui.roomList.append(row);
  }
}

function renderAgents() {
  ui.agentList.replaceChildren();
  if (state.agents.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty-members";
    empty.textContent = "No agents yet. Add one to start a conversation.";
    ui.agentList.append(empty);
    return;
  }
  for (const agent of state.agents) {
    const member = document.createElement("div");
    member.className = "agent-member";
    member.dataset.agentId = agent.id;
    const status = document.createElement("span");
    status.className = agent.hasSession ? "agent-status has-session" : "agent-status";
    status.setAttribute("aria-hidden", "true");
    const name = document.createElement("span");
    name.className = "member-name";
    name.textContent = agent.name;
    const runtime = document.createElement("span");
    runtime.className = "member-runtime";
    runtime.textContent = agent.runtime === "pi" ? "Pi" : "Codex";
    runtime.title = agent.model;
    const renameButton = document.createElement("button");
    renameButton.className = "member-action";
    renameButton.type = "button";
    renameButton.dataset.action = "rename";
    renameButton.setAttribute("aria-label", "Settings for " + agent.name);
    renameButton.title = "Agent settings";
    renameButton.textContent = "✎";
    const deleteButton = document.createElement("button");
    deleteButton.className = "member-action delete-action";
    deleteButton.type = "button";
    deleteButton.dataset.action = "delete";
    deleteButton.setAttribute("aria-label", "Remove " + agent.name);
    deleteButton.title = "Remove agent";
    deleteButton.textContent = "×";
    member.append(status, name, runtime, renameButton, deleteButton);
    ui.agentList.append(member);
  }
}

function showWelcome() {
  state.activeRoomId = null;
  state.activeRoom = null;
  state.agents = [];
  ui.welcomeView.hidden = false;
  ui.conversationView.hidden = true;
  ui.conversationTitle.textContent = "";
  ui.messages.replaceChildren();
  ui.agentList.replaceChildren();
  hideMentionMenu();
  renderRooms();
}

function showConversationHeader() {
  if (!state.activeRoom) {
    const room = state.rooms.find((item) => item.id === state.activeRoomId);
    if (room) {
      state.activeRoom = room;
    } else {
      showWelcome();
      return;
    }
  }
  ui.welcomeView.hidden = true;
  ui.conversationView.hidden = false;
  ui.conversationTitle.textContent = state.activeRoom.name;
  renderRooms();
  renderAgents();
  updateComposerAvailability();
}

async function selectRoom(roomId, options) {
  stopPendingMessageSync();
  const preserveScrollTop =
    options && Number.isFinite(options.preserveScrollTop) ? options.preserveScrollTop : null;
  if (state.activeRoomId && state.activeRoomId !== roomId) {
    state.drafts.set(state.activeRoomId, ui.messageInput.value);
    if (state.pendingQuote) {
      state.quoteDrafts.set(state.activeRoomId, state.pendingQuote);
    } else {
      state.quoteDrafts.delete(state.activeRoomId);
    }
  }
  state.activeRoomId = roomId;
  saveActiveRoomId(roomId);
  state.activeRoom = state.rooms.find((item) => item.id === roomId) || null;
  state.agents = [];
  state.pendingQuote = state.quoteDrafts.get(roomId) || null;
  ui.messageInput.value = state.drafts.get(roomId) || "";
  renderQuoteDraft();
  resizeComposer();
  hideMentionMenu();
  state.historyBefore = null;
  state.hasMore = false;
  ui.streamError.textContent = "";
  ui.streamError.classList.remove("stream-stopped");
  ui.messages.replaceChildren();
  ui.loadOlderButton.hidden = true;
  ui.sidebar.classList.remove("sidebar-open");
  renderRooms();
  showConversationHeader();
  try {
    const [roomResult, history] = await Promise.all([
      request("/api/rooms/" + encodeURIComponent(roomId)),
      request("/api/rooms/" + encodeURIComponent(roomId) + "/messages?limit=30"),
    ]);
    if (state.activeRoomId !== roomId) {
      return;
    }
    state.activeRoom = roomResult.room;
    state.agents = roomResult.agents;
    state.hasMore = history.hasMore;
    state.historyBefore = history.nextBefore;
    state.messageSyncLastId = history.messages.reduce(
      (latest, message) => Math.max(latest, Number(message.id) || 0),
      0,
    );
    setActiveWorkForRoom(roomId, history.activeWorkIds);
    showConversationHeader();
    for (const message of history.messages) {
      ui.messages.append(createMessageCard(message));
    }
    ui.loadOlderButton.hidden = !state.hasMore;
    if (preserveScrollTop === null) {
      scrollToLatest();
    } else {
      ui.messages.scrollTop = preserveScrollTop;
    }
    updateComposerAvailability();
    if (
      !state.busy &&
      (history.messages.some((message) => message.status === "pending") ||
        (Array.isArray(history.activeWorkIds) && history.activeWorkIds.length > 0))
    ) {
      startPendingMessageSync(roomId);
    }
  } catch (error) {
    if (state.activeRoomId === roomId) {
      ui.streamError.textContent = error.message;
    }
  }
}

function createMessageCard(message) {
  const card = document.createElement("article");
  card.className = "message-card " + (message.role === "user" ? "from-user" : "from-agent");
  if (message.quote) {
    card.classList.add("has-quote");
  }
  if (message.id !== undefined) {
    card.dataset.messageId = String(message.id);
  }
  card.dataset.status = message.status || "complete";
  if (message.status === "error") {
    card.classList.add("message-failed");
  }
  if (message.agentId) {
    card.dataset.agentId = message.agentId;
  }
  const label = document.createElement("div");
  label.className = "message-label";
  label.textContent = message.authorName || (message.role === "user" ? "You" : "Agent");
  card.append(label);
  if (message.quote) {
    card.append(createQuotedMessage(message.quote));
  }
  const bubble = document.createElement("div");
  bubble.className = "message-bubble";
  bubble.textContent = message.content || (message.status === "pending" ? "Thinking…" : "");
  card.append(bubble);
  if (message.status === "stopped") {
    addStoppedMessageNote(card);
  }
  if (message.status === "complete") {
    addQuoteControl(card);
  }
  return card;
}

function createQuotedMessage(quote) {
  const reference = document.createElement("blockquote");
  reference.className = "quoted-message";
  const author = document.createElement("div");
  author.className = "quoted-message-author";
  author.textContent = quote.authorName || "Earlier message";
  const content = document.createElement("div");
  content.className = "quoted-message-content";
  content.textContent = quote.content || "";
  reference.append(author, content);
  return reference;
}

function addQuoteControl(card) {
  if (card.querySelector(".quote-message-button") || !card.dataset.messageId) {
    return;
  }
  const actions = document.createElement("div");
  actions.className = "message-actions";
  const button = document.createElement("button");
  button.className = "quote-message-button";
  button.type = "button";
  button.dataset.action = "quote-message";
  button.disabled = state.busy;
  button.textContent = "Quote";
  actions.append(button);
  card.append(actions);
}

function addStoppedMessageNote(card) {
  if (card.querySelector(".message-stopped-note")) {
    return;
  }
  const note = document.createElement("p");
  note.className = "message-stopped-note";
  note.textContent = "Stopped";
  card.classList.remove("message-failed");
  card.classList.add("message-stopped");
  card.dataset.status = "stopped";
  card.append(note);
}

function setActiveWorkForRoom(roomId, activeWorkIds) {
  const workIds = Array.isArray(activeWorkIds)
    ? activeWorkIds.filter((workId) => typeof workId === "string")
    : [];
  if (
    state.activeWorkRoomId === roomId &&
    state.activeWorkId &&
    workIds.includes(state.activeWorkId)
  ) {
    return;
  }
  if (workIds.length > 0) {
    state.activeWorkId = workIds[0];
    state.activeWorkRoomId = roomId;
    state.stopRequested = false;
  } else if (state.activeWorkRoomId === roomId && !state.busy) {
    state.activeWorkId = null;
    state.activeWorkRoomId = null;
    state.stopRequested = false;
  }
}

function stopPendingMessageSync() {
  if (state.messageSyncTimer !== null) {
    window.clearTimeout(state.messageSyncTimer);
  }
  state.messageSyncTimer = null;
  state.messageSyncRoomId = null;
  state.messageSyncLastId = 0;
}

function schedulePendingMessageSync(roomId, delay) {
  if (state.messageSyncRoomId !== roomId || state.messageSyncTimer !== null) {
    return;
  }
  state.messageSyncTimer = window.setTimeout(() => {
    state.messageSyncTimer = null;
    syncPendingMessages(roomId);
  }, delay);
}

function startPendingMessageSync(roomId) {
  stopPendingMessageSync();
  state.messageSyncRoomId = roomId;
  syncPendingMessages(roomId);
}

function updateMessageCardFromHistory(card, message) {
  const status = message.status || "complete";
  const bubble = card.querySelector(".message-bubble");
  const content = message.content || (status === "pending" ? "Thinking…" : "");
  if (bubble && bubble.textContent !== content) {
    bubble.textContent = content;
  }
  card.dataset.status = status;
  card.classList.toggle("message-failed", status === "error");
  if (status === "stopped") {
    addStoppedMessageNote(card);
  } else if (status === "complete") {
    card.classList.remove("message-stopped");
    const stoppedNote = card.querySelector(".message-stopped-note");
    if (stoppedNote) {
      stoppedNote.remove();
    }
    addQuoteControl(card);
  }
}

function insertMessageCardInOrder(card) {
  const messageId = Number(card.dataset.messageId);
  const nextCard = [...ui.messages.querySelectorAll(".message-card")].find(
    (item) => Number(item.dataset.messageId) > messageId,
  );
  if (nextCard) {
    ui.messages.insertBefore(card, nextCard);
  } else {
    ui.messages.append(card);
  }
}

async function syncPendingMessages(roomId) {
  if (state.messageSyncRoomId !== roomId) {
    return;
  }
  if (state.activeRoomId !== roomId || state.busy) {
    stopPendingMessageSync();
    return;
  }
  try {
    const result = await request(
      "/api/rooms/" + encodeURIComponent(roomId) + "/messages?limit=30",
    );
    if (
      state.messageSyncRoomId !== roomId ||
      state.activeRoomId !== roomId ||
      state.busy
    ) {
      return;
    }
    setActiveWorkForRoom(roomId, result.activeWorkIds);
    const followLatest = isMessagesNearBottom();
    const cardsById = new Map(
      [...ui.messages.querySelectorAll(".message-card")].map((card) => [
        card.dataset.messageId,
        card,
      ]),
    );
    for (const message of result.messages) {
      const messageId = String(message.id);
      const existingCard = cardsById.get(messageId);
      if (existingCard) {
        updateMessageCardFromHistory(existingCard, message);
      } else if (Number(message.id) > state.messageSyncLastId) {
        const card = createMessageCard(message);
        insertMessageCardInOrder(card);
        cardsById.set(messageId, card);
      }
      state.messageSyncLastId = Math.max(
        state.messageSyncLastId,
        Number(message.id) || 0,
      );
    }
    if (followLatest) {
      scrollToLatest();
    }
    updateComposerAvailability();
    const hasPendingMessages = result.messages.some(
      (message) => message.status === "pending",
    );
    const hasActiveWork =
      Array.isArray(result.activeWorkIds) && result.activeWorkIds.length > 0;
    if (hasPendingMessages || hasActiveWork) {
      schedulePendingMessageSync(roomId, 800);
    } else {
      stopPendingMessageSync();
      updateComposerAvailability();
    }
  } catch (error) {
    schedulePendingMessageSync(roomId, 1500);
  }
}

function renderQuoteDraft() {
  const quote = state.pendingQuote;
  ui.quoteDraft.hidden = !quote;
  if (!quote) {
    ui.quoteDraftAuthor.textContent = "";
    ui.quoteDraftText.textContent = "";
    ui.clearQuoteButton.disabled = true;
    return;
  }
  ui.quoteDraftAuthor.textContent = quote.authorName || "Earlier message";
  ui.quoteDraftText.textContent = quote.content || "";
  ui.clearQuoteButton.disabled = state.busy;
}

function selectMessageQuote(card) {
  if (!state.activeRoomId) {
    return;
  }
  const messageId = Number(card.dataset.messageId);
  const label = card.querySelector(".message-label");
  const bubble = card.querySelector(".message-bubble");
  if (!Number.isSafeInteger(messageId) || messageId < 1 || !label || !bubble) {
    return;
  }
  state.pendingQuote = {
    id: messageId,
    authorName: label.textContent || "Earlier message",
    content: bubble.textContent || "",
  };
  state.quoteDrafts.set(state.activeRoomId, state.pendingQuote);
  renderQuoteDraft();
  ui.messageInput.focus();
}

function scrollToLatest() {
  ui.messages.scrollTop = ui.messages.scrollHeight;
}

function isMessagesNearBottom() {
  return ui.messages.scrollHeight - ui.messages.scrollTop - ui.messages.clientHeight <= 48;
}

function flushAssistantOutput(entry) {
  if (entry.frameId !== null) {
    cancelAnimationFrame(entry.frameId);
    entry.frameId = null;
  }
  const text = entry.pendingChunks.join("");
  entry.pendingChunks.length = 0;
  if (!text || !entry.bubble.isConnected) {
    return;
  }
  const shouldFollowLatest = isMessagesNearBottom();
  if (!entry.textNode) {
    entry.bubble.replaceChildren();
    entry.textNode = document.createTextNode("");
    entry.bubble.append(entry.textNode);
  }
  entry.textNode.appendData(text);
  if (shouldFollowLatest) {
    scrollToLatest();
  }
}

function queueAssistantOutput(entry, text) {
  entry.pendingChunks.push(text);
  if (entry.frameId !== null) {
    return;
  }
  entry.frameId = requestAnimationFrame(() => {
    entry.frameId = null;
    flushAssistantOutput(entry);
  });
}

async function loadOlderMessages() {
  if (!state.hasMore || !state.historyBefore || !state.activeRoomId) {
    return;
  }
  const roomId = state.activeRoomId;
  const previousHeight = ui.messages.scrollHeight;
  const result = await request(
    "/api/rooms/" +
      encodeURIComponent(roomId) +
      "/messages?limit=30&before=" +
      encodeURIComponent(String(state.historyBefore)),
  );
  if (state.activeRoomId !== roomId) {
    return;
  }
  const olderCards = document.createDocumentFragment();
  for (const message of result.messages) {
    olderCards.append(createMessageCard(message));
  }
  ui.messages.prepend(olderCards);
  state.historyBefore = result.nextBefore;
  state.hasMore = result.hasMore;
  ui.loadOlderButton.hidden = !state.hasMore;
  ui.messages.scrollTop = ui.messages.scrollHeight - previousHeight;
}

function openRoomDialog(mode, room) {
  state.roomDialogMode = mode;
  state.dialogRoomId = room ? room.id : null;
  ui.roomDialogError.textContent = "";
  ui.roomDialogTitle.textContent = mode === "create" ? "Create a chatroom" : "Chatroom settings";
  ui.saveRoomButton.textContent = mode === "create" ? "Create" : "Save";
  ui.roomNameInput.value = room ? room.name : "";
  ui.maxAgentFanoutInput.value = room ? room.maxAgentFanout : 4;
  ui.maxAgentChatTurnsInput.value = room ? room.maxAgentChatTurns : 8;
  ui.roomDialog.showModal();
  ui.roomNameInput.focus();
  ui.roomNameInput.select();
}

async function saveRoom(event) {
  event.preventDefault();
  ui.roomDialogError.textContent = "";
  ui.saveRoomButton.disabled = true;
  const name = ui.roomNameInput.value;
  const roomSettings = {
    name,
    maxAgentFanout: Number(ui.maxAgentFanoutInput.value),
    maxAgentChatTurns: Number(ui.maxAgentChatTurnsInput.value),
  };
  try {
    if (state.roomDialogMode === "create") {
      const result = await request("/api/rooms", {
        method: "POST",
        body: JSON.stringify(roomSettings),
      });
      ui.roomDialog.close();
      await refreshRooms();
      await selectRoom(result.room.id);
    } else {
      const roomId = state.dialogRoomId;
      await request("/api/rooms/" + encodeURIComponent(roomId), {
        method: "PATCH",
        body: JSON.stringify(roomSettings),
      });
      ui.roomDialog.close();
      await refreshRooms();
      if (roomId && state.activeRoomId === roomId) {
        await selectRoom(roomId);
      }
    }
  } catch (error) {
    ui.roomDialogError.textContent = error.message;
  } finally {
    ui.saveRoomButton.disabled = false;
  }
}

function openAgentDialog(mode, agent) {
  state.agentDialogMode = mode;
  state.dialogAgentId = agent ? agent.id : null;
  ui.agentDialogError.textContent = "";
  ui.agentDialogTitle.textContent = mode === "create" ? "Add an agent" : "Agent settings";
  ui.saveAgentButton.textContent = mode === "create" ? "Add agent" : "Save";
  ui.agentNameInput.value = agent ? agent.name : "";
  ui.agentRuntimeInput.value = agent ? agent.runtime : "codex";
  ui.agentModelInput.value = agent ? agent.model : "gpt-6-luna";
  ui.agentReasoningEffortInput.value = agent ? agent.reasoningEffort : "medium";
  ui.agentSandboxInput.value = agent ? agent.sandbox : "read-only";
  ui.agentApprovalInput.value = agent ? agent.askForApproval : "never";
  updateAgentRuntimeFields();
  ui.agentDialog.showModal();
  ui.agentNameInput.focus();
  ui.agentNameInput.select();
}

function updateAgentRuntimeFields() {
  const runtime = ui.agentRuntimeInput.value;
  const isPi = runtime === "pi";
  if (isPi && ui.agentModelInput.value === "gpt-6-luna") {
    ui.agentModelInput.value = "llm-gateway/gpt-6-luna";
  } else if (!isPi && ui.agentModelInput.value === "llm-gateway/gpt-6-luna") {
    ui.agentModelInput.value = "gpt-6-luna";
  }
  ui.agentRuntimeHelp.textContent = isPi
    ? "Pi uses its configured tools and can read, write, and run commands with your account permissions."
    : "Codex runs with the sandbox and approval mode configured below.";
  ui.agentModelHelp.textContent = isPi
    ? "Enter a Pi model ID; provider/model is supported."
    : "Enter a model ID supported by Codex.";
  ui.agentReasoningEffortHelp.textContent = isPi
    ? "This value is passed to Pi as its thinking level."
    : "Supported reasoning efforts depend on the selected model.";
  ui.agentSandboxHelp.textContent =
    "Read-only: no writes. Workspace write: edit files under the workspace. Danger full access: no sandbox restrictions.";
  ui.agentApprovalHelp.textContent =
    "Never: run without prompting. On request: ask before sensitive actions.";

  // Sandbox and approval only apply to the Codex runtime.
  ui.agentSandboxField.hidden = isPi;
  ui.agentApprovalField.hidden = isPi;

  for (const option of ui.agentReasoningEffortInput.options) {
    option.disabled = Boolean(option.dataset.runtime && option.dataset.runtime !== runtime);
  }
  if (ui.agentReasoningEffortInput.selectedOptions[0]?.disabled) {
    ui.agentReasoningEffortInput.value = "medium";
  }
}

async function saveAgent(event) {
  event.preventDefault();
  ui.agentDialogError.textContent = "";
  ui.saveAgentButton.disabled = true;
  const name = ui.agentNameInput.value;
  const agentSettings = {
    name,
    runtime: ui.agentRuntimeInput.value,
    model: ui.agentModelInput.value,
    reasoningEffort: ui.agentReasoningEffortInput.value,
    sandbox: ui.agentSandboxInput.value,
    askForApproval: ui.agentApprovalInput.value,
  };
  const roomId = state.activeRoomId;
  try {
    if (state.agentDialogMode === "create") {
      await request("/api/rooms/" + encodeURIComponent(roomId) + "/agents", {
        method: "POST",
        body: JSON.stringify(agentSettings),
      });
      ui.agentDialog.close();
    } else {
      await request("/api/agents/" + encodeURIComponent(state.dialogAgentId), {
        method: "PATCH",
        body: JSON.stringify(agentSettings),
      });
      ui.agentDialog.close();
    }
    await refreshRooms();
    if (state.activeRoomId === roomId) {
      await selectRoom(roomId);
    }
  } catch (error) {
    ui.agentDialogError.textContent = error.message;
  } finally {
    ui.saveAgentButton.disabled = false;
  }
}

async function deleteAgent(agent) {
  const confirmed = window.confirm(
    "Remove “" +
      agent.name +
      "” and delete its saved session? Existing messages in this chatroom will stay.",
  );
  if (!confirmed) {
    return;
  }
  const roomId = state.activeRoomId;
  ui.streamError.textContent = "";
  try {
    await request("/api/agents/" + encodeURIComponent(agent.id), { method: "DELETE" });
    await refreshRooms();
    if (state.activeRoomId === roomId) {
      await selectRoom(roomId);
    }
  } catch (error) {
    ui.streamError.textContent = error.message;
  }
}

async function deleteRoom(room) {
  if (state.deletingRoomIds.has(room.id)) {
    return;
  }
  const confirmed = window.confirm(
    "Delete chatroom “" +
      room.name +
      "”? This permanently deletes " +
      room.messageCount +
      " messages, " +
      room.agentCount +
      " agents, and their saved sessions.",
  );
  if (!confirmed) {
    return;
  }

  state.deletingRoomIds.add(room.id);
  renderRooms();
  ui.appError.hidden = true;
  try {
    await request("/api/rooms/" + encodeURIComponent(room.id), { method: "DELETE" });
    state.drafts.delete(room.id);
    state.quoteDrafts.delete(room.id);
    await refreshRooms();
    ui.sidebar.classList.remove("sidebar-open");
  } catch (error) {
    ui.appError.textContent = error.message;
    ui.appError.hidden = false;
  } finally {
    state.deletingRoomIds.delete(room.id);
    renderRooms();
  }
}

async function handleRoomListClick(event) {
  if (!(event.target instanceof Element)) {
    return;
  }
  const actionButton = event.target.closest("button[data-action]");
  const row = event.target.closest(".room-row");
  if (!row) {
    return;
  }
  const room = state.rooms.find((item) => item.id === row.dataset.roomId);
  if (!room) {
    return;
  }
  if (actionButton && actionButton.dataset.action === "rename") {
    openRoomDialog("rename", room);
  } else if (actionButton && actionButton.dataset.action === "delete") {
    await deleteRoom(room);
  } else if (!actionButton || actionButton.dataset.action === "open") {
    await selectRoom(room.id);
  }
}

async function handleAgentListClick(event) {
  if (!(event.target instanceof Element)) {
    return;
  }
  const actionButton = event.target.closest("button[data-action]");
  const member = event.target.closest(".agent-member");
  if (!actionButton || !member) {
    return;
  }
  const agent = state.agents.find((item) => item.id === member.dataset.agentId);
  if (!agent) {
    return;
  }
  if (actionButton.dataset.action === "rename") {
    openAgentDialog("rename", agent);
  } else if (actionButton.dataset.action === "delete") {
    await deleteAgent(agent);
  }
}

async function consumeEventStream(response, onEvent) {
  if (!response.body) {
    throw new Error("Streaming is not available in this browser.");
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let pending = "";
  function consumeBlock(block) {
    const data = block
      .split("\n")
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).trimStart())
      .join("\n");
    if (!data) {
      return;
    }
    try {
      onEvent(JSON.parse(data));
    } catch (_error) {
      return;
    }
  }
  while (true) {
    const result = await reader.read();
    pending += decoder.decode(result.value || new Uint8Array(), { stream: !result.done });
    let boundary = pending.indexOf("\n\n");
    while (boundary >= 0) {
      consumeBlock(pending.slice(0, boundary));
      pending = pending.slice(boundary + 2);
      boundary = pending.indexOf("\n\n");
    }
    if (result.done) {
      break;
    }
  }
  if (pending.trim()) {
    consumeBlock(pending);
  }
}

async function sendMessage(event) {
  event.preventDefault();
  if (
    state.busy ||
    (state.activeWorkId && state.activeWorkRoomId === state.activeRoomId) ||
    !state.activeRoomId ||
    state.agents.length === 0
  ) {
    return;
  }
  const message = ui.messageInput.value;
  if (!message.trim()) {
    return;
  }
  const roomId = state.activeRoomId;
  const quote = state.pendingQuote;
  hideMentionMenu();
  ui.messageInput.value = "";
  state.drafts.set(roomId, "");
  resizeComposer();
  const payload = { message };
  if (quote) {
    payload.quoteMessageId = quote.id;
  }
  await submitAgentMessage(roomId, payload, message, "You", message, quote);
}

async function stopAgentWork() {
  const roomId = state.activeWorkRoomId;
  const workId = state.activeWorkId;
  if (!roomId || !workId || state.stopRequested) {
    return;
  }
  state.stopRequested = true;
  updateComposerAvailability();
  try {
    const result = await request(
      "/api/rooms/" + encodeURIComponent(roomId) + "/work/" + encodeURIComponent(workId) + "/stop",
      { method: "POST", body: "{}" },
    );
    if (!result.stopping) {
      state.stopRequested = false;
      updateComposerAvailability();
    }
  } catch (error) {
    if (state.activeWorkId === workId) {
      state.stopRequested = false;
      ui.streamError.classList.remove("stream-stopped");
      ui.streamError.textContent = error.message;
      updateComposerAvailability();
    }
  }
}

async function submitAgentMessage(roomId, payload, userContent, userAuthorName, restoreDraft, userQuote) {
  if (
    state.busy ||
    (state.activeWorkId && state.activeWorkRoomId === roomId) ||
    state.activeRoomId !== roomId ||
    state.agents.length === 0
  ) {
    return;
  }
  state.busy = true;
  state.activeWorkId = null;
  state.activeWorkRoomId = null;
  state.stopRequested = false;
  ui.streamError.textContent = "";
  ui.streamError.classList.remove("stream-stopped");
  updateComposerAvailability();
  const workId = createWorkId();
  const assistantCards = new Map();
  const startedIds = new Set();
  const completedIds = new Set();
  let userMessageAdded = false;
  let completed = false;
  let requestAccepted = false;

  try {
    const response = await fetch("/api/rooms/" + encodeURIComponent(roomId) + "/messages", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": state.csrfToken,
      },
      credentials: "same-origin",
      cache: "no-store",
      body: JSON.stringify({ ...payload, workId }),
    });
    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      throw new Error(typeof errorData.error === "string" ? errorData.error : "The request could not be completed.");
    }
    requestAccepted = true;
    if (userQuote) {
      if (state.quoteDrafts.get(roomId)?.id === userQuote.id) {
        state.quoteDrafts.delete(roomId);
      }
      if (state.activeRoomId === roomId && state.pendingQuote?.id === userQuote.id) {
        state.pendingQuote = null;
        renderQuoteDraft();
      }
    }
    await consumeEventStream(response, (eventData) => {
      if (eventData.type === "work_started") {
        if (eventData.workId === workId) {
          state.activeWorkId = eventData.workId;
          state.activeWorkRoomId = roomId;
          updateComposerAvailability();
        }
        return;
      }
      const assistantId = String(eventData.assistantId || "");
      if (eventData.type === "started") {
        completed = false;
        startedIds.add(assistantId);
        if (state.activeRoomId === roomId) {
          if (!userMessageAdded) {
            ui.messages.append(
              createMessageCard({
                id: eventData.userMessageId,
                role: "user",
                authorName: eventData.userAuthorName || userAuthorName,
                content: userContent,
                quote: userQuote,
                status: "complete",
              }),
            );
            userMessageAdded = true;
          }
          const card = createMessageCard({
            id: eventData.assistantId,
            agentId: eventData.agentId,
            role: "assistant",
            authorName: eventData.agentName,
            content: "",
            quote: eventData.quote || null,
            status: "pending",
          });
          assistantCards.set(assistantId, {
            card,
            bubble: card.querySelector(".message-bubble"),
            agentId: eventData.agentId,
            pendingChunks: [],
            frameId: null,
            textNode: null,
          });
          ui.messages.append(card);
          scrollToLatest();
        }
      } else if (eventData.type === "delta" && typeof eventData.text === "string") {
        const entry = assistantCards.get(assistantId);
        if (state.activeRoomId === roomId && entry && entry.bubble.isConnected) {
          queueAssistantOutput(entry, eventData.text);
        }
      } else if (eventData.type === "done") {
        completedIds.add(assistantId);
        const entry = assistantCards.get(assistantId);
        if (state.activeRoomId === roomId && entry) {
          flushAssistantOutput(entry);
          entry.card.classList.remove("message-failed");
          entry.card.dataset.status = "complete";
          addQuoteControl(entry.card);
        }
        completed = startedIds.size > 0 && completedIds.size === startedIds.size;
      } else if (eventData.type === "error") {
        completedIds.add(assistantId);
        if (state.activeRoomId === roomId) {
          ui.streamError.textContent = eventData.message;
          const entry = assistantCards.get(assistantId);
          if (entry) {
            flushAssistantOutput(entry);
            entry.card.classList.add("message-failed");
            entry.card.dataset.status = "error";
            if (entry.bubble.textContent === "Thinking…") {
              entry.bubble.textContent = eventData.message;
            }
          }
        }
        completed = startedIds.size > 0 && completedIds.size === startedIds.size;
      } else if (eventData.type === "stopped") {
        completedIds.add(assistantId);
        const entry = assistantCards.get(assistantId);
        if (entry) {
          flushAssistantOutput(entry);
          if (entry.bubble.textContent === "Thinking…") {
            entry.bubble.textContent = "Stopped by you.";
          }
          addStoppedMessageNote(entry.card);
        }
        completed = startedIds.size > 0 && completedIds.size === startedIds.size;
      } else if (eventData.type === "work_stopped") {
        if (state.activeRoomId === roomId) {
          ui.streamError.classList.add("stream-stopped");
          ui.streamError.textContent = "Agent work stopped.";
        }
        completed = startedIds.size === completedIds.size;
      } else if (eventData.type === "notice" && typeof eventData.message === "string") {
        if (state.activeRoomId === roomId) {
          ui.streamError.textContent = eventData.message;
        }
      }
    });
    if (!completed && state.activeRoomId === roomId && !ui.streamError.textContent) {
      ui.streamError.textContent = "The connection ended before the reply was saved.";
    }
  } catch (error) {
    if (state.activeRoomId === roomId) {
      ui.streamError.textContent = error.message;
      if (!requestAccepted && restoreDraft !== null && !ui.messageInput.value) {
        ui.messageInput.value = restoreDraft;
        state.drafts.set(roomId, restoreDraft);
        resizeComposer();
      }
    }
  } finally {
    state.busy = false;
    if (state.activeWorkId === workId || state.activeWorkRoomId === roomId) {
      state.activeWorkId = null;
      state.activeWorkRoomId = null;
      state.stopRequested = false;
    }
    updateComposerAvailability();
    for (const entry of assistantCards.values()) {
      flushAssistantOutput(entry);
    }
    const allStreamCardsVisible =
      assistantCards.size === startedIds.size &&
      [...assistantCards.values()].every((entry) => entry.bubble.isConnected);
    const preserveScrollTop =
      state.activeRoomId === roomId && !isMessagesNearBottom() ? ui.messages.scrollTop : null;
    if (state.activeRoomId === roomId && (!completed || !allStreamCardsVisible)) {
      await selectRoom(
        roomId,
        preserveScrollTop === null ? undefined : { preserveScrollTop },
      );
    }
    refreshRooms().catch(() => {});
  }
}

function updateComposerAvailability() {
  const hasRoom = Boolean(state.activeRoomId);
  const hasAgents = state.agents.length > 0;
  const roomHasActiveWork =
    Boolean(state.activeWorkId) && state.activeWorkRoomId === state.activeRoomId;
  const roomIsBusy = state.busy || roomHasActiveWork;
  const maxAgentFanout = state.activeRoom?.maxAgentFanout ?? 4;
  const maxAgentChatTurns = state.activeRoom?.maxAgentChatTurns ?? 8;
  const canStop = roomHasActiveWork;
  ui.messageInput.disabled = roomIsBusy || !hasRoom;
  ui.sendButton.disabled = roomIsBusy || !hasRoom || !hasAgents;
  ui.sendButton.hidden = canStop;
  ui.stopButton.hidden = !canStop;
  ui.stopButton.disabled = state.stopRequested;
  ui.stopButton.textContent = state.stopRequested ? "Stopping…" : "Stop";
  ui.clearQuoteButton.disabled = roomIsBusy || !state.pendingQuote;
  const followupNote =
    maxAgentChatTurns === 0
      ? "Agent follow-ups are disabled."
      : "Each user message can trigger up to " + maxAgentChatTurns + " agent follow-up replies.";
  ui.composerNote.textContent =
    canStop
      ? state.stopRequested
        ? "Stopping agent work…"
        : "Agents are working. Stop to cancel this message and its follow-ups."
      : "Mention up to " +
        maxAgentFanout +
        " agents with @name. " +
        followupNote +
        " Enter to send; Shift+Enter for a new line.";
  for (const button of ui.messages.querySelectorAll(".quote-message-button")) {
    button.disabled = roomIsBusy;
  }
  ui.messageInput.placeholder = hasAgents ? "Type @ to choose agents" : "Add an agent to this room first";
}

function resizeComposer() {
  ui.messageInput.style.height = "auto";
  ui.messageInput.style.height = Math.min(ui.messageInput.scrollHeight, 180) + "px";
}

function hideMentionMenu() {
  ui.mentionMenu.hidden = true;
  ui.mentionMenu.replaceChildren();
  state.mentionStart = null;
}

function updateMentionMenu() {
  const cursor = ui.messageInput.selectionStart;
  const preceding = ui.messageInput.value.slice(0, cursor);
  const at = preceding.lastIndexOf("@");
  if (at < 0 || preceding.slice(at).includes("\n")) {
    hideMentionMenu();
    return;
  }
  const beforeAt = preceding[at - 1] || "";
  if (beforeAt && /[\p{L}\p{N}_@]/u.test(beforeAt)) {
    hideMentionMenu();
    return;
  }
  const partial = preceding.slice(at + 1).trimStart().toLocaleLowerCase();
  const matches = state.agents.filter((agent) => agent.name.toLocaleLowerCase().startsWith(partial));
  if (matches.length === 0) {
    hideMentionMenu();
    return;
  }
  state.mentionStart = { at, cursor };
  ui.mentionMenu.replaceChildren();
  for (const agent of matches.slice(0, 8)) {
    const option = document.createElement("button");
    option.className = "mention-option";
    option.type = "button";
    option.setAttribute("role", "option");
    option.textContent = agent.name;
    option.dataset.agentId = agent.id;
    ui.mentionMenu.append(option);
  }
  ui.mentionMenu.hidden = false;
}

function chooseMention(agentId) {
  const agent = state.agents.find((item) => item.id === agentId);
  if (!agent || !state.mentionStart) {
    hideMentionMenu();
    return;
  }
  const { at, cursor } = state.mentionStart;
  const value = ui.messageInput.value;
  const mention = "@" + agent.name + " ";
  ui.messageInput.value = value.slice(0, at) + mention + value.slice(cursor);
  if (state.activeRoomId) {
    state.drafts.set(state.activeRoomId, ui.messageInput.value);
  }
  const nextCursor = at + mention.length;
  ui.messageInput.focus();
  ui.messageInput.setSelectionRange(nextCursor, nextCursor);
  hideMentionMenu();
  resizeComposer();
}

ui.newRoomButton.addEventListener("click", () => openRoomDialog("create", null));
ui.welcomeNewButton.addEventListener("click", () => openRoomDialog("create", null));
ui.roomList.addEventListener("click", (event) => {
  handleRoomListClick(event).catch((error) => {
    ui.streamError.textContent = error.message;
  });
});
ui.roomForm.addEventListener("submit", saveRoom);
ui.cancelRoomButton.addEventListener("click", () => ui.roomDialog.close());
ui.newAgentButton.addEventListener("click", () => openAgentDialog("create", null));
ui.agentList.addEventListener("click", (event) => {
  handleAgentListClick(event).catch((error) => {
    ui.streamError.textContent = error.message;
  });
});
ui.agentForm.addEventListener("submit", saveAgent);
ui.agentRuntimeInput.addEventListener("change", updateAgentRuntimeFields);
ui.cancelAgentButton.addEventListener("click", () => ui.agentDialog.close());
ui.loadOlderButton.addEventListener("click", () => {
  loadOlderMessages().catch((error) => {
    ui.streamError.textContent = error.message;
  });
});
ui.composeForm.addEventListener("submit", sendMessage);
ui.stopButton.addEventListener("click", stopAgentWork);
ui.clearQuoteButton.addEventListener("click", () => {
  if (!state.activeRoomId) {
    return;
  }
  state.pendingQuote = null;
  state.quoteDrafts.delete(state.activeRoomId);
  renderQuoteDraft();
  ui.messageInput.focus();
});
ui.messageInput.addEventListener("input", () => {
  if (state.activeRoomId) {
    state.drafts.set(state.activeRoomId, ui.messageInput.value);
  }
  resizeComposer();
  updateMentionMenu();
});
ui.messageInput.addEventListener("click", updateMentionMenu);
ui.messageInput.addEventListener("keyup", updateMentionMenu);
ui.messageInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !ui.mentionMenu.hidden) {
    const firstOption = ui.mentionMenu.querySelector("[data-agent-id]");
    if (firstOption) {
      event.preventDefault();
      chooseMention(firstOption.dataset.agentId);
      return;
    }
  }
  if (event.key === "Escape") {
    hideMentionMenu();
    return;
  }
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    ui.composeForm.requestSubmit();
  }
});
ui.mentionMenu.addEventListener("mousedown", (event) => event.preventDefault());
ui.mentionMenu.addEventListener("click", (event) => {
  if (!(event.target instanceof Element)) {
    return;
  }
  const option = event.target.closest("[data-agent-id]");
  if (option) {
    chooseMention(option.dataset.agentId);
  }
});
ui.messages.addEventListener("click", (event) => {
  if (!(event.target instanceof Element)) {
    return;
  }
  const button = event.target.closest('button[data-action="quote-message"]');
  const card = button && button.closest(".message-card");
  if (button && card && card.dataset.status === "complete") {
    selectMessageQuote(card);
  }
});
ui.mobileMenuButton.addEventListener("click", () => ui.sidebar.classList.toggle("sidebar-open"));
for (const dialog of [ui.roomDialog, ui.agentDialog]) {
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) {
      dialog.close();
    }
  });
}

initialize();
