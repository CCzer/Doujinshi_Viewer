"use strict";

const byId = id => document.getElementById(id);
const library = byId("library");
const reader = byId("reader");
const readerToolbar = byId("reader-toolbar");
const showToolbarButton = byId("show-reader-toolbar");
const compactReader = window.matchMedia("(max-width: 700px), (pointer: coarse)");
const TOOLBAR_HIDE_DELAY = 4000;
const TOOLBAR_TAP_HEIGHT = 48;
const pages = byId("pages");
const pageGuide = byId("page-guide");
const reverseClick = byId("reverse-click");
const reverseSwipe = byId("reverse-swipe");
const toggle = byId("scroll-toggle");
const autoPageToggle = byId("auto-page-toggle");
const autoPageDelay = byId("auto-page-delay");
const speed = byId("speed");
const pageSize = byId("page-size");
const bookSearch = byId("book-search");
const libraryTitle = document.title;
const favoritesOnly = byId("favorites-only");
const favoriteToggle = byId("favorite-toggle");
const savingFavorites = new Set();
const BOOKS_PER_PAGE = 20;
const COLLAPSED_TAG_COUNT = 15;
const BOOK_TAG_PREVIEW_COUNT = 5;
const SWIPE_DISTANCE = 35;
const WHEEL_PAGE_DISTANCE = 120;
const WHEEL_GESTURE_GAP = 240;
const WHEEL_PAGE_COOLDOWN = 400;
const groups = {works: "作品", actors: "登场人物", tags: "分类标签", authors: "作者"};
const statuses = {pending: "等待标签", unmatched: "未找到匹配", ambiguous: "存在多个匹配", error: "索引失败"};
const selected = new Set();
let books = [];
let bookPage = 1;
const expandedTagGroups = new Set();
let initialized = false;
let indexing = false;
let viewMode = "list";
let refreshTimer;
let refreshSequence = 0;
try {
  if (localStorage.getItem("library-view") === "cover") viewMode = "cover";
} catch {
  // Storage can be unavailable in some browser sessions.
}
let activeBook = null;
let loadSequence = 0;
let frame = null;
let lastTime = null;
let remainder = 0;
let readingMode = "scroll";
let toolbarTimer;
let toolbarTapStart = null;
let pageImages = [];
let readingPage = 0;
let pageTimer = null;
let swipeStart = null;
let pageGuideAnimation = null;
let wheelDistance = 0;
let lastWheelAt = -Infinity;
let wheelLockedUntil = -Infinity;

const tagKey = tag => JSON.stringify([tag.kind, tag.name]);

function tagButton(tag, count) {
  const key = tagKey(tag);
  const button = document.createElement("button");
  button.type = "button";
  button.dataset.tag = key;
  button.textContent = count === undefined ? tag.name : tag.name + " · " + count;
  button.setAttribute("aria-pressed", selected.has(key));
  button.addEventListener("click", () => {
    if (selected.has(key)) selected.delete(key);
    else selected.add(key);
    bookPage = 1;
    renderLibrary();
    const matching = [...document.querySelectorAll("#facets button")].find(item => item.dataset.tag === key);
    matching?.focus({preventScroll: true});
  });
  return button;
}

function renderLibrary() {
  const facets = byId("facets");
  const results = byId("books");
  const known = new Map();
  for (const book of books) {
    for (const tag of book.tags) {
      const key = tagKey(tag);
      if (!known.has(key)) known.set(key, {tag, count: 0});
      known.get(key).count++;
    }
  }
  for (const key of selected) {
    if (!known.has(key)) selected.delete(key);
  }
  const query = bookSearch.value.trim().toLowerCase();
  const favorites = favoritesOnly.getAttribute("aria-pressed") === "true";
  const shown = books.filter(book => (!favorites || book.favorite) && book.name.toLowerCase().includes(query)
    && [...selected].every(key => book.tags.some(tag => tagKey(tag) === key)));
  const pageCount = Math.max(1, Math.ceil(shown.length / BOOKS_PER_PAGE));
  bookPage = Math.min(bookPage, pageCount);
  const offset = (bookPage - 1) * BOOKS_PER_PAGE;
  const pending = books.filter(book => book.status === "pending").length;
  const unresolved = books.filter(book => !["pending", "indexed", "manual"].includes(book.status)).length;
  byId("summary").textContent = [
    books.length + " 本同人志",
    indexing ? "正在更新书库" : "",
    pending ? pending + " 本待索引" : "",
    unresolved ? unresolved + " 本标签待确认" : "",
  ].filter(Boolean).join(" · ");
  byId("clear").hidden = !selected.size;
  byId("results-title").textContent = favorites ? "收藏夹" : selected.size || query ? "筛选结果" : "全部同人志";
  byId("count").textContent = shown.length + " 本";

  facets.replaceChildren();
  for (const [kind, label] of Object.entries(groups)) {
    const entries = [...known.values()].filter(entry => entry.tag.kind === kind)
      .sort((a, b) => b.count - a.count || a.tag.name.localeCompare(b.tag.name, "zh-CN"));
    if (!entries.length) continue;

    const expanded = expandedTagGroups.has(kind);
    const section = document.createElement("section");
    section.className = "facet";
    const title = document.createElement("h3");
    title.textContent = label;
    section.setAttribute("aria-label", label);
    const chips = document.createElement("div");
    chips.className = "chips";
    chips.id = "facet-tags-" + kind;
    const visible = expanded ? entries : entries.slice(0, COLLAPSED_TAG_COUNT);
    for (const {tag, count} of visible) chips.append(tagButton(tag, count));
    section.append(title, chips);

    if (entries.length > COLLAPSED_TAG_COUNT) {
      const button = document.createElement("button");
      button.type = "button";
      button.id = "facet-expand-" + kind;
      button.className = "facet-expand";
      button.textContent = expanded ? "收起" : "展开";
      button.setAttribute("aria-label", button.textContent + label);
      button.setAttribute("aria-controls", chips.id);
      button.setAttribute("aria-expanded", expanded);
      button.addEventListener("click", () => {
        if (expanded) expandedTagGroups.delete(kind);
        else expandedTagGroups.add(kind);
        renderLibrary();
        byId(button.id)?.focus({preventScroll: true});
      });
      section.append(button);
    }

    facets.append(section);
  }
  if (!known.size) showMessage(facets, "暂无可用标签");

  results.replaceChildren();
  results.classList.toggle("cover-grid", viewMode === "cover");
  byId("list-view").setAttribute("aria-pressed", viewMode === "list");
  byId("cover-view").setAttribute("aria-pressed", viewMode === "cover");
  for (const book of shown.slice(offset, offset + BOOKS_PER_PAGE)) {
    const entry = document.createElement("article");
    entry.className = "book";
    const link = document.createElement("a");
    link.href = "#book/" + book.id;
    if (viewMode === "cover") {
      const cover = document.createElement("img");
      cover.className = "cover-image";
      cover.loading = "lazy";
      cover.alt = "";
      cover.src = "/api/books/" + book.id + "/cover";
      link.append(cover);
    }
    link.append(document.createTextNode(book.name));
    entry.append(link);
    if (statuses[book.status]) {
      const status = document.createElement("p");
      status.className = "status";
      status.textContent = statuses[book.status];
      entry.append(status);
    }
    const chips = document.createElement("div");
    chips.className = "chips";
    for (const tag of book.tags.slice(0, BOOK_TAG_PREVIEW_COUNT)) chips.append(tagButton(tag));
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "book-edit";
    edit.textContent = "编辑标签";
    edit.addEventListener("click", () => openTagEditor(book));
    if (viewMode === "list") {
      chips.append(edit);
      entry.append(chips);
    } else {
      if (book.tags.length) entry.append(chips);
      entry.append(edit);
    }
    results.append(entry);
  }
  if (!shown.length) {
    const emptyMessage = query ? "没有符合搜索条件的同人志"
      : selected.size ? "没有同时包含所选标签的同人志" : favorites ? "暂无收藏，可在阅读时点击「收藏」" : "书库为空";
    showMessage(results, emptyMessage);
  }
  byId("pagination").hidden = pageCount === 1;
  renderPageLinks(pageCount);
  byId("jump-number").max = pageCount;
  byId("previous-page").disabled = bookPage === 1;
  byId("next-page").disabled = bookPage === pageCount;
}

function showMessage(container, message) {
  const text = document.createElement("p");
  text.className = "empty";
  text.textContent = message;
  container.replaceChildren(text);
}

function stopScroll() {
  if (frame !== null) cancelAnimationFrame(frame);
  frame = null;
  lastTime = null;
  remainder = 0;
  toggle.setAttribute("aria-pressed", "false");
  toggle.textContent = "自动滚动";
}

function scrollFrame(now) {
  if (lastTime !== null) {
    remainder += Math.min(now - lastTime, 100) * Number(speed.value) / 1000;
    const pixels = Math.floor(remainder);
    remainder -= pixels;
    pages.scrollTop += pixels;
  }
  if (pages.scrollTop + pages.clientHeight >= pages.scrollHeight - 1) {
    stopScroll();
    return;
  }
  lastTime = now;
  frame = requestAnimationFrame(scrollFrame);
}

function stopAutoPage() {
  clearTimeout(pageTimer);
  pageTimer = null;
  autoPageToggle.setAttribute("aria-pressed", "false");
  autoPageToggle.textContent = "自动翻页";
}

function currentScrollPage() {
  if (pages.scrollTop > 0 && pages.scrollTop + pages.clientHeight >= pages.scrollHeight - 1) {
    return pageImages.length - 1;
  }
  let first = 0;
  let last = pageImages.length - 1;
  while (first < last) {
    const middle = Math.ceil((first + last) / 2);
    if (pageImages[middle].offsetTop <= pages.scrollTop + 1) first = middle;
    else last = middle - 1;
  }
  return first;
}

function updateReaderControls() {
  const paged = readingMode !== "scroll";
  byId("reverse-click-option").hidden = readingMode !== "click";
  byId("reverse-swipe-option").hidden = readingMode !== "swipe";
  byId("reader-page-nav").hidden = !paged;
  byId("reader-page-number").textContent = pageImages.length
    ? (readingPage + 1) + " / " + pageImages.length : "";
  byId("reader-previous").disabled = readingPage === 0 || !pageImages.length;
  byId("reader-next").disabled = readingPage >= pageImages.length - 1;
  toggle.disabled = paged || !pageImages.length;
  speed.disabled = paged;
  autoPageToggle.disabled = pageImages.length < 2 || (paged && readingPage >= pageImages.length - 1);
}

function renderReadingMode() {
  pages.dataset.mode = readingMode;
  pageImages.forEach((image, index) => {
    image.hidden = readingMode !== "scroll" && index !== readingPage;
  });
  pages.scrollTop = readingMode === "scroll" ? (pageImages[readingPage]?.offsetTop ?? 0) : 0;
  pages.scrollLeft = 0;
  updateReaderControls();
}

function turnReaderPage(direction) {
  const next = readingPage + direction;
  if (next < 0 || next >= pageImages.length) return;
  if (readingMode === "scroll") {
    pages.scrollTop = pageImages[next].offsetTop;
  } else {
    pageImages[readingPage].hidden = true;
    pageImages[next].hidden = false;
    pages.scrollTop = 0;
    pages.scrollLeft = 0;
  }
  readingPage = next;
  updateReaderControls();
  if (readingPage === pageImages.length - 1) stopAutoPage();
  else if (pageTimer !== null) scheduleAutoPage();
}

function scheduleAutoPage() {
  clearTimeout(pageTimer);
  pageTimer = setTimeout(() => turnReaderPage(1), autoPageDelay.valueAsNumber * 1000);
}

function hidePageGuide() {
  pageGuideAnimation?.cancel();
  pageGuideAnimation = null;
  pageGuide.hidden = true;
}

function showPageGuide() {
  hidePageGuide();
  if (readingMode === "scroll") return;

  const click = readingMode === "click";
  const vertical = readingMode === "swipe-vertical";
  byId("page-guide-zones").hidden = !click;
  byId("page-guide-swipe").hidden = click;
  byId("page-guide-wheel").hidden = !vertical;
  if (click) {
    byId("page-guide-first").textContent = reverseClick.checked ? "下一页" : "上一页";
    byId("page-guide-second").textContent = reverseClick.checked ? "上一页" : "下一页";
  } else {
    const direction = vertical ? "up" : reverseSwipe.checked ? "right" : "left";
    const directions = {up: "上", right: "右", left: "左"};
    byId("page-guide-arrow").dataset.direction = direction;
    byId("page-guide-direction").textContent = "向" + directions[direction] + "滑动来翻页";
  }
  pageGuide.hidden = false;
  const keyframes = window.matchMedia("(prefers-reduced-motion: reduce)").matches
    ? [{opacity: 1}, {opacity: 1}]
    : [{opacity: 1}, {opacity: 1, offset: .65}, {opacity: 0}];
  pageGuideAnimation = pageGuide.animate(keyframes, 2400);
  pageGuideAnimation.onfinish = hidePageGuide;
}

function scheduleToolbarHide() {
  clearTimeout(toolbarTimer);
  if (!compactReader.matches || reader.hidden || readerToolbar.hidden) return;
  toolbarTimer = setTimeout(() => {
    if (readerToolbar.querySelector(":focus-visible")) return;
    readerToolbar.hidden = true;
    showToolbarButton.hidden = false;
  }, TOOLBAR_HIDE_DELAY);
}

function showReaderToolbar() {
  readerToolbar.hidden = false;
  showToolbarButton.hidden = true;
  scheduleToolbarHide();
}

for (const event of ["pointerdown", "pointerup", "input", "change", "focusout"]) {
  readerToolbar.addEventListener(event, scheduleToolbarHide);
}
compactReader.addEventListener("change", () => {
  if (!reader.hidden) showReaderToolbar();
});
showToolbarButton.addEventListener("click", () => {
  showReaderToolbar();
  byId("back").focus();
});
pages.addEventListener("pointerdown", event => {
  toolbarTapStart = readerToolbar.hidden ? {x: event.clientX, y: event.clientY} : null;
}, true);
pages.addEventListener("click", event => {
  const start = toolbarTapStart;
  toolbarTapStart = null;
  if (!readerToolbar.hidden || !start) return;
  const top = pages.getBoundingClientRect().top;
  const y = event.clientY - top;
  if (y < 0 || y >= TOOLBAR_TAP_HEIGHT
      || Math.hypot(event.clientX - start.x, event.clientY - start.y) > 12) return;
  event.stopImmediatePropagation();
  showReaderToolbar();
}, true);

function resetReader() {
  clearTimeout(toolbarTimer);
  toolbarTapStart = null;
  stopScroll();
  hidePageGuide();
  stopAutoPage();
  resetPageGestures();
  pageImages = [];
  readingPage = 0;
  updateReaderControls();
}

async function route() {
  const id = Number(location.hash.match(/^#book\/(\d+)$/)?.[1]);
  const book = books.find(item => item.id === id);
  document.title = book ? book.name : libraryTitle;
  if (!book) {
    loadSequence++;
    activeBook = null;
    resetReader();
    reader.hidden = true;
    library.hidden = false;
    pages.replaceChildren();
    return;
  }
  favoriteToggle.setAttribute("aria-pressed", String(book.favorite));
  favoriteToggle.textContent = book.favorite ? "取消收藏" : "收藏";
  favoriteToggle.disabled = savingFavorites.has(book.id);
  if (activeBook === book.id) return;
  byId("favorite-error").hidden = true;
  activeBook = book.id;
  const sequence = ++loadSequence;
  resetReader();
  library.hidden = true;
  reader.hidden = false;
  showReaderToolbar();
  byId("reading-title").textContent = book.name;
  showMessage(pages, "正在打开书籍…");
  pages.scrollTop = 0;
  pages.focus({preventScroll: true});

  const endpoint = "/api/books/" + book.id + "/pages";
  try {
    const response = await fetch(endpoint);
    if (!response.ok) throw new Error("PDF");
    const dimensions = await response.json();
    if (sequence !== loadSequence) return;
    const fragment = document.createDocumentFragment();
    dimensions.forEach(([width, height], index) => {
      const page = document.createElement("img");
      page.alt = "第 " + (index + 1) + " 页";
      page.style.aspectRatio = width + " / " + height;
      page.loading = index === 0 ? "eager" : "lazy";
      page.decoding = "async";
      page.draggable = false;
      page.src = endpoint + "/" + (index + 1);
      fragment.append(page);
    });
    pageImages = [...fragment.children];
    pages.replaceChildren(fragment);
    renderReadingMode();
  } catch {
    if (sequence === loadSequence) showMessage(pages, "无法打开此书籍");
  }
}

speed.addEventListener("input", () => {
  byId("speed-value").value = speed.value;
  saveReaderPreferences();
});

function resizePages() {
  const scale = Number(pageSize.value);
  const relativeTop = pages.scrollTop / Math.max(1, pages.scrollHeight);
  byId("page-size-value").value = scale + "%";
  pages.style.setProperty("--page-width", scale + "%");
  pages.style.setProperty("--page-max-width", (scale * 10) + "px");
  pages.scrollTop = relativeTop * pages.scrollHeight;
}

pageSize.addEventListener("input", resizePages);
resizePages();
toggle.addEventListener("click", () => {
  if (frame !== null) {
    stopScroll();
    return;
  }
  stopAutoPage();
  toggle.setAttribute("aria-pressed", "true");
  toggle.textContent = "暂停滚动";
  frame = requestAnimationFrame(scrollFrame);
});
const modeControls = [...document.querySelectorAll('input[name="reader-mode"]')];

let savedPageDelay = autoPageDelay.valueAsNumber;

function restoreReaderPreferences() {
  try {
    const preferences = JSON.parse(localStorage.getItem("reader-preferences"));
    if (!preferences) return;
    const savedMode = modeControls.find(control => control.value === preferences.mode);
    if (savedMode) {
      savedMode.checked = true;
      readingMode = savedMode.value;
    }
    if (Number.isFinite(preferences.scrollSpeed)) {
      speed.value = preferences.scrollSpeed;
      byId("speed-value").value = speed.value;
    }
    if (Number.isFinite(preferences.pageDelay)) {
      autoPageDelay.value = preferences.pageDelay;
      if (autoPageDelay.validity.valid) savedPageDelay = autoPageDelay.valueAsNumber;
      else autoPageDelay.value = savedPageDelay;
    }
    reverseClick.checked = preferences.reverseClick === true;
    reverseSwipe.checked = preferences.reverseSwipe === true;
  } catch {
    // Keep the reader defaults when browser storage is unavailable.
  }
}

function saveReaderPreferences() {
  try {
    localStorage.setItem("reader-preferences", JSON.stringify({
      mode: readingMode,
      scrollSpeed: speed.valueAsNumber,
      pageDelay: savedPageDelay,
      reverseClick: reverseClick.checked,
      reverseSwipe: reverseSwipe.checked,
    }));
  } catch {
    // The current reader session can still use these options.
  }
}

restoreReaderPreferences();
for (const control of modeControls) {
  control.addEventListener("change", () => {
    if (readingMode === "scroll") readingPage = currentScrollPage();
    readingMode = control.value;
    saveReaderPreferences();
    stopScroll();
    stopAutoPage();
    resetPageGestures();
    renderReadingMode();
    showPageGuide();
  });
}

reverseClick.addEventListener("change", () => {
  saveReaderPreferences();
  if (readingMode === "click") showPageGuide();
});
reverseSwipe.addEventListener("change", () => {
  saveReaderPreferences();
  if (readingMode === "swipe") showPageGuide();
});

byId("reader-previous").addEventListener("click", () => turnReaderPage(-1));
byId("reader-next").addEventListener("click", () => turnReaderPage(1));

function resetPageGestures() {
  swipeStart = null;
  wheelDistance = 0;
  lastWheelAt = -Infinity;
  wheelLockedUntil = -Infinity;
}

function canPanVertically(direction, top = pages.scrollTop) {
  const maximum = pages.scrollHeight - pages.clientHeight;
  return direction > 0 ? top < maximum - 1 : top > 1;
}

pages.addEventListener("click", event => {
  if (readingMode !== "click") return;
  const middle = pages.getBoundingClientRect().left + pages.clientWidth / 2;
  const direction = event.clientX < middle ? -1 : 1;
  turnReaderPage(reverseClick.checked ? -direction : direction);
});

pages.addEventListener("pointerdown", event => {
  if (!["swipe", "swipe-vertical"].includes(readingMode) || !event.isPrimary || event.button !== 0) return;
  const bounds = pages.getBoundingClientRect();
  if (event.clientX >= bounds.left + pages.clientWidth || event.clientY >= bounds.top + pages.clientHeight) return;
  swipeStart = {
    id: event.pointerId, x: event.clientX, y: event.clientY, scrollTop: pages.scrollTop, panning: false,
  };
  pages.setPointerCapture(event.pointerId);
});

pages.addEventListener("pointermove", event => {
  if (readingMode !== "swipe-vertical" || swipeStart?.id !== event.pointerId) return;
  const delta = swipeStart.y - event.clientY;
  if (!swipeStart.panning && (Math.abs(delta) < 6
      || Math.abs(delta) <= Math.abs(event.clientX - swipeStart.x)
      || !canPanVertically(delta, swipeStart.scrollTop))) return;
  swipeStart.panning = true;
  pages.scrollTop = swipeStart.scrollTop + delta;
});

pages.addEventListener("pointercancel", event => {
  if (swipeStart?.id === event.pointerId) swipeStart = null;
});
pages.addEventListener("pointerup", event => {
  if (swipeStart?.id !== event.pointerId) return;
  const dx = event.clientX - swipeStart.x;
  const dy = event.clientY - swipeStart.y;
  const {panning} = swipeStart;
  swipeStart = null;
  if (panning) return;

  const horizontal = readingMode === "swipe";
  const movement = horizontal ? dx : dy;
  const crossMovement = horizontal ? dy : dx;
  if (Math.abs(movement) < SWIPE_DISTANCE || Math.abs(movement) <= Math.abs(crossMovement) * 1.3) return;
  const direction = movement < 0 ? 1 : -1;
  turnReaderPage(horizontal && reverseSwipe.checked ? -direction : direction);
});

pages.addEventListener("wheel", event => {
  if (readingMode !== "swipe-vertical" || event.ctrlKey || event.shiftKey
      || Math.abs(event.deltaY) <= Math.abs(event.deltaX)) return;
  const now = performance.now();
  if (now < wheelLockedUntil) {
    event.preventDefault();
    return;
  }
  if (canPanVertically(event.deltaY)) {
    wheelDistance = 0;
    return;
  }

  event.preventDefault();
  const multiplier = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? pages.clientHeight : 1;
  const delta = event.deltaY * multiplier;
  if (now - lastWheelAt > WHEEL_GESTURE_GAP || Math.sign(delta) !== Math.sign(wheelDistance)) {
    wheelDistance = 0;
  }
  lastWheelAt = now;
  wheelDistance += delta;
  if (Math.abs(wheelDistance) < WHEEL_PAGE_DISTANCE) return;

  const direction = Math.sign(wheelDistance);
  wheelDistance = 0;
  const previous = readingPage;
  turnReaderPage(direction);
  if (previous !== readingPage) wheelLockedUntil = now + WHEEL_PAGE_COOLDOWN;
}, {passive: false});

pages.addEventListener("keydown", event => {
  if (readingMode === "scroll" || !["ArrowLeft", "ArrowRight"].includes(event.key)) return;
  event.preventDefault();
  turnReaderPage(event.key === "ArrowLeft" ? -1 : 1);
});

autoPageToggle.addEventListener("click", () => {
  if (pageTimer !== null) {
    stopAutoPage();
    return;
  }
  if (!autoPageDelay.reportValidity()) return;
  if (readingMode === "scroll") readingPage = currentScrollPage();
  stopScroll();
  if (readingPage >= pageImages.length - 1) return;
  autoPageToggle.setAttribute("aria-pressed", "true");
  autoPageToggle.textContent = "暂停翻页";
  scheduleAutoPage();
});

autoPageDelay.addEventListener("input", () => {
  if (autoPageDelay.validity.valid) {
    savedPageDelay = autoPageDelay.valueAsNumber;
    saveReaderPreferences();
  }
  if (pageTimer === null) return;
  if (autoPageDelay.validity.valid) scheduleAutoPage();
  else stopAutoPage();
});

favoritesOnly.addEventListener("click", () => {
  favoritesOnly.setAttribute("aria-pressed", favoritesOnly.getAttribute("aria-pressed") !== "true");
  bookPage = 1;
  renderLibrary();
});

favoriteToggle.addEventListener("click", async () => {
  const book = books.find(item => item.id === activeBook);
  if (!book || savingFavorites.has(book.id)) return;
  savingFavorites.add(book.id);
  favoriteToggle.disabled = true;
  byId("favorite-error").hidden = true;
  try {
    const response = await fetch("/api/books/" + book.id + "/favorite", {
      method: "PUT",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({favorite: !book.favorite}),
    });
    if (!response.ok) throw new Error("favorite");
    const result = await response.json();
    const current = books.find(item => item.id === book.id);
    if (current) current.favorite = result.favorite;
    renderLibrary();
    refresh();
  } catch {
    if (activeBook === book.id) byId("favorite-error").hidden = false;
  } finally {
    savingFavorites.delete(book.id);
    route();
  }
});

bookSearch.addEventListener("input", () => {
  bookPage = 1;
  renderLibrary();
});

byId("clear").addEventListener("click", () => {
  selected.clear();
  bookPage = 1;
  renderLibrary();
});
function renderPageLinks(total) {
  const links = byId("page-links");
  links.replaceChildren();
  const start = Math.max(2, Math.min(bookPage - 1, total - 4));
  const end = Math.min(total - 1, Math.max(bookPage + 1, 5));
  const visible = new Set([1, total]);
  for (let page = start; page <= end; page++) visible.add(page);
  let previous = 0;
  function addPage(page) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = page;
    button.setAttribute("aria-label", "第 " + page + " 页");
    if (page === bookPage) button.setAttribute("aria-current", "page");
    button.addEventListener("click", () => changePage(page));
    links.append(button);
  }
  for (const page of [...visible].sort((a, b) => a - b)) {
    if (page - previous === 2) addPage(previous + 1);
    if (page - previous > 2) links.append("…");
    addPage(page);
    previous = page;
  }
}

function changePage(page) {
  bookPage = page;
  renderLibrary();
  byId("results-title").scrollIntoView({block: "start"});
}

byId("page-jump").addEventListener("submit", event => {
  event.preventDefault();
  changePage(byId("jump-number").valueAsNumber);
  byId("jump-number").value = "";
});
byId("previous-page").addEventListener("click", () => changePage(bookPage - 1));
byId("next-page").addEventListener("click", () => changePage(bookPage + 1));
window.addEventListener("hashchange", () => {
  if (byId("setup").hidden && initialized) route();
});

const jobBanner = byId("job");
const jobFill = byId("job-fill");
const jobText = byId("job-text");
let jobPhase = "";
let statusTimer = null;

function showJob(status) {
  let label = "";
  const count = status.total ? " " + status.done + "/" + status.total : "…";
  if (status.phase === "discover") label = "正在扫描文件夹" + count;
  if (status.phase === "scan") label = "正在写入书库" + count;
  if (status.phase === "index") label = "正在匹配标签" + count;
  if (status.queued) label += " · 已有任务排队";
  if (status.error) label = status.error;
  jobBanner.classList.toggle("error", Boolean(status.error));
  if (!label) {
    jobBanner.hidden = true;
    return;
  }
  jobBanner.hidden = false;
  jobText.textContent = label;
  jobFill.parentElement.hidden = Boolean(status.error);
  if (status.total > 0 && (status.phase === "scan" || status.phase === "index")) {
    jobFill.classList.remove("indeterminate");
    jobFill.style.width = Math.min(100, Math.round(status.done * 100 / status.total)) + "%";
  } else {
    jobFill.classList.add("indeterminate");
    jobFill.style.width = "100%";
  }
}

let statusSequence = 0;
async function pollStatus() {
  clearTimeout(statusTimer);
  const sequence = ++statusSequence;
  try {
    const response = await fetch("/api/status", {cache: "no-store"});
    if (!response.ok) throw new Error("status");
    const status = await response.json();
    if (sequence !== statusSequence) return;
    const wasBusy = Boolean(jobPhase);
    jobPhase = status.phase || "";
    showJob(status);
    if (status.running) statusTimer = setTimeout(pollStatus, 800);
    else if (wasBusy || indexing) refresh();
  } catch {
    if (sequence === statusSequence) statusTimer = setTimeout(pollStatus, 3000);
  }
}

async function refresh() {
  clearTimeout(refreshTimer);
  const sequence = ++refreshSequence;
  try {
    const response = await fetch("/api/library", {cache: "no-store"});
    if (!response.ok) throw new Error("library");
    const updated = await response.json();
    if (sequence !== refreshSequence) return;
    const running = response.headers.get("X-Indexing") === "1";
    if (!initialized || (running && !indexing)) pollStatus();
    if (!initialized || indexing !== running || JSON.stringify(books) !== JSON.stringify(updated)) {
      initialized = true;
      indexing = running;
      books = updated;
      renderLibrary();
      route();
    }
    if (running || !document.hidden) {
      refreshTimer = setTimeout(refresh, running ? 2500 : 10000);
    }
  } catch {
    if (sequence !== refreshSequence) return;
    initialized = false;
    byId("summary").textContent = "书库加载失败，正在重试";
    refreshTimer = setTimeout(refresh, 5000);
  }
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && byId("setup").hidden) refresh();
});
const downloaderUrl = new URL(window.location.origin);
downloaderUrl.protocol = "http:";
downloaderUrl.port = "8099";
byId("downloader-link").href = downloaderUrl.href;

const libraryRefreshButton = byId("library-refresh");
const libraryRefreshStatus = byId("library-refresh-status");

libraryRefreshButton.addEventListener("click", async () => {
  libraryRefreshButton.disabled = true;
  libraryRefreshStatus.hidden = false;
  libraryRefreshStatus.textContent = "正在扫描书库…";
  try {
    const response = await fetch("/api/library/refresh", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: "{}",
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "刷新书库失败");
    libraryRefreshStatus.hidden = true;
    pollStatus();
    await refresh();
  } catch (error) {
    libraryRefreshStatus.textContent = error.message;
  } finally {
    libraryRefreshButton.disabled = false;
  }
});

for (const mode of ["list", "cover"]) {
  byId(mode + "-view").addEventListener("click", () => {
    viewMode = mode;
    try {
      localStorage.setItem("library-view", mode);
    } catch {
      // The view can still change when storage is unavailable.
    }
    renderLibrary();
  });
}

const aliasesDialog = byId("tag-aliases");
const aliasesForm = byId("aliases-form");
const aliasKind = byId("alias-kind");
const aliasSource = byId("alias-source");
const aliasTarget = byId("alias-target");
const aliasesStatus = byId("aliases-status");
const aliasesExpand = byId("aliases-expand");
const ALIAS_PREVIEW_COUNT = 5;
let aliases = [];
let aliasesExpanded = false;

const aliasSuggestions = [
  attachTagSuggestions(aliasSource, aliasKind, aliasesDialog, true),
  attachTagSuggestions(aliasTarget, aliasKind, aliasesDialog, true),
];

function renderAliases() {
  const remaining = aliases.length - ALIAS_PREVIEW_COUNT;
  if (remaining <= 0) aliasesExpanded = false;
  const visible = aliasesExpanded ? aliases : aliases.slice(0, ALIAS_PREVIEW_COUNT);
  const entries = visible.map(alias => {
    const item = document.createElement("li");
    const label = document.createElement("span");
    label.textContent = groups[alias.kind] + " · " + alias.alias + " 合并到 " + alias.target;
    const undo = document.createElement("button");
    undo.type = "button";
    undo.textContent = "撤销";
    undo.setAttribute("aria-label", "撤销合并 " + alias.alias);
    undo.addEventListener("click", () => updateAliases("DELETE", alias));
    item.append(label, undo);
    return item;
  });
  byId("aliases-list").replaceChildren(...entries);
  aliasesExpand.hidden = remaining <= 0;
  aliasesExpand.textContent = aliasesExpanded ? "收起合并记录" : "展开其余 " + remaining + " 条";
  aliasesExpand.setAttribute("aria-expanded", aliasesExpanded);
}

async function updateAliases(method, values) {
  aliasSuggestions.forEach(suggestions => suggestions.clear());
  aliasesStatus.textContent = "";
  const buttons = [...aliasesDialog.querySelectorAll("form button, li button")];
  buttons.forEach(button => { button.disabled = true; });
  try {
    const response = await fetch("/api/tag-aliases", {
      method,
      headers: values ? {"Content-Type": "application/json"} : {},
      body: values ? JSON.stringify(values) : undefined,
      cache: "no-store",
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "更新合并标签失败");
    aliases = result;
    if (method !== "GET") {
      await refresh();
      if (method === "POST") {
        aliasSource.value = "";
        aliasesStatus.textContent = "标签已合并";
      } else {
        aliasesStatus.textContent = "已撤销合并";
      }
    }
    renderAliases();
  } catch (error) {
    aliasesStatus.textContent = error.message;
  } finally {
    buttons.forEach(button => { button.disabled = false; });
  }
}

aliasesExpand.addEventListener("click", () => {
  aliasesExpanded = !aliasesExpanded;
  renderAliases();
});
byId("aliases-open").addEventListener("click", () => {
  aliasesExpanded = false;
  renderAliases();
  aliasesDialog.showModal();
  updateAliases("GET");
});
byId("aliases-close").addEventListener("click", () => aliasesDialog.close());
aliasKind.addEventListener("change", () => {
  aliasSource.value = "";
  aliasTarget.value = "";
  aliasSuggestions.forEach(suggestions => suggestions.clear());
});
aliasesForm.addEventListener("submit", event => {
  event.preventDefault();
  updateAliases("POST", {
    kind: aliasKind.value,
    alias: aliasSource.value.trim(),
    target: aliasTarget.value.trim(),
  });
});

const tagEditor = byId("tag-editor");
const editableTags = byId("editable-tags");
const tagForm = byId("tag-form");
const tagName = byId("tag-name");
const tagKind = byId("tag-kind");
const tagSuggestions = attachTagSuggestions(tagName, tagKind, tagEditor);
const tagStatus = byId("tag-status");
let editingBookId = null;

function attachTagSuggestions(input, category, dialog, merge = false) {
  const list = byId(input.getAttribute("aria-controls"));
  let timer;
  let sequence = 0;
  let active = -1;

  function clear() {
    clearTimeout(timer);
    sequence++;
    active = -1;
    list.hidden = true;
    list.replaceChildren();
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  }

  function choose(name) {
    input.value = name;
    input.focus();
    clear();
  }

  function suggest() {
    clear();
    const query = input.value.trim();
    if (!query && !merge) return;

    const requested = sequence;
    const params = new URLSearchParams({kind: category.value, q: query});
    if (merge) params.set("scope", "merge");
    timer = setTimeout(async () => {
      try {
        const response = await fetch("/api/tags/suggestions?" + params, {cache: "no-store"});
        if (!response.ok) return;
        const matches = await response.json();
        if (requested !== sequence || !dialog.open || !matches.length) return;

        const options = matches.map((name, index) => {
          const option = document.createElement("li");
          option.id = list.id + "-" + index;
          option.setAttribute("role", "option");
          option.setAttribute("aria-selected", "false");
          option.textContent = name;
          option.addEventListener("pointerdown", event => event.preventDefault());
          option.addEventListener("click", () => choose(name));
          return option;
        });
        list.replaceChildren(...options);
        list.hidden = false;
        input.setAttribute("aria-expanded", "true");
      } catch {
        // Manual entry is still available if suggestions cannot be loaded.
      }
    }, 150);
  }

  input.addEventListener("input", suggest);
  input.addEventListener("blur", clear);
  dialog.addEventListener("close", clear);
  if (merge) input.addEventListener("focus", suggest);
  input.addEventListener("keydown", event => {
    if (event.isComposing || list.hidden) return;
    const options = [...list.children];
    if (event.key === "Escape") {
      event.preventDefault();
      clear();
    } else if (event.key === "Enter" && active >= 0) {
      event.preventDefault();
      choose(options[active].textContent);
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      active = event.key === "ArrowDown"
        ? (active + 1) % options.length
        : active <= 0 ? options.length - 1 : active - 1;
      options.forEach((option, index) => option.setAttribute("aria-selected", index === active));
      const option = options[active];
      input.setAttribute("aria-activedescendant", option.id);
      option.scrollIntoView({block: "nearest"});
    }
  });
  return {clear, suggest};
}

tagKind.addEventListener("change", tagSuggestions.suggest);

function showEditableTags(tags) {
  editableTags.replaceChildren();
  for (const tag of tags) {
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = groups[tag.kind] + " · " + tag.name + " ×";
    remove.setAttribute("aria-label", "删除" + groups[tag.kind] + " " + tag.name);
    remove.addEventListener("click", () => editTag(tag, false));
    editableTags.append(remove);
  }
  if (!tags.length) showMessage(editableTags, "暂无标签");
}

function openTagEditor(book) {
  editingBookId = book.id;
  tagForm.reset();
  tagSuggestions.clear();
  tagStatus.textContent = "";
  byId("tag-book-name").textContent = book.name;
  const source = byId("tag-book-source");
  source.hidden = !book.tag_source;
  source.textContent = book.tag_source === "nhentai" ? "自动标签来源 · nHentai" : "自动标签来源 · JM";
  showEditableTags(book.tags);
  tagEditor.showModal();
  tagName.focus();
}

async function editTag(tag, present) {
  const bookId = editingBookId;
  const controls = [...tagEditor.querySelectorAll("#editable-tags button, #tag-form button")];
  controls.forEach(control => { control.disabled = true; });
  tagStatus.textContent = "";
  try {
    const response = await fetch("/api/books/" + bookId + "/tags", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({...tag, present}),
    });
    if (!response.ok) throw new Error("保存标签失败，请刷新书库后重试。");
    const tags = await response.json();
    if (tagEditor.open && editingBookId === bookId) {
      showEditableTags(tags);
      if (present) tagName.value = "";
      tagName.focus();
      tagStatus.textContent = present ? "标签已添加" : "标签已删除";
    }
    refresh();
  } catch (error) {
    if (tagEditor.open && editingBookId === bookId) tagStatus.textContent = error.message;
  } finally {
    controls.forEach(control => { control.disabled = false; });
  }
}

byId("tag-editor-close").addEventListener("click", () => tagEditor.close());
tagForm.addEventListener("submit", event => {
  event.preventDefault();
  const name = tagName.value.trim();
  if (name) {
    tagSuggestions.clear();
    editTag({kind: tagKind.value, name}, true);
  }
});

const settings = byId("settings");
const settingsAuth = byId("settings-auth");
const settingsForm = byId("settings-form");
const settingsStatus = byId("settings-status");
let adminPassword = "";

const DIR_FIELDS = {pdf_dirs: "pdf-dirs", images_dirs: "images-dirs", zip_dirs: "zip-dirs"};

function dirRow(container, value) {
  const row = document.createElement("div");
  row.className = "dir-row";
  const input = document.createElement("input");
  input.type = "text";
  input.value = value || "";
  const type = container.id.replace("setup-", "").replace("-dirs", "");
  input.placeholder = "books/" + type;
  input.setAttribute("aria-label", ({pdf: "PDF", images: "图片", zip: "ZIP"})[type] + " 路径");
  input.spellcheck = false;
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "dir-remove";
  remove.textContent = "删除";
  remove.setAttribute("aria-label", "删除这个路径");
  remove.addEventListener("click", () => {
    row.remove();
    if (!container.children.length) container.append(dirRow(container, ""));
  });
  row.append(input, remove);
  return row;
}

function setDirs(container, values) {
  const list = (values || []).filter(value => typeof value === "string" && value.trim());
  container.replaceChildren(...(list.length ? list : [""]).map(value => dirRow(container, value)));
}

function readDirs(container) {
  return [...container.querySelectorAll(".dir-row input")]
    .map(input => input.value.trim()).filter(Boolean);
}

function pathSettings(prefix = "") {
  const target = {split_images: byId(prefix + "split-images").checked};
  for (const field of Object.keys(DIR_FIELDS)) {
    const id = prefix + DIR_FIELDS[field];
    target[field] = readDirs(byId(id));
  }
  return target;
}

document.addEventListener("click", event => {
  const button = event.target.closest(".dir-add");
  if (!button) return;
  const container = byId(button.dataset.target);
  const row = dirRow(container, "");
  container.append(row);
  row.querySelector("input").focus();
});

const previewDialog = byId("preview-dialog");
const previewBody = byId("preview-body");
const previewSummary = byId("preview-summary");

function renderPreview(result) {
  previewBody.replaceChildren();
  previewSummary.textContent = result.total
    ? "共识别到 " + result.total + " 本，确认无误后再保存并扫描。"
    : "没有识别到书籍，请检查路径是否正确。";
  const kinds = {pdf: "PDF", images: "图片", zips: "ZIP"};
  if (!result.sources.length) {
    showMessage(previewBody, "还没有配置任何路径");
    return;
  }
  for (const source of result.sources) {
    const section = document.createElement("section");
    const title = document.createElement("h3");
    title.textContent = (kinds[source.kind] || source.kind) + " · " + source.count + " 本";
    const root = document.createElement("p");
    root.className = "preview-path";
    root.textContent = source.root;
    const names = document.createElement("p");
    names.className = "preview-names";
    names.textContent = source.count ? source.names.join(" · ") + (source.truncated ? " …" : "") : "（空）";
    section.append(title, root, names);
    previewBody.append(section);
  }
}

let previewSequence = 0;
async function runPreview(prefix) {
  const sequence = ++previewSequence;
  const payload = pathSettings(prefix);
  previewSummary.textContent = "正在识别书籍，请稍候…";
  previewBody.replaceChildren();
  previewDialog.showModal();
  try {
    const headers = {"Content-Type": "application/json"};
    if (adminPassword) headers["X-Admin-Password"] = encodeURIComponent(adminPassword);
    const response = await fetch("/api/preview", {
      method: "POST", headers, body: JSON.stringify(payload), cache: "no-store",
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || "预览失败");
    if (sequence === previewSequence) renderPreview(result);
  } catch (error) {
    if (sequence === previewSequence) previewSummary.textContent = error.message;
  }
}

previewDialog.addEventListener("close", () => {
  previewSequence++;
  previewBody.replaceChildren();
});
byId("preview-close").addEventListener("click", () => previewDialog.close());
byId("settings-preview").addEventListener("click", () => runPreview(""));
byId("setup-preview").addEventListener("click", () => runPreview("setup-"));

function settingsRequest(values) {
  const headers = {};
  if (adminPassword) headers["X-Admin-Password"] = encodeURIComponent(adminPassword);
  if (values) headers["Content-Type"] = "application/json";
  return fetch("/api/settings", {
    method: values ? "POST" : "GET",
    headers,
    body: values ? JSON.stringify(values) : undefined,
    cache: "no-store",
  });
}

function showSettings(config) {
  settingsAuth.hidden = true;
  settingsForm.hidden = false;
  for (const [field, id] of Object.entries(DIR_FIELDS)) setDirs(byId(id), config[field]);
  byId("split-images").checked = config.split_images;
  byId("fuzzy-jm").checked = config.fuzzy_jm;
  byId("jm-username").value = config.jm_username;
  byId("jm-password").value = "";
  byId("jm-password").placeholder = config.has_password ? "已保存，留空保留" : "";
  byId("nhentai-api-key").value = "";
  byId("nhentai-api-key").placeholder = config.has_nhentai_api_key ? "已保存，留空保留" : "";
  byId("clear-nhentai-key-option").hidden = !config.has_nhentai_api_key;
  byId("clear-nhentai-api-key").checked = false;
}

async function loadSettings() {
  try {
    const response = await settingsRequest();
    if (response.status === 403) {
      settingsAuth.hidden = false;
      settingsForm.hidden = true;
      settingsStatus.textContent = adminPassword ? "管理员密码不正确。" : "请输入管理员密码。";
      return;
    }
    if (!response.ok) throw new Error("无法读取设置");
    settingsStatus.textContent = "";
    showSettings(await response.json());
  } catch (error) {
    settingsStatus.textContent = error.message;
  }
}

byId("settings-open").addEventListener("click", () => {
  settings.showModal();
  loadSettings();
});
byId("settings-close").addEventListener("click", () => settings.close());
settings.addEventListener("close", () => {
  byId("jm-password").value = "";
  byId("nhentai-api-key").value = "";
  byId("clear-nhentai-api-key").checked = false;
  byId("admin-password").value = "";
  adminPassword = "";
  settingsForm.hidden = true;
  settingsAuth.hidden = true;
  settingsStatus.textContent = "";
});
settingsAuth.addEventListener("submit", event => {
  event.preventDefault();
  adminPassword = byId("admin-password").value;
  byId("admin-password").value = "";
  loadSettings();
});
settingsForm.addEventListener("submit", async event => {
  event.preventDefault();
  const buttons = [...settingsForm.querySelectorAll("button")];
  buttons.forEach(button => { button.disabled = true; });
  try {
    const response = await settingsRequest({
      ...pathSettings(),
      fuzzy_jm: byId("fuzzy-jm").checked,
      rescan: event.submitter?.value === "rescan",
      jm_username: byId("jm-username").value,
      jm_password: byId("jm-password").value,
      nhentai_api_key: byId("nhentai-api-key").value.trim(),
      clear_nhentai_api_key: byId("clear-nhentai-api-key").checked,
      refresh: event.submitter?.value === "refresh",
    });
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      throw new Error(result.error || "保存设置失败");
    }
    const config = await response.json();
    if (settings.open) {
      showSettings(config);
      pollStatus();
      settingsStatus.textContent = config.scan_started
        ? "配置已保存，" + (config.queued ? "任务已排队。" : "可在书库查看更新进度。")
        : "配置已保存。";
    }
    refresh();
  } catch (error) {
    if (settings.open) settingsStatus.textContent = error.message;
  } finally {
    buttons.forEach(button => { button.disabled = false; });
  }
});

const setupForm = byId("setup-form");
const setupPanels = [...setupForm.querySelectorAll(".setup-panel")];
const setupNext = byId("setup-next");
const setupError = byId("setup-error");
let setupStep = 0;
let canPreview = false;

function showSetupStep(step) {
  setupStep = step;
  setupPanels.forEach((panel, index) => { panel.hidden = index !== step; });
  byId("setup-step").textContent = "第 " + (step + 1) + " 步，共 " + setupPanels.length + " 步";
  byId("setup-back").hidden = step === 0;
  byId("setup-preview").hidden = !canPreview || step < 2;
  setupNext.textContent = step === setupPanels.length - 1 ? "保存配置" : "下一步";
  setupPanels[step].querySelector("input").focus();
}

function showRestartMessage() {
  setupForm.reset();
  setupForm.hidden = true;
  byId("setup-step").textContent = "";
  byId("setup-complete").hidden = false;
}

byId("setup-back").addEventListener("click", () => {
  setupError.textContent = "";
  showSetupStep(setupStep - 1);
});

setupForm.addEventListener("submit", async event => {
  event.preventDefault();
  setupError.textContent = "";
  const admin = byId("setup-admin").value;
  const username = byId("setup-jm-username").value.trim();
  const password = byId("setup-jm-password").value;
  if (setupStep === 0 && (!admin.trim() || admin !== byId("setup-confirm").value)) {
    setupError.textContent = "请输入管理员密码，并确认两次输入一致。";
    return;
  }
  if (setupStep === 1 && Boolean(username) !== Boolean(password)) {
    setupError.textContent = "JM 账号和密码需要同时填写，或同时留空。";
    return;
  }
  if (setupStep < setupPanels.length - 1) {
    showSetupStep(setupStep + 1);
    return;
  }

  setupNext.disabled = true;
  byId("setup-back").disabled = true;
  try {
    const response = await fetch("/api/setup", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        admin_password: admin,
        jm_username: username,
        jm_password: password,
        nhentai_api_key: byId("setup-nhentai-api-key").value.trim(),
        ...pathSettings("setup-"),
        fuzzy_jm: byId("setup-fuzzy-jm").checked,
      }),
    });
    if (response.status === 409) {
      await initialize();
      return;
    }
    const result = await response.json();
    if (!response.ok) {
      const field = Object.keys(DIR_FIELDS).findIndex(name => result.error?.includes(name));
      if (field >= 0) showSetupStep(field + 2);
      throw new Error(result.error || "保存配置失败");
    }
    showRestartMessage();
  } catch (error) {
    setupError.textContent = error.message;
  } finally {
    setupNext.disabled = false;
    byId("setup-back").disabled = false;
  }
});

async function initialize() {
  try {
    const response = await fetch("/api/setup", {cache: "no-store"});
    if (!response.ok) throw new Error("setup status");
    const state = await response.json();
    if (state.setup_required || state.restart_required) {
      library.hidden = true;
      byId("setup").hidden = false;
      if (state.restart_required) showRestartMessage();
      else {
        setupForm.hidden = false;
        canPreview = state.can_preview;
        for (const [field, id] of Object.entries(DIR_FIELDS)) {
          setDirs(byId("setup-" + id), state.default_paths[field]);
        }
        showSetupStep(0);
      }
      return;
    }
    byId("setup").hidden = true;
    library.hidden = false;
    refresh();
  } catch {
    byId("setup").hidden = false;
    byId("setup-step").textContent = "无法读取配置状态，正在重试…";
    setupForm.hidden = true;
    setTimeout(initialize, 3000);
  }
}

initialize();
