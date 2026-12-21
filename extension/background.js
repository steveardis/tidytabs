// tidytabs helper: runs commands from the tidytabs command line tool.
// The browser starts the native host (com.tidytabs.host) when this worker connects.
// The open connection keeps this service worker alive.

const HOST = "com.tidytabs.host";
let port = null;

function browserName() {
  const brands = (navigator.userAgentData && navigator.userAgentData.brands) || [];
  return navigator.brave || brands.some((b) => /Brave/i.test(b.brand)) ? "brave" : "chrome";
}

function connect() {
  if (port) return;
  port = chrome.runtime.connectNative(HOST);
  port.onMessage.addListener(handle);
  port.onDisconnect.addListener(() => {
    console.warn("tidytabs host disconnected:", chrome.runtime.lastError && chrome.runtime.lastError.message);
    port = null;
    setTimeout(connect, 5000);
  });
  port.postMessage({ type: "hello", browser: browserName(), version: chrome.runtime.getManifest().version });
}

async function handle(msg) {
  try {
    const result = await run(msg.cmd, msg.args || {});
    port.postMessage({ id: msg.id, result });
  } catch (e) {
    port.postMessage({ id: msg.id, error: String((e && e.message) || e) });
  }
}

async function run(cmd, args) {
  if (cmd === "ping") return { ok: true, version: chrome.runtime.getManifest().version };

  if (cmd === "list") {
    const windows = await chrome.windows.getAll({ populate: true, windowTypes: ["normal"] });
    const groups = await chrome.tabGroups.query({});
    return windows.map((w) => ({
      id: w.id,
      tabs: w.tabs.map((t) => ({
        id: t.id,
        title: t.title || "",
        url: t.url || t.pendingUrl || "",
        lastAccessed: t.lastAccessed || null,
        groupId: t.groupId,
        pinned: t.pinned,
        active: t.active,
        audible: !!t.audible,
        discarded: !!t.discarded,
      })),
      groups: groups.filter((g) => g.windowId === w.id).map((g) => ({ id: g.id, title: g.title || "" })),
    }));
  }

  if (cmd === "move") {
    // chrome.tabs.move keeps the page: no reload, no lost scroll position or history.
    let ids = args.tabIds;
    let windowId = args.windowId;
    const missing = [];
    let moved = 0;
    if (windowId == null) {
      while (ids.length && windowId == null) {
        const first = ids[0];
        ids = ids.slice(1);
        try {
          const w = await chrome.windows.create({ tabId: first, focused: false });
          windowId = w.id;
          moved++;
        } catch (e) {
          missing.push(first);
        }
      }
    }
    for (const id of ids) {
      try {
        await chrome.tabs.move(id, { windowId, index: -1 });
        moved++;
      } catch (e) {
        missing.push(id);
      }
    }
    return { moved, missing, windowId };
  }

  if (cmd === "close") {
    let closed = 0;
    const missing = [];
    for (const id of args.tabIds) {
      try {
        await chrome.tabs.remove(id);
        closed++;
      } catch (e) {
        missing.push(id);
      }
    }
    return { closed, missing };
  }

  if (cmd === "discard") {
    // A discarded tab stays in its place but frees its memory until the user clicks it.
    let slept = 0;
    const failed = [];
    for (const id of args.tabIds) {
      try {
        if (await chrome.tabs.discard(id)) slept++;
        else failed.push(id);
      } catch (e) {
        failed.push(id);
      }
    }
    return { slept, failed };
  }

  if (cmd === "bookmark") {
    // Saves into Other Bookmarks / <folder> / <subfolder>.
    const root = await findOrCreateFolder(args.folder, null);
    const day = await findOrCreateFolder(args.subfolder, root.id);
    const failed = [];
    let saved = 0;
    for (const item of args.items) {
      try {
        await chrome.bookmarks.create({ parentId: day.id, title: item.title, url: item.url });
        saved++;
      } catch (e) {
        failed.push(item.url);
      }
    }
    return { saved, failed };
  }

  if (cmd === "label") {
    // One tab group for the whole window, named after the window. A window with
    // several groups belongs to the user, so it is left alone.
    const groups = await chrome.tabGroups.query({ windowId: args.windowId });
    if (groups.length > 1) return { grouped: 0, skipped: "several groups" };
    const tabs = await chrome.tabs.query({ windowId: args.windowId });
    const ids = tabs.filter((t) => !t.pinned).map((t) => t.id);
    if (!ids.length) return { grouped: 0 };
    let groupId;
    if (groups.length === 1) {
      groupId = await chrome.tabs.group({ groupId: groups[0].id, tabIds: ids });
      await chrome.tabGroups.update(groupId, { title: args.title });
    } else {
      groupId = await chrome.tabs.group({ tabIds: ids, createProperties: { windowId: args.windowId } });
      await chrome.tabGroups.update(groupId, { title: args.title, color: args.color || "grey" });
    }
    return { grouped: ids.length, groupId };
  }

  if (cmd === "focus") {
    if (args.tabId != null) await chrome.tabs.update(args.tabId, { active: true });
    await chrome.windows.update(args.windowId, { focused: true });
    return { ok: true };
  }

  throw new Error("unknown command: " + cmd);
}

async function findOrCreateFolder(title, parentId) {
  if (parentId) {
    const children = await chrome.bookmarks.getChildren(parentId);
    return children.find((c) => !c.url && c.title === title) || chrome.bookmarks.create({ parentId, title });
  }
  const found = (await chrome.bookmarks.search({ title })).find((b) => !b.url);
  return found || chrome.bookmarks.create({ title });
}

connect();
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
