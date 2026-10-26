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
  sending: false,
  activeCount: 0,
  queuedCount: 0,
  stopRequested: false,
  eventSource: null,
  eventReconnectTimer: null,
  snapshotLoaded: false,
  pendingScrollTop: null,
  liveEntries: new Map(),
  activityTimer: null,
  readMarkers: new Map(),
  agentFilter: null,
  historyBefore: null,
  hasMore: false,
  roomDialogMode: "create",
  dialogRoomId: null,
  deletingRoomIds: new Set(),
  roomTemplates: null,
  agentDialogMode: "create",
  dialogAgentId: null,
  dialogAgentRuntime: null,
  dialogAgentInstructions: "",
  mentionStart: null,
  mentionActiveId: null,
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
  conversationSubtitle: document.getElementById("conversationSubtitle"),
  mobileMenuButton: document.getElementById("mobileMenuButton"),
  agentList: document.getElementById("agentList"),
  newAgentButton: document.getElementById("newAgentButton"),
  loadOlderButton: document.getElementById("loadOlderButton"),
  agentFilterBar: document.getElementById("agentFilterBar"),
  agentFilterText: document.getElementById("agentFilterText"),
  clearAgentFilterButton: document.getElementById("clearAgentFilterButton"),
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
  roomTemplateField: document.getElementById("roomTemplateField"),
  roomTemplateInput: document.getElementById("roomTemplateInput"),
  roomTemplateHelp: document.getElementById("roomTemplateHelp"),
  roomAgentsField: document.getElementById("roomAgentsField"),
  roomAgentList: document.getElementById("roomAgentList"),
  roomAddAgentButton: document.getElementById("roomAddAgentButton"),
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
  agentInstructionsInput: document.getElementById("agentInstructionsInput"),
  agentSessionInput: document.getElementById("agentSessionInput"),
  agentInstructionsParam: document.getElementById("agentInstructionsParam"),
  agentInstructionsHelp: document.getElementById("agentInstructionsHelp"),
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

// Room pages live at /rooms/<name>; room names are unique (case-insensitive).
function roomPath(room) {
  return "/rooms/" + encodeURIComponent(room.name);
}

function roomNameKey(name) {
  return name.toLowerCase();
}

function requestedRoomName() {
  const prefix = "/rooms/";
  const path = window.location.pathname;
  if (!path.startsWith(prefix) || path.length === prefix.length) {
    return null;
  }
  try {
    return decodeURIComponent(path.slice(prefix.length));
  } catch (_error) {
    return null;
  }
}

function findRoomByName(name) {
  const key = roomNameKey(name);
  return state.rooms.find((room) => roomNameKey(room.name) === key) || null;
}

function syncRoomUrl(mode) {
  if (mode === "none") {
    return;
  }
  const room = state.rooms.find((item) => item.id === state.activeRoomId) || state.activeRoom;
  const target = room && state.activeRoomId ? roomPath(room) : "/";
  if (window.location.pathname === target) {
    return;
  }
  if (mode === "push") {
    window.history.pushState(null, "", target);
  } else {
    window.history.replaceState(null, "", target);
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
    syncRoomUrl("replace");
  } else if (state.rooms.length > 0) {
    const requestedName = requestedRoomName();
    const requestedRoom = requestedName === null ? null : findRoomByName(requestedName);
    if (requestedName !== null && !requestedRoom) {
      ui.appError.textContent = "Chatroom “" + requestedName + "” was not found.";
      ui.appError.hidden = false;
    }
    const roomId =
      (requestedRoom && requestedRoom.id) || getSavedActiveRoomId(state.rooms) || state.rooms[0].id;
    await selectRoom(roomId, { history: "replace" });
  } else {
    showWelcome();
  }
}

async function openRoomFromLocation() {
  const name = requestedRoomName();
  const room = name === null ? null : findRoomByName(name);
  if (room && room.id !== state.activeRoomId) {
    await selectRoom(room.id, { history: "none" });
  } else if (!room) {
    syncRoomUrl("replace");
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
    const unread = isRoomOnScreen(room.id) ? 0 : Number(room.unreadCount) || 0;
    if (unread > 0) {
      row.classList.add("has-unread");
    }
    const status = roomStatus(room);
    if (status) {
      const badge = document.createElement("span");
      badge.className = "room-status";
      badge.dataset.kind = status.kind;
      badge.textContent = status.text;
      badge.title = status.title;
      openButton.append(badge);
    }
    if (unread > 0) {
      const count = document.createElement("span");
      count.className = "room-unread";
      count.textContent = unread > 99 ? "99+" : String(unread);
      count.title = unread + (unread === 1 ? " unread reply" : " unread replies");
      count.setAttribute("aria-label", count.title);
      openButton.append(count);
    }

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

// ---- sidebar room status ----

const ROOM_STATUS_POLL_MS = 4000;

function roomStatus(room) {
  const active = Number(room.activeCount) || 0;
  const queued = Math.min(Number(room.queuedCount) || 0, active);
  const running = active - queued;
  if (running > 0) {
    return {
      kind: "running",
      text: running + " running" + (queued ? " +" + queued : ""),
      title: running + " replies running" + (queued ? ", " + queued + " queued" : ""),
    };
  }
  if (queued > 0) {
    return { kind: "queued", text: queued + " queued", title: queued + " replies queued" };
  }
  if (room.lastReplyStatus === "error") {
    return { kind: "error", text: "failed", title: "The latest reply failed" };
  }
  return null;
}

// ---- unread tracking ----

function isRoomOnScreen(roomId) {
  return roomId === state.activeRoomId && document.visibilityState === "visible";
}

let readTimer = null;

function scheduleMarkRead() {
  if (readTimer !== null) {
    return;
  }
  readTimer = window.setTimeout(() => {
    readTimer = null;
    markActiveRoomRead();
  }, 400);
}

function markActiveRoomRead() {
  const roomId = state.activeRoomId;
  if (!roomId || !isRoomOnScreen(roomId) || !state.snapshotLoaded) {
    return;
  }
  // Read up to the newest finished reply, but never past a reply still running,
  // so a reply that finishes after you leave still counts as unread.
  let maxDone = 0;
  let minPending = Infinity;
  for (const card of ui.messages.querySelectorAll(".message-card")) {
    const id = Number(card.dataset.messageId) || 0;
    if (card.dataset.status === "pending") {
      minPending = Math.min(minPending, id);
    } else {
      maxDone = Math.max(maxDone, id);
    }
  }
  const marker = Math.min(maxDone, minPending - 1);
  const room = state.rooms.find((item) => item.id === roomId);
  if (marker <= (state.readMarkers.get(roomId) || 0)) {
    return;
  }
  state.readMarkers.set(roomId, marker);
  if (room && room.unreadCount) {
    room.unreadCount = 0;
    renderRooms();
  }
  request("/api/rooms/" + encodeURIComponent(roomId) + "/read", {
    method: "POST",
    body: JSON.stringify({ messageId: marker }),
  }).catch(() => state.readMarkers.delete(roomId));
}

async function refreshRoomStatus() {
  try {
    const result = await request("/api/rooms");
    const byId = new Map(result.rooms.map((room) => [room.id, room]));
    let changed = false;
    for (const room of state.rooms) {
      const fresh = byId.get(room.id);
      if (!fresh) {
        continue;
      }
      for (const key of ["activeCount", "queuedCount", "lastReplyStatus", "unreadCount"]) {
        if (room[key] !== fresh[key]) {
          room[key] = fresh[key];
          changed = true;
        }
      }
    }
    if (changed) {
      renderRooms();
    }
    scheduleMarkRead();
  } catch (_error) {
    // The next poll retries.
  }
}

function startRoomStatusPolling() {
  window.setInterval(() => {
    if (document.visibilityState === "visible" && state.rooms.length) {
      refreshRoomStatus();
    }
  }, ROOM_STATUS_POLL_MS);
}

function renderAgents() {
  ui.agentList.replaceChildren();
  if (state.agents.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty-members";
    empty.textContent = "No agents yet. Add one to start a conversation.";
    ui.agentList.append(empty);
    updateAgentFilterBar();
    return;
  }
  for (const agent of state.agents) {
    const member = document.createElement("div");
    member.className = "agent-member";
    member.dataset.agentId = agent.id;
    member.classList.toggle("is-filtered", state.agentFilter === agent.id);
    const status = createAvatar(agent.name, agent.id);
    status.classList.add("member-avatar");
    status.classList.toggle("has-session", Boolean(agent.hasSession));
    status.title = agent.hasSession ? "Has a saved session" : "No session yet";
    const name = document.createElement("span");
    name.className = "member-name";
    name.textContent = agent.name;
    const runtime = document.createElement("span");
    runtime.className = "member-runtime";
    runtime.textContent = agent.runtime === "pi" ? "Pi" : "Codex";
    runtime.title = agent.model || "CLI default model";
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
    const filterButton = document.createElement("button");
    filterButton.className = "member-filter";
    filterButton.type = "button";
    filterButton.dataset.action = "filter";
    filterButton.setAttribute("aria-pressed", state.agentFilter === agent.id ? "true" : "false");
    filterButton.title =
      state.agentFilter === agent.id ? "Show all messages" : "Show only " + agent.name + "'s messages";
    filterButton.append(status, name, runtime);
    member.append(filterButton, renameButton, deleteButton);
    ui.agentList.append(member);
  }
  updateAgentFilterBar();
}

function showWelcome() {
  closeRoomEvents();
  clearLiveEntries();
  state.activeRoomId = null;
  syncRoomUrl("replace");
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
  ui.conversationSubtitle.textContent =
    state.agents.length === 0
      ? "No agents yet"
      : state.agents.length + (state.agents.length === 1 ? " agent" : " agents");
  renderRooms();
  renderAgents();
  updateComposerAvailability();
}

async function selectRoom(roomId, options) {
  closeRoomEvents();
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
  syncRoomUrl((options && options.history) || "push");
  state.agents = [];
  state.activeCount = 0;
  state.queuedCount = 0;
  state.stopRequested = false;
  state.agentFilter = null;
  ui.agentFilterBar.hidden = true;
  state.pendingQuote = state.quoteDrafts.get(roomId) || null;
  ui.messageInput.value = state.drafts.get(roomId) || "";
  renderQuoteDraft();
  resizeComposer();
  hideMentionMenu();
  state.historyBefore = null;
  state.hasMore = false;
  state.snapshotLoaded = false;
  state.pendingScrollTop = preserveScrollTop;
  clearLiveEntries();
  ui.streamError.textContent = "";
  ui.streamError.classList.remove("stream-stopped");
  ui.messages.replaceChildren();
  ui.loadOlderButton.hidden = true;
  ui.sidebar.classList.remove("sidebar-open");
  renderRooms();
  showConversationHeader();
  openRoomEvents(roomId);
  try {
    await loadRoomDetails(roomId);
  } catch (error) {
    if (state.activeRoomId === roomId) {
      ui.streamError.textContent = error.message;
    }
  }
}

async function loadRoomDetails(roomId) {
  const roomResult = await request("/api/rooms/" + encodeURIComponent(roomId));
  if (state.activeRoomId !== roomId) {
    return;
  }
  state.activeRoom = roomResult.room;
  state.agents = roomResult.agents;
  showConversationHeader();
  recolorMessageCards();
}

// ---- room event stream ----

function openRoomEvents(roomId) {
  closeRoomEvents();
  const source = new EventSource("/api/rooms/" + encodeURIComponent(roomId) + "/events");
  state.eventSource = source;
  source.onmessage = (event) => {
    if (state.eventSource !== source || state.activeRoomId !== roomId) {
      return;
    }
    let data;
    try {
      data = JSON.parse(event.data);
    } catch (_error) {
      return;
    }
    handleRoomEvent(roomId, data);
  };
  source.onerror = () => {
    if (state.eventSource !== source) {
      return;
    }
    if (source.readyState === EventSource.CLOSED) {
      // Closed streams are not retried by the browser; reopen after a short delay.
      state.eventSource = null;
      scheduleRoomEventsReconnect(roomId, 2000);
    }
  };
}

function scheduleRoomEventsReconnect(roomId, delay) {
  if (state.eventReconnectTimer !== null) {
    window.clearTimeout(state.eventReconnectTimer);
  }
  state.eventReconnectTimer = window.setTimeout(() => {
    state.eventReconnectTimer = null;
    if (state.activeRoomId === roomId && !state.eventSource) {
      openRoomEvents(roomId);
    }
  }, delay);
}

function closeRoomEvents() {
  if (state.eventReconnectTimer !== null) {
    window.clearTimeout(state.eventReconnectTimer);
    state.eventReconnectTimer = null;
  }
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
}

function resyncRoomEvents(roomId) {
  closeRoomEvents();
  if (state.activeRoomId === roomId) {
    openRoomEvents(roomId);
  }
}

function handleRoomEvent(roomId, data) {
  switch (data.type) {
    case "snapshot":
      applySnapshot(data);
      break;
    case "message":
      if (data.message) {
        upsertMessage(data.message, true);
        scheduleMarkRead();
      }
      break;
    case "delta":
      applyDelta(roomId, data);
      break;
    case "progress":
      applyProgress(data);
      break;
    case "activity":
      setActiveCount(data.activeCount, data.queuedCount);
      break;
    case "notice":
      if (typeof data.message === "string") {
        ui.streamError.classList.remove("stream-stopped");
        ui.streamError.textContent = data.message;
      }
      break;
    case "room_changed":
      loadRoomDetails(roomId).catch(() => {});
      refreshRooms().catch(() => {});
      break;
    case "room_deleted":
      closeRoomEvents();
      refreshRooms().catch(() => {});
      break;
    case "resync":
      resyncRoomEvents(roomId);
      break;
    default:
      break;
  }
}

document.addEventListener("visibilitychange", () => {
  renderRooms();
  scheduleMarkRead();
});

function applySnapshot(data) {
  const followLatest = !state.snapshotLoaded || isMessagesNearBottom();
  for (const message of data.messages || []) {
    upsertMessage(message, true, { skipScroll: true });
  }
  if (!state.snapshotLoaded) {
    state.snapshotLoaded = true;
    state.hasMore = Boolean(data.hasMore);
    state.historyBefore = data.nextBefore;
    ui.loadOlderButton.hidden = !state.hasMore;
    if (state.pendingScrollTop !== null) {
      ui.messages.scrollTop = state.pendingScrollTop;
      state.pendingScrollTop = null;
    } else {
      scrollToLatest();
    }
  } else if (followLatest) {
    scrollToLatest();
  }
  setActiveCount(data.activeCount, data.queuedCount);
  scheduleMarkRead();
}

function setActiveCount(value, queued) {
  const count = Number.isSafeInteger(value) && value > 0 ? value : 0;
  state.activeCount = count;
  state.queuedCount = Number.isSafeInteger(queued) && queued > 0 ? Math.min(queued, count) : 0;
  const room = state.rooms.find((item) => item.id === state.activeRoomId);
  if (room && (room.activeCount !== state.activeCount || room.queuedCount !== state.queuedCount)) {
    room.activeCount = state.activeCount;
    room.queuedCount = state.queuedCount;
    renderRooms();
  }
  if (count === 0) {
    state.stopRequested = false;
  }
  updateComposerAvailability();
}

const STATUS_RANK = { pending: 1, complete: 2, error: 2, stopped: 2 };

function findMessageCard(messageId) {
  return ui.messages.querySelector('.message-card[data-message-id="' + String(Number(messageId)) + '"]');
}

function upsertMessage(message, fromStream, options) {
  const settings = options || {};
  const messageId = Number(message.id);
  if (!Number.isSafeInteger(messageId) || messageId < 1) {
    return;
  }
  const status = message.status || "complete";
  const existing = findMessageCard(messageId);
  if (existing) {
    const currentRank = STATUS_RANK[existing.dataset.status] ?? 2;
    const nextRank = STATUS_RANK[status] ?? 2;
    // The POST response can arrive after stream updates; never regress a card.
    if (nextRank < currentRank || (!fromStream && nextRank === currentRank)) {
      return;
    }
    const entry = state.liveEntries.get(messageId);
    if (entry) {
      cancelLiveFrame(entry);
    }
    updateMessageCard(existing, message);
    trackLiveEntry(existing, message);
    return;
  }
  const firstCard = ui.messages.querySelector(".message-card");
  if (state.hasMore && firstCard && messageId < Number(firstCard.dataset.messageId)) {
    return;
  }
  const followLatest = isMessagesNearBottom();
  const card = createMessageCard(message);
  insertMessageCardInOrder(card);
  trackLiveEntry(card, message);
  if (state.agentFilter !== null) {
    updateAgentFilterBar();
  }
  if (!settings.skipScroll && followLatest) {
    scrollToLatest();
  }
}

// Well-separated hues; room members take them in join order so colors don't collide.
const AGENT_HUES = [217, 152, 28, 280, 350, 190, 48, 320, 100, 250];

function agentHue(agentId) {
  const index = state.agents.findIndex((agent) => agent.id === agentId);
  if (index >= 0) {
    return AGENT_HUES[index % AGENT_HUES.length];
  }
  let hash = 0;
  for (const char of String(agentId || "")) {
    hash = (hash * 31 + char.codePointAt(0)) >>> 0;
  }
  return AGENT_HUES[hash % AGENT_HUES.length];
}

function recolorMessageCards() {
  // Agent names arrive after the first snapshot; re-render so @mentions get highlighted.
  for (const bubble of ui.messages.querySelectorAll(".message-bubble.markdown")) {
    const text = bubble.rawText;
    bubble.rawText = null;
    setBubbleContent(bubble, text, true);
  }
  for (const card of ui.messages.querySelectorAll(".message-card[data-agent-id]")) {
    const hue = String(agentHue(card.dataset.agentId));
    card.style.setProperty("--agent-hue", hue);
    const avatar = card.querySelector(".agent-avatar");
    if (avatar) {
      avatar.style.setProperty("--agent-hue", hue);
    }
  }
}

function createAvatar(name, agentId) {
  const avatar = document.createElement("span");
  avatar.className = "agent-avatar";
  avatar.setAttribute("aria-hidden", "true");
  avatar.style.setProperty("--agent-hue", String(agentHue(agentId)));
  avatar.textContent = (Array.from((name || "?").trim())[0] || "?").toUpperCase();
  return avatar;
}

// ---- per-agent message filter ----

function cardMatchesFilter(card) {
  return state.agentFilter === null || card.dataset.agentId === state.agentFilter;
}

function setAgentFilter(agentId) {
  state.agentFilter = agentId;
  for (const card of ui.messages.querySelectorAll(".message-card")) {
    card.hidden = !cardMatchesFilter(card);
  }
  renderAgents();
  scrollToLatest();
}

function updateAgentFilterBar() {
  const agent = state.agents.find((item) => item.id === state.agentFilter);
  if (state.agentFilter !== null && !agent) {
    // The filtered agent was removed; fall back to showing everything.
    state.agentFilter = null;
    for (const card of ui.messages.querySelectorAll(".message-card[hidden]")) {
      card.hidden = false;
    }
  }
  ui.agentFilterBar.hidden = state.agentFilter === null;
  if (state.agentFilter === null) {
    return;
  }
  const shown = ui.messages.querySelectorAll(".message-card:not([hidden])").length;
  ui.agentFilterText.textContent =
    "Showing only @" + agent.name + "'s messages" +
    (shown === 0 ? " — none in the loaded history" + (state.hasMore ? "; load earlier messages to search further" : "") : "") +
    ".";
}

function createMessageCard(message) {
  const card = document.createElement("article");
  card.className = "message-card " + (message.role === "user" ? "from-user" : "from-agent");
  if (message.id !== undefined) {
    card.dataset.messageId = String(message.id);
  }
  if (message.agentId) {
    card.dataset.agentId = message.agentId;
    card.style.setProperty("--agent-hue", String(agentHue(message.agentId)));
  }
  const label = document.createElement("div");
  label.className = "message-label";
  const authorName = message.authorName || (message.role === "user" ? "You" : "Agent");
  if (message.role !== "user") {
    label.append(createAvatar(authorName, message.agentId));
  }
  const author = document.createElement("span");
  author.className = "message-author";
  author.textContent = authorName;
  label.append(author);
  card.append(label);
  const bubble = document.createElement("div");
  bubble.className = "message-bubble";
  card.append(bubble);
  updateMessageCard(card, message);
  card.hidden = !cardMatchesFilter(card);
  return card;
}

function placeholderText(status) {
  if (status === "pending") {
    return "Thinking…";
  }
  return "";
}

function updateMessageCard(card, message) {
  const status = message.status || "complete";
  card.dataset.status = status;
  if (status !== "pending") {
    card.querySelector(".message-activity")?.remove();
  }
  card.classList.toggle("has-quote", Boolean(message.quote));
  const existingQuote = card.querySelector(":scope > .quoted-message");
  if (message.quote && !existingQuote) {
    card.querySelector(".message-label").after(createQuotedMessage(message.quote));
  } else if (!message.quote && existingQuote) {
    existingQuote.remove();
  }
  const bubble = card.querySelector(".message-bubble");
  const content = message.content || placeholderText(status);
  setBubbleContent(bubble, content, message.role !== "user" && Boolean(message.content));
  card.classList.toggle("message-failed", status === "error");
  card.classList.toggle("message-stopped", status === "stopped");
  const actions = card.querySelector(".message-actions");
  if (actions) {
    actions.remove();
  }
  const note = card.querySelector(".message-stopped-note");
  if (note) {
    note.remove();
  }
  if (status === "stopped") {
    addStoppedMessageNote(card);
  } else if (status === "complete") {
    addMessageAction(card, "quote-message", "Quote");
  }
  if (message.role !== "user" && message.content && status !== "pending") {
    addMessageAction(card, "toggle-source", bubble.showSource ? "View rendered" : "View source");
  }
}

function createQuotedMessage(quote) {
  const reference = document.createElement("blockquote");
  reference.className = "quoted-message";
  reference.tabIndex = 0;
  reference.title = "Show full quoted message";
  reference.setAttribute("aria-expanded", "false");
  const author = document.createElement("div");
  author.className = "quoted-message-author";
  author.textContent = "↩ " + (quote.authorName || "Earlier message");
  const content = document.createElement("div");
  content.className = "quoted-message-content";
  content.textContent = quote.content || "";
  reference.append(author, content);
  return reference;
}

function addMessageAction(card, action, text) {
  if (!card.dataset.messageId) {
    return;
  }
  let actions = card.querySelector(":scope > .message-actions");
  if (!actions) {
    actions = document.createElement("div");
    actions.className = "message-actions";
  }
  const button = document.createElement("button");
  button.className = "quote-message-button";
  button.type = "button";
  button.dataset.action = action;
  button.textContent = text;
  actions.append(button);
  card.append(actions);
}

function addStoppedMessageNote(card) {
  const note = document.createElement("p");
  note.className = "message-stopped-note";
  note.textContent = "Stopped";
  card.append(note);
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

// ---- markdown rendering ----
// marked (vendor/marked.umd.js) parses Markdown and DOMPurify (vendor/purify.min.js)
// sanitizes the HTML before it is attached, so agent output cannot run script.

const MARKDOWN_MAX_CHARS = 200_000;
const SAFE_LINK = /^(https?:\/\/|mailto:)/i;
const PURIFY_OPTIONS = {
  USE_PROFILE: { html: true },
  // No remote media (tracking pixels) and no forms or styles in replies.
  FORBID_TAGS: ["img", "picture", "video", "audio", "source", "iframe", "style", "form", "button", "textarea", "select"],
  FORBID_ATTR: ["style", "class", "id"],
};

function escapeHtml(text) {
  return text.replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
}

// Raw HTML in agent output is shown as text, so prose that mentions tags like <div> is kept.
const markdownParser =
  typeof window.marked !== "undefined"
    ? new window.marked.Marked({
        gfm: true,
        breaks: true,
        renderer: {
          html: (token) => escapeHtml(token.text),
          // Images are not loaded (no tracking pixels); show them as links instead.
          image: (token) =>
            '<a href="' + escapeHtml(token.href || "") + '">' + escapeHtml(token.text || token.href || "image") + "</a>",
        },
      })
    : null;

function renderMarkdown(source) {
  if (!markdownParser || typeof window.DOMPurify === "undefined") {
    return null;
  }
  const html = markdownParser.parse(source, { async: false });
  // Parse the already-sanitized HTML in an inert <template> (scripts never run there).
  const template = document.createElement("template");
  template.innerHTML = window.DOMPurify.sanitize(html, PURIFY_OPTIONS);
  const fragment = template.content;
  for (const link of fragment.querySelectorAll("a")) {
    const href = link.getAttribute("href") || "";
    if (SAFE_LINK.test(href)) {
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    } else {
      // Local paths and other schemes are shown but not clickable.
      const span = document.createElement("span");
      span.className = "md-path";
      span.title = href;
      span.append(...link.childNodes);
      link.replaceWith(span);
    }
  }
  for (const box of fragment.querySelectorAll("input")) {
    box.disabled = true;
  }
  highlightMentions(fragment);
  return fragment;
}

function highlightMentions(root) {
  // Highlight @mentions of agents in the current room, outside code and links.
  const names = state.agents.map((agent) => agent.name).filter(Boolean);
  if (!names.length) {
    return;
  }
  const escaped = names
    .sort((a, b) => b.length - a.length)
    .map((name) => name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const pattern = new RegExp("(?<![\\w@])@(" + escaped.join("|") + ")(?![\\w@.-])", "giu");
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const targets = [];
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (node.nodeValue.includes("@") && !node.parentElement?.closest("code, pre, a, .md-path")) {
      targets.push(node);
    }
  }
  for (const node of targets) {
    const text = node.nodeValue;
    const parts = document.createDocumentFragment();
    let last = 0;
    for (const match of text.matchAll(pattern)) {
      if (match.index > last) {
        parts.append(text.slice(last, match.index));
      }
      const mention = document.createElement("span");
      mention.className = "md-mention";
      mention.textContent = match[0];
      parts.append(mention);
      last = match.index + match[0].length;
    }
    if (last > 0) {
      if (last < text.length) {
        parts.append(text.slice(last));
      }
      node.replaceWith(parts);
    }
  }
}

// Agent replies render as Markdown; user messages and placeholders stay plain text.
function setBubbleContent(bubble, text, asMarkdown) {
  bubble.canMarkdown = asMarkdown;
  // "View source" shows the raw Markdown exactly as the agent wrote it.
  asMarkdown = asMarkdown && !bubble.showSource;
  bubble.classList.toggle("message-source", Boolean(bubble.showSource && bubble.canMarkdown));
  if (bubble.rawText === text && bubble.isMarkdown === asMarkdown) {
    return;
  }
  bubble.rawText = text;
  bubble.isMarkdown = asMarkdown;
  bubble.classList.toggle("markdown", asMarkdown);
  if (!asMarkdown || text.length > MARKDOWN_MAX_CHARS) {
    bubble.classList.remove("markdown");
    bubble.textContent = text;
    return;
  }
  const fragment = renderMarkdown(text);
  if (fragment === null) {
    // Libraries failed to load; fall back to plain text.
    bubble.classList.remove("markdown");
    bubble.textContent = text;
    return;
  }
  bubble.replaceChildren(fragment);
}

// ---- live reply streaming ----

function clearLiveEntries() {
  for (const entry of state.liveEntries.values()) {
    cancelLiveFrame(entry);
  }
  state.liveEntries.clear();
}

function cancelLiveFrame(entry) {
  if (entry.frameId !== null) {
    cancelAnimationFrame(entry.frameId);
    entry.frameId = null;
  }
  entry.pendingChunks.length = 0;
}

function trackLiveEntry(card, message) {
  const messageId = Number(message.id);
  if (message.status !== "pending") {
    const entry = state.liveEntries.get(messageId);
    if (entry) {
      cancelLiveFrame(entry);
      state.liveEntries.delete(messageId);
    }
    return;
  }
  // JS string length is UTF-16, matching the server's delta offsets.
  const previous = state.liveEntries.get(messageId);
  const entry = {
    card,
    bubble: card.querySelector(".message-bubble"),
    length: (message.content || "").length,
    text: message.content || "",
    pendingChunks: [],
    frameId: null,
    activity: (message.activity || (previous && previous.activity)) || null,
    lastEventAt: previous ? previous.lastEventAt : Date.now(),
  };
  if (message.activity && Number.isFinite(message.activity.at)) {
    entry.lastEventAt = Math.max(entry.lastEventAt, message.activity.at);
  }
  state.liveEntries.set(messageId, entry);
  renderActivity(entry);
  ensureActivityTicker();
}

// ---- live activity status ----

const IDLE_WARNING_MS = 2 * 60 * 1000;

function formatDuration(ms) {
  const total = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  if (hours) {
    return hours + "h " + minutes + "m";
  }
  if (minutes) {
    return minutes + "m " + seconds + "s";
  }
  return seconds + "s";
}

function applyProgress(data) {
  const entry = state.liveEntries.get(Number(data.id));
  if (!entry) {
    return;
  }
  entry.activity = data;
  entry.lastEventAt = Date.now();
  renderActivity(entry);
}

function renderActivity(entry) {
  if (!entry.card.isConnected || entry.card.dataset.status !== "pending") {
    return;
  }
  let line = entry.card.querySelector(".message-activity");
  if (!line) {
    line = document.createElement("p");
    line.className = "message-activity";
    line.setAttribute("aria-live", "off");
    entry.bubble.after(line);
  }
  const activity = entry.activity || { kind: "waiting", label: "Starting" };
  const now = Date.now();
  const idleMs = now - entry.lastEventAt;
  const parts = [activity.label];
  if (Number.isFinite(activity.startedAt)) {
    parts.push("running " + formatDuration(now - activity.startedAt));
  }
  if (idleMs >= 10 * 1000) {
    parts.push("no activity for " + formatDuration(idleMs));
  }
  line.textContent = parts.join(" · ");
  line.dataset.kind = activity.kind || "waiting";
  line.classList.toggle("is-idle", idleMs >= IDLE_WARNING_MS);
}

function ensureActivityTicker() {
  if (state.activityTimer !== null) {
    return;
  }
  state.activityTimer = window.setInterval(() => {
    let active = 0;
    for (const entry of state.liveEntries.values()) {
      if (entry.card.isConnected && entry.card.dataset.status === "pending") {
        active += 1;
        renderActivity(entry);
      }
    }
    if (active === 0) {
      window.clearInterval(state.activityTimer);
      state.activityTimer = null;
    }
  }, 1000);
}

function applyDelta(roomId, data) {
  const messageId = Number(data.id);
  const entry = state.liveEntries.get(messageId);
  if (!entry || typeof data.text !== "string" || !Number.isSafeInteger(data.offset)) {
    return;
  }
  if (data.offset > entry.length) {
    resyncRoomEvents(roomId);
    return;
  }
  const text = data.text.slice(entry.length - data.offset);
  if (!text) {
    return;
  }
  entry.length += text.length;
  entry.text += text;
  entry.lastEventAt = Date.now();
  entry.pendingChunks.push(text);
  if (entry.frameId === null) {
    entry.frameId = requestAnimationFrame(() => {
      entry.frameId = null;
      flushLiveEntry(entry);
    });
  }
}

function flushLiveEntry(entry) {
  const text = entry.pendingChunks.join("");
  entry.pendingChunks.length = 0;
  if (!text || !entry.card.isConnected) {
    return;
  }
  const followLatest = isMessagesNearBottom();
  // Re-render the whole reply so Markdown that spans chunks (lists, code fences) stays correct.
  setBubbleContent(entry.bubble, entry.text, true);
  if (followLatest) {
    scrollToLatest();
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
  ui.clearQuoteButton.disabled = false;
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
    content: bubble.rawText ?? bubble.textContent ?? "",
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
    if (findMessageCard(message.id)) {
      continue;
    }
    const card = createMessageCard(message);
    trackLiveEntry(card, message);
    olderCards.append(card);
  }
  ui.messages.prepend(olderCards);
  state.historyBefore = result.nextBefore;
  state.hasMore = result.hasMore;
  ui.loadOlderButton.hidden = !state.hasMore;
  updateAgentFilterBar();
  ui.messages.scrollTop = ui.messages.scrollHeight - previousHeight;
}

async function loadRoomTemplates() {
  if (state.roomTemplates) {
    return;
  }
  const result = await request("/api/room-templates");
  state.roomTemplates = result.templates || [];
  for (const template of state.roomTemplates) {
    const option = document.createElement("option");
    option.value = template.id;
    option.textContent = template.label;
    ui.roomTemplateInput.append(option);
  }
}

function selectedRoomTemplate() {
  return (state.roomTemplates || []).find((item) => item.id === ui.roomTemplateInput.value) || null;
}

const DEFAULT_ROOM_AGENT = {
  name: "",
  runtime: "codex",
  model: "",
  reasoningEffort: "medium",
  sandbox: "read-only",
  askForApproval: "never",
  instructions: "",
};

function updateRoomTemplateFields() {
  const template = selectedRoomTemplate();
  if (!template) {
    ui.roomTemplateHelp.textContent = "Start with no agents, or add some below.";
    ui.maxAgentFanoutInput.value = 4;
    ui.maxAgentChatTurnsInput.value = 8;
    renderRoomAgentRows([]);
    return;
  }
  ui.roomTemplateHelp.textContent = template.description + " All values below are editable defaults.";
  ui.maxAgentFanoutInput.value = template.maxAgentFanout;
  ui.maxAgentChatTurnsInput.value = template.maxAgentChatTurns;
  const previousLabels = (state.roomTemplates || []).map((item) => item.label);
  if (!ui.roomNameInput.value.trim() || previousLabels.includes(ui.roomNameInput.value)) {
    ui.roomNameInput.value = template.label;
  }
  renderRoomAgentRows(template.agents);
}

let roomAgentRowCounter = 0;

function cloneSelect(source, value) {
  const select = source.cloneNode(true);
  select.removeAttribute("id");
  select.removeAttribute("name");
  select.value = value;
  return select;
}

function addField(container, labelText, control, helpText) {
  const field = document.createElement("div");
  field.className = "room-setting-field";
  const id = "roomAgentField" + ++roomAgentRowCounter;
  control.id = id;
  const label = document.createElement("label");
  label.htmlFor = id;
  label.textContent = labelText;
  field.append(label, control);
  if (helpText !== undefined) {
    const help = document.createElement("p");
    help.className = "room-setting-help";
    help.textContent = helpText;
    field.append(help);
  }
  container.append(field);
  return field;
}

function createRoomAgentRow(settings, startOpen) {
  const agent = { ...DEFAULT_ROOM_AGENT, ...settings };
  const row = document.createElement("details");
  row.className = "room-agent-row";
  row.open = Boolean(startOpen);

  const summary = document.createElement("summary");
  const summaryName = document.createElement("span");
  summaryName.className = "room-agent-summary-name";
  const summaryMeta = document.createElement("span");
  summaryMeta.className = "room-agent-summary-meta";
  const removeButton = document.createElement("button");
  removeButton.type = "button";
  removeButton.className = "member-action delete-action";
  removeButton.textContent = "×";
  summary.append(summaryName, summaryMeta, removeButton);

  const body = document.createElement("div");
  body.className = "room-agent-body";
  const name = document.createElement("input");
  name.type = "text";
  name.maxLength = 60;
  name.required = true;
  name.autocomplete = "off";
  name.value = agent.name;
  addField(body, "Name", name);
  const runtime = cloneSelect(ui.agentRuntimeInput, agent.runtime);
  addField(body, "Runtime", runtime);
  const model = document.createElement("input");
  model.type = "text";
  model.maxLength = 100;
  model.placeholder = "CLI default";
  model.autocomplete = "off";
  model.value = agent.model;
  addField(body, "Model", model);
  const effort = cloneSelect(ui.agentReasoningEffortInput, agent.reasoningEffort);
  addField(body, "Reasoning effort", effort);
  const pair = document.createElement("div");
  pair.className = "setting-pair";
  const sandbox = cloneSelect(ui.agentSandboxInput, agent.sandbox);
  const sandboxField = addField(pair, "Sandbox", sandbox);
  const approval = cloneSelect(ui.agentApprovalInput, agent.askForApproval);
  const approvalField = addField(pair, "Ask for approval", approval);
  body.append(pair);
  const instructions = document.createElement("textarea");
  instructions.rows = 6;
  instructions.maxLength = 8000;
  instructions.value = agent.instructions;
  const instructionsField = addField(body, "Instructions", instructions, "");
  const param = document.createElement("span");
  param.className = "setting-param";
  instructionsField.querySelector("label").append(" ", param);
  const instructionsHelp = instructionsField.querySelector(".room-setting-help");

  row.append(summary, body);
  row.roomAgent = { name, runtime, model, effort, sandbox, approval, instructions };

  function refresh() {
    const isPi = runtime.value === "pi";
    for (const option of effort.options) {
      option.disabled = Boolean(option.dataset.runtime && option.dataset.runtime !== runtime.value);
    }
    if (effort.selectedOptions[0]?.disabled) {
      effort.value = "medium";
    }
    sandboxField.hidden = isPi;
    approvalField.hidden = isPi;
    param.textContent = isPi ? "(Pi: --append-system-prompt)" : "(Codex: -c developer_instructions)";
    instructionsHelp.textContent = isPi
      ? "Editable later; applies from the next reply."
      : "Fixed once the agent is created.";
    summaryName.textContent = name.value.trim() ? "@" + name.value.trim() : "New agent";
    summaryMeta.textContent =
      (isPi ? "Pi" : "Codex") + " · " + (model.value.trim() || "default model") + " · " + effort.value +
      (instructions.value.trim() ? " · instructions" : "");
  }
  for (const control of [name, runtime, model, effort, instructions]) {
    control.addEventListener("input", refresh);
    control.addEventListener("change", refresh);
  }
  removeButton.setAttribute("aria-label", "Remove agent");
  removeButton.addEventListener("click", (event) => {
    event.preventDefault();
    row.remove();
    updateRoomAgentsHeading();
  });
  refresh();
  return row;
}

function renderRoomAgentRows(agents) {
  ui.roomAgentList.replaceChildren(...agents.map((agent) => createRoomAgentRow(agent, false)));
  updateRoomAgentsHeading();
}

function updateRoomAgentsHeading() {
  const count = ui.roomAgentList.children.length;
  document.getElementById("roomAgentsLabel").textContent = count ? "Agents (" + count + ")" : "Agents";
  ui.roomAddAgentButton.disabled = count >= 16;
}

function collectRoomAgents() {
  return [...ui.roomAgentList.children].map((row) => {
    const fields = row.roomAgent;
    const agent = {
      name: fields.name.value,
      runtime: fields.runtime.value,
      model: fields.model.value,
      reasoningEffort: fields.effort.value,
      instructions: fields.instructions.value,
    };
    if (fields.runtime.value === "codex") {
      agent.sandbox = fields.sandbox.value;
      agent.askForApproval = fields.approval.value;
    }
    return agent;
  });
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
  ui.roomTemplateField.hidden = mode !== "create";
  ui.roomTemplateInput.value = "";
  ui.roomAgentsField.hidden = mode !== "create";
  ui.roomDialog.classList.toggle("wide-dialog", mode === "create");
  ui.roomTemplateHelp.textContent = "Start with no agents, or add some below.";
  renderRoomAgentRows([]);
  if (mode === "create") {
    loadRoomTemplates().catch((error) => {
      ui.roomDialogError.textContent = error.message;
    });
  }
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
  if (state.roomDialogMode === "create") {
    if (selectedRoomTemplate()) {
      roomSettings.template = ui.roomTemplateInput.value;
    }
    roomSettings.agents = collectRoomAgents();
  }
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
  state.dialogAgentRuntime = agent ? agent.runtime : null;
  state.dialogAgentInstructions = agent ? agent.instructions || "" : "";
  ui.agentDialogError.textContent = "";
  ui.agentDialogTitle.textContent = mode === "create" ? "Add an agent" : "Agent settings";
  ui.saveAgentButton.textContent = mode === "create" ? "Add agent" : "Save";
  ui.agentNameInput.value = agent ? agent.name : "";
  ui.agentRuntimeInput.value = agent ? agent.runtime : "codex";
  ui.agentModelInput.value = agent ? agent.model : "";
  ui.agentReasoningEffortInput.value = agent ? agent.reasoningEffort : "medium";
  ui.agentSandboxInput.value = agent ? agent.sandbox : "read-only";
  ui.agentApprovalInput.value = agent ? agent.askForApproval : "never";
  ui.agentInstructionsInput.value = state.dialogAgentInstructions;
  ui.agentSessionInput.value = agent ? agent.sessionId || "" : "";
  updateAgentRuntimeFields();
  ui.agentDialog.showModal();
  ui.agentNameInput.focus();
  ui.agentNameInput.select();
}

function updateAgentRuntimeFields() {
  const runtime = ui.agentRuntimeInput.value;
  const isPi = runtime === "pi";
  ui.agentRuntimeHelp.textContent = isPi
    ? "Pi uses its configured tools and can read, write, and run commands with your account permissions."
    : "Codex runs with the sandbox and approval mode configured below.";
  ui.agentModelHelp.textContent = isPi
    ? "Leave empty to use Pi's configured default, or enter a model ID (provider/model is supported)."
    : "Leave empty to use Codex's configured default, or enter a model ID supported by Codex.";
  ui.agentReasoningEffortHelp.textContent = isPi
    ? "This value is passed to Pi as its thinking level."
    : "Supported reasoning efforts depend on the selected model.";
  ui.agentSandboxHelp.textContent =
    "Read-only: no writes. Workspace write: edit files under the workspace. Danger full access: no sandbox restrictions.";
  ui.agentApprovalHelp.textContent =
    "Never: run without prompting. On request: ask before sensitive actions.";

  // Codex fixes developer_instructions when its session is created, so an
  // existing Codex agent keeps them unless its runtime is switched.
  const instructionsLocked =
    state.agentDialogMode !== "create" && !isPi && state.dialogAgentRuntime === "codex";
  if (instructionsLocked) {
    ui.agentInstructionsInput.value = state.dialogAgentInstructions;
  }
  ui.agentInstructionsInput.readOnly = instructionsLocked;
  ui.agentInstructionsParam.textContent = isPi
    ? "(Pi: --append-system-prompt)"
    : "(Codex: -c developer_instructions)";
  ui.agentInstructionsHelp.textContent = isPi
    ? "Sent as part of the system prompt on every reply. Changes apply from the next reply."
    : instructionsLocked
      ? "Fixed when this Codex agent was created and cannot be changed."
      : "Fixed when the Codex session is created; it cannot be changed after the agent is created.";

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
  if (!ui.agentInstructionsInput.readOnly) {
    agentSettings.instructions = ui.agentInstructionsInput.value;
  }
  agentSettings.sessionId = ui.agentSessionInput.value;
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
  if (actionButton.dataset.action === "filter") {
    setAgentFilter(state.agentFilter === agent.id ? null : agent.id);
  } else if (actionButton.dataset.action === "rename") {
    openAgentDialog("rename", agent);
  } else if (actionButton.dataset.action === "delete") {
    await deleteAgent(agent);
  }
}

async function sendMessage(event) {
  event.preventDefault();
  if (state.sending || !state.activeRoomId || state.agents.length === 0) {
    return;
  }
  const message = ui.messageInput.value;
  if (!message.trim()) {
    return;
  }
  const roomId = state.activeRoomId;
  const quote = state.pendingQuote;
  hideMentionMenu();
  const payload = { message };
  if (quote) {
    payload.quoteMessageId = quote.id;
  }
  state.sending = true;
  ui.streamError.textContent = "";
  ui.streamError.classList.remove("stream-stopped");
  updateComposerAvailability();
  try {
    const result = await request("/api/rooms/" + encodeURIComponent(roomId) + "/messages", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (state.drafts.get(roomId) === message || state.drafts.get(roomId) === undefined) {
      state.drafts.set(roomId, "");
    }
    if (quote && state.quoteDrafts.get(roomId)?.id === quote.id) {
      state.quoteDrafts.delete(roomId);
    }
    if (state.activeRoomId === roomId) {
      if (ui.messageInput.value === message) {
        ui.messageInput.value = "";
        resizeComposer();
      }
      if (quote && state.pendingQuote?.id === quote.id) {
        state.pendingQuote = null;
        renderQuoteDraft();
      }
      for (const item of result.messages || []) {
        upsertMessage(item, false);
      }
      scrollToLatest();
    }
    refreshRooms().catch(() => {});
  } catch (error) {
    if (state.activeRoomId === roomId) {
      ui.streamError.textContent = error.message;
    }
  } finally {
    state.sending = false;
    updateComposerAvailability();
    if (state.activeRoomId === roomId) {
      ui.messageInput.focus();
    }
  }
}

async function stopRoomWork() {
  const roomId = state.activeRoomId;
  if (!roomId || state.stopRequested || state.activeCount === 0) {
    return;
  }
  state.stopRequested = true;
  updateComposerAvailability();
  try {
    await request("/api/rooms/" + encodeURIComponent(roomId) + "/stop", {
      method: "POST",
      body: "{}",
    });
    if (state.activeRoomId === roomId) {
      ui.streamError.classList.add("stream-stopped");
      ui.streamError.textContent = "Agent work stopped.";
    }
  } catch (error) {
    if (state.activeRoomId === roomId) {
      state.stopRequested = false;
      ui.streamError.classList.remove("stream-stopped");
      ui.streamError.textContent = error.message;
      updateComposerAvailability();
    }
  }
}

function updateComposerAvailability() {
  const hasRoom = Boolean(state.activeRoomId);
  const hasAgents = state.agents.length > 0;
  const maxAgentFanout = state.activeRoom?.maxAgentFanout ?? 4;
  const maxAgentChatTurns = state.activeRoom?.maxAgentChatTurns ?? 8;
  const canStop = hasRoom && state.activeCount > 0;
  ui.messageInput.disabled = !hasRoom;
  ui.sendButton.disabled = state.sending || !hasRoom || !hasAgents;
  ui.stopButton.hidden = !canStop;
  ui.stopButton.disabled = state.stopRequested;
  ui.stopButton.textContent = state.stopRequested ? "Stopping…" : "Stop all";
  ui.clearQuoteButton.disabled = !state.pendingQuote;
  const followupNote =
    maxAgentChatTurns === 0 ? "follow-ups off" : "up to " + maxAgentChatTurns + " follow-ups";
  const runningCount = state.activeCount - state.queuedCount;
  const activityNote = canStop
    ? runningCount + " running" +
      (state.queuedCount > 0 ? " · " + state.queuedCount + " queued" : "") +
      " — new messages join each agent's queue"
    : null;
  ui.composerNote.classList.toggle("is-active", canStop);
  ui.composerNote.textContent =
    activityNote ||
    "@name to mention up to " + maxAgentFanout + " agents · " + followupNote +
      " · Enter to send, Shift+Enter for a new line";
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
  state.mentionActiveId = null;
  ui.messageInput.setAttribute("aria-expanded", "false");
  ui.messageInput.removeAttribute("aria-activedescendant");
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
  const shown = matches.slice(0, 8);
  // Keep the highlighted agent while typing narrows the list; otherwise start at the top.
  const previous = state.mentionActiveId;
  state.mentionActiveId = shown.some((agent) => agent.id === previous) ? previous : shown[0].id;
  ui.mentionMenu.replaceChildren();
  for (const agent of shown) {
    const option = document.createElement("button");
    option.className = "mention-option";
    option.type = "button";
    option.tabIndex = -1;
    option.id = "mention-option-" + agent.id;
    option.setAttribute("role", "option");
    option.textContent = agent.name;
    option.dataset.agentId = agent.id;
    ui.mentionMenu.append(option);
  }
  ui.mentionMenu.hidden = false;
  ui.messageInput.setAttribute("aria-expanded", "true");
  renderMentionActive();
}

function mentionOptions() {
  return [...ui.mentionMenu.querySelectorAll("[data-agent-id]")];
}

function renderMentionActive() {
  let activeOption = null;
  for (const option of mentionOptions()) {
    const active = option.dataset.agentId === state.mentionActiveId;
    option.classList.toggle("is-active", active);
    option.setAttribute("aria-selected", active ? "true" : "false");
    if (active) {
      activeOption = option;
    }
  }
  if (activeOption) {
    ui.messageInput.setAttribute("aria-activedescendant", activeOption.id);
    activeOption.scrollIntoView({ block: "nearest" });
  } else {
    ui.messageInput.removeAttribute("aria-activedescendant");
  }
}

function moveMentionActive(step) {
  const options = mentionOptions();
  if (!options.length) {
    return;
  }
  const current = options.findIndex((option) => option.dataset.agentId === state.mentionActiveId);
  const next = (current + step + options.length) % options.length;
  state.mentionActiveId = options[next].dataset.agentId;
  renderMentionActive();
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
// Open a collapsed agent row so the browser can focus its invalid field.
ui.roomForm.addEventListener(
  "invalid",
  (event) => {
    const row = event.target instanceof Element ? event.target.closest("details") : null;
    if (row) {
      row.open = true;
    }
  },
  true,
);
ui.roomTemplateInput.addEventListener("change", updateRoomTemplateFields);
ui.roomAddAgentButton.addEventListener("click", () => {
  const row = createRoomAgentRow({}, true);
  ui.roomAgentList.append(row);
  updateRoomAgentsHeading();
  row.roomAgent.name.focus();
});
ui.cancelRoomButton.addEventListener("click", () => ui.roomDialog.close());
ui.newAgentButton.addEventListener("click", () => openAgentDialog("create", null));
ui.agentList.addEventListener("click", (event) => {
  handleAgentListClick(event).catch((error) => {
    ui.streamError.textContent = error.message;
  });
});
ui.agentForm.addEventListener("submit", saveAgent);
ui.agentRuntimeInput.addEventListener("change", () => {
  // A session ID belongs to one CLI, so switching runtime starts a new session.
  const original = state.agents.find((item) => item.id === state.dialogAgentId);
  if (original && original.sessionId) {
    const sameRuntime = ui.agentRuntimeInput.value === original.runtime;
    if (!sameRuntime && ui.agentSessionInput.value === original.sessionId) {
      ui.agentSessionInput.value = "";
    } else if (sameRuntime && !ui.agentSessionInput.value) {
      ui.agentSessionInput.value = original.sessionId;
    }
  }
  updateAgentRuntimeFields();
});
ui.cancelAgentButton.addEventListener("click", () => ui.agentDialog.close());
ui.clearAgentFilterButton.addEventListener("click", () => setAgentFilter(null));
ui.loadOlderButton.addEventListener("click", () => {
  loadOlderMessages().catch((error) => {
    ui.streamError.textContent = error.message;
  });
});
ui.composeForm.addEventListener("submit", sendMessage);
ui.stopButton.addEventListener("click", stopRoomWork);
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
ui.messageInput.addEventListener("keyup", (event) => {
  // Navigation keys are handled on keydown; rebuilding here would reset the highlight.
  if (!MENTION_NAV_KEYS.has(event.key)) {
    updateMentionMenu();
  }
});
ui.mentionMenu.addEventListener("mousemove", (event) => {
  const option = event.target instanceof Element ? event.target.closest("[data-agent-id]") : null;
  if (option && option.dataset.agentId !== state.mentionActiveId) {
    state.mentionActiveId = option.dataset.agentId;
    renderMentionActive();
  }
});
const MENTION_NAV_KEYS = new Set(["ArrowUp", "ArrowDown", "Enter", "Tab", "Escape"]);

ui.messageInput.addEventListener("keydown", (event) => {
  // Ignore keys used to confirm IME composition (e.g. Chinese input).
  if (event.isComposing) {
    return;
  }
  if (!ui.mentionMenu.hidden && mentionOptions().length) {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      moveMentionActive(event.key === "ArrowDown" ? 1 : -1);
      return;
    }
    if ((event.key === "Enter" && !event.shiftKey) || event.key === "Tab") {
      event.preventDefault();
      chooseMention(state.mentionActiveId || mentionOptions()[0].dataset.agentId);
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
function toggleQuotedMessage(reference) {
  const expanded = reference.classList.toggle("expanded");
  reference.setAttribute("aria-expanded", expanded ? "true" : "false");
}

ui.messages.addEventListener("keydown", (event) => {
  if (
    (event.key === "Enter" || event.key === " ") &&
    event.target instanceof Element &&
    event.target.classList.contains("quoted-message")
  ) {
    event.preventDefault();
    toggleQuotedMessage(event.target);
  }
});

ui.messages.addEventListener("click", (event) => {
  if (!(event.target instanceof Element)) {
    return;
  }
  const reference = event.target.closest(".message-card > .quoted-message");
  if (reference && !window.getSelection()?.toString()) {
    toggleQuotedMessage(reference);
    return;
  }
  const button = event.target.closest("button[data-action]");
  const card = button && button.closest(".message-card");
  if (!button || !card) {
    return;
  }
  if (button.dataset.action === "quote-message" && card.dataset.status === "complete") {
    selectMessageQuote(card);
  } else if (button.dataset.action === "toggle-source") {
    toggleMessageSource(card, button);
  }
});

function toggleMessageSource(card, button) {
  const bubble = card.querySelector(".message-bubble");
  if (!bubble || typeof bubble.rawText !== "string") {
    return;
  }
  bubble.showSource = !bubble.showSource;
  const text = bubble.rawText;
  bubble.rawText = null;
  setBubbleContent(bubble, text, true);
  button.textContent = bubble.showSource ? "View rendered" : "View source";
  button.setAttribute("aria-pressed", bubble.showSource ? "true" : "false");
}
ui.mobileMenuButton.addEventListener("click", () => ui.sidebar.classList.toggle("sidebar-open"));
for (const dialog of [ui.roomDialog, ui.agentDialog]) {
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) {
      dialog.close();
    }
  });
}

window.addEventListener("popstate", () => {
  openRoomFromLocation().catch((error) => {
    ui.streamError.textContent = error.message;
  });
});

startRoomStatusPolling();
initialize();
