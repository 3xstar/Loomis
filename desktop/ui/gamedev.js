/* Game files stay local; the embedded backend handles the configured model. */
(() => {
  const byId = (id) => document.getElementById("local-games-" + id);
  const dialog = byId("dialog");
  const workspace = document.getElementById("app-screen");
  const form = byId("form");
  const fields = byId("fields");
  const model = byId("model");
  const brief = byId("request");
  const picker = byId("picker");
  const workflow = byId("workflow");
  const libraryList = document.getElementById("game-library-list");
  const gameLibrarySearch = createLibrarySearch("game", renderLibrary);
  const recentList = document.getElementById("sidebar-game-list");
  const libraryPage = document.getElementById("game-library");
  const shelfSwitch = document.getElementById("workspace-shelf-switch");
  const createButtons = ["new-game-button", "game-library-create", "welcome-create-game"].map(id => document.getElementById(id));
  const engineButtons = [...picker.querySelectorAll("[data-engine]")];
  const engines = {
    godot4: {
      name: "Godot 4", art: "godot", format: "2D · project.godot", create: "Новая игра в Godot",
      intro: "Создайте 2D-паркур: платформы, чекпоинты и финиш. Для запроса к модели нужен интернет; файлы игры и материалы остаются на этом ПК.",
      briefLabel: "ТЗ для 2D-паркура",
      example: "Например: сделай три платформы и чекпоинт перед самым длинным прыжком.",
      setup: "Чтобы открыть сборку, выберите исполняемый файл Godot 4.3 или новее, а не папку и не ярлык.",
    },
    "roblox-studio": {
      name: "Roblox Studio", art: "roblox", format: "3D · .rbxlx", create: "Новая игра в Roblox Studio",
      intro: "Создайте 3D-обби и сохраните редактируемый файл .rbxlx. Для запроса к модели нужен интернет; Loomis не публикует игру в Roblox.",
      briefLabel: "ТЗ для Roblox-обби",
      example: "Например: собери обби с зелёным чекпоинтом, лавой и финишем на верхней площадке.",
      setup: "Выберите установленный RobloxStudioBeta.exe или RobloxStudio.exe, а не ярлык и не установщик. Loomis не публикует игру.",
    },
  };
  const version = byId("revision");
  const status = byId("status");
  const materialRows = [...dialog.querySelectorAll("[data-role]")];
  const messages = {
    account_required: "Войдите в подтверждённый аккаунт Loomis, чтобы открыть локальные игры.",
    unavailable: "Раздел доступен только в приложении Loomis на ПК. Если вы уже в нём, запустите приложение заново.",
    busy: "На этом ПК уже идёт сборка. Когда она завершится, обновите список.",
    invalid_input: "Проверьте выбранную модель, ТЗ и исходную версию.",
    connection: "Связь прервалась. Loomis проверит сохранённую сборку, не отправляя запрос повторно.",
    pending: "Сначала проверьте состояние сохранённой сборки.",
    no_job: "Незавершённой сборки нет. Список версий обновлён.",
    guidance_stale: "Сборка или уточнение изменились. Проверьте текущее состояние.",
    guidance_pending: "Сначала примените или уберите предыдущее уточнение.",
    file_picker_failed: "Не открылось системное окно выбора файла. Попробуйте ещё раз.",
    editor_settings_failed: "Путь к редактору не сохранён. Проверьте доступ к профилю Loomis.",
    editor_launch_failed: "Не удалось запустить редактор. Сборка не изменилась. Проверьте установку или укажите редактор заново.",
    no_godot: "Сначала укажите исполняемый файл Godot.",
    no_studio: "Сначала укажите исполняемый файл Roblox Studio.",
    missing_revision: "Сборка недоступна на этом ПК. Обновите список и выберите другую.",
    io_error: "Не удалось записать или открыть файлы на этом ПК. Проверьте права доступа и свободное место.",
    unknown: "Приложение не завершило действие. Повторите попытку.",
  };

  let workspaceEpoch = 0;
  let isReady = false;
  let operation = null;
  let profileBusy = false;
  let modelRead = null;
  let modelsReady = false;
  let modelCatalog = [];
  let reviewerIds = [];
  let desiredLead = "";
  const draftTeams = new Map();
  const PROFILE_READ_MS = 9_000;
  const MODEL_READ_MS = 7_000;
  let godotPath = "";
  let studioPath = "";
  let windowsEditors = false;
  let revisions = [];
  let activeDraft = "";
  let newEngine = "godot4";
  let selectedGame = "";
  let editing = false;
  let lastEngineButton = null;
  let loadedLibrary = false;
  let libraryError = "";
  let catalogCheck = null;
  let catalogGeneration = 0;
  let catalogTruncated = false;
  let dialogGeneration = 0;
  let historyChecking = null;
  let openingButton = null;
  let openingCardList = null;
  let pending = null;
  let phase = "";
  let pollTimer;
  let failedChecks = 0;
  let lastStatusKey;
  const CHECK_INTERVAL = 1400;
  let guidance = null;
  let guidanceBusy = false;
  let guidanceFeedback = "";
  let guidanceEdited = false;
  let guidanceVersion = 0;
  const assets = new Map();
  const drafts = new Map();
  const draftMaterials = new Map();
  const setText = (node, text) => LoomisI18n.setMessage(node, text);

  function exposeEntryPoints() {
    // Don't add desktop-only controls to an ordinary browser session.
    const expected = new URLSearchParams(location.search).get("desktop") === "1";
    if (expected || window.pywebview?.api?.game_dev_bootstrap) {
      shelfSwitch.hidden = false;
      document.getElementById("welcome-create-game").hidden = false;
    }
  }

  function showStatus(text = "", state = "") {
    const key = JSON.stringify([text, state]);
    if (key === lastStatusKey) return;
    lastStatusKey = key;
    status.dataset.state = state;
    setText(status, text);
  }

  function backendFailure(code) {
    return Object.assign(new Error(code), {gameDevCode: code});
  }

  async function invoke(method, ...args) {
    const epoch = workspaceEpoch;
    if (workspace.inert) throw backendFailure("account_required");
    let api = window.pywebview?.api;
    if (typeof api?.[method] !== "function" && typeof desktopSessionAPI !== "undefined") {
      api = await desktopSessionAPI || window.pywebview?.api;
    }
    if (typeof api?.[method] !== "function") throw backendFailure("unavailable");
    let result;
    try {
      result = await api[method](...args);
    } catch {
      if (epoch !== workspaceEpoch || workspace.inert) throw backendFailure("account_required");
      throw backendFailure("connection");
    }
    if (epoch !== workspaceEpoch || workspace.inert) throw backendFailure("account_required");
    if (!result?.ok) {
      throw backendFailure(result?.code || "unknown");
    }
    return result;
  }

  // Use only for read-only native methods. A renderer deadline does not cancel
  // native work and must not unlock an unconfirmed mutation or editor launch.
  async function readBeforeDeadline(method, timeoutMs, ...args) {
    let timer;
    try {
      return await Promise.race([
        invoke(method, ...args),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(backendFailure("read_timeout")), timeoutMs);
        }),
      ]);
    } finally {
      clearTimeout(timer);
    }
  }

  async function perform(kind, work, start = "", quiet = false) {
    if (operation) return;
    const epoch = workspaceEpoch;
    operation = kind;
    catalogGeneration += 1;
    syncControls();
    if (kind === "bootstrap") libraryError = "";
    renderLibrary();
    if (!quiet) showStatus(start, start ? "working" : "");
    try {
      await work();
    } catch (error) {
      if (epoch !== workspaceEpoch) return;
      if (error.gameDevCode === "busy") profileBusy = true;
      const profileReadFailed = kind === "bootstrap" && ["read_timeout", "connection"].includes(error.gameDevCode);
      const text = profileReadFailed ? "Не удалось обновить игры. Повторим автоматически."
        : Object.hasOwn(messages, error.gameDevCode) ? messages[error.gameDevCode] : messages.unknown;
      if (kind === "bootstrap") libraryError = text;
      showStatus(profileReadFailed && dialog.open ? "Не удалось загрузить игры. Нажмите «Обновить список»." : text,
        "error");
    } finally {
      if (epoch === workspaceEpoch) {
        operation = null;
        syncControls();
        renderLibrary();
        scheduleCheck();
      }
    }
  }

  function isRevision(item) {
    return item && typeof item.game_id === "string" && item.game_id
      && typeof item.revision_id === "string" && item.revision_id
      && typeof item.title === "string" && typeof item.project_path === "string";
  }

  function setRevisions(items) {
    revisions = (Array.isArray(items) ? items.filter(isRevision) : []).sort(
      (left, right) => String(right.created_at || "").localeCompare(String(left.created_at || "")));
  }

  function selectedVersion() {
    return revisions.find(item => item.game_id === selectedGame && item.revision_id === version.value);
  }

  function chosenEngine() {
    const pick = selectedVersion();
    return pick ? pick.engine || "godot4" : newEngine;
  }

  function selectedReviewers() {
    const lead = Number(model.value);
    return reviewerIds.filter(id => id !== lead && modelCatalog.some(entry => entry.id === id));
  }

  function renderTeam() {
    const roster = byId("reviewers");
    const selected = selectedReviewers();
    const available = modelCatalog.filter(item => String(item.id) !== model.value);
    byId("team").hidden = !modelsReady || available.length === 0;
    byId("team-note").hidden = !modelsReady || selected.length === 0;
    const key = JSON.stringify(available.map(({id, name}) => [id, name]));
    if (roster.dataset.choices !== key) {
      roster.dataset.choices = key;
      roster.replaceChildren(...available.map(item => {
        const button = document.createElement("button");
        button.className = "button secondary";
        button.type = "button";
        button.dataset.preset = item.id;
        button.dataset.userContent = "";
        button.textContent = item.name;
        button.onclick = () => {
          if (!modelsReady || pending || operation || profileBusy) return;
          const current = selectedReviewers();
          if (current.includes(item.id)) reviewerIds = current.filter(id => id !== item.id);
          else if (current.length < 2) reviewerIds = [...current, item.id];
          renderTeam();
        };
        return button;
      }));
    }
    for (const button of roster.children) {
      const chosen = selected.includes(Number(button.dataset.preset));
      button.setAttribute("aria-pressed", String(chosen));
      button.disabled = !modelsReady || (!chosen && selected.length >= 2);
    }
  }

  function syncControls() {
    const blocked = !isReady || operation !== null || profileBusy || Boolean(historyChecking);
    version.disabled = Boolean(historyChecking);
    fields.disabled = blocked || Boolean(pending);
    byId("pending").hidden = !pending;
    byId("check-design").disabled = operation !== null;
    byId("drop-design").disabled = operation !== null;
    byId("drop-design").hidden = !["not_found", "outcome_unknown", "not_sent", "rejected", "invalid_design"].includes(phase);
    setText(byId("check-design"), phase === "not_found" ? "Отправить сохранённое ТЗ" : "Проверить сборку");
    byId("godot").disabled = blocked;
    byId("studio").disabled = blocked || !windowsEditors;
    model.disabled = !modelsReady;
    byId("build").disabled = blocked || Boolean(pending) || !modelsReady || !model.value;
    const roblox = chosenEngine() === "roblox-studio";
    const hasRevision = Boolean(selectedVersion());
    // After reopening a pending edit the native receipt owns the exact base.
    // The local library may show a newer revision; do not present it as that base.
    byId("grid").hidden = !hasRevision || Boolean(pending);
    byId("result").hidden = !hasRevision || Boolean(pending);
    byId("open-godot").disabled = blocked || !hasRevision || roblox;
    byId("export-roblox").disabled = blocked || !hasRevision || roblox;
    byId("open-godot").hidden = roblox;
    byId("export-roblox").hidden = roblox;
    byId("open-studio").hidden = !roblox || !windowsEditors;
    byId("open-studio").disabled = blocked || !hasRevision || !studioPath || !windowsEditors;
    byId("configure-studio").hidden = !roblox || !windowsEditors || Boolean(studioPath);
    byId("configure-studio").disabled = blocked;
    byId("reveal").hidden = !windowsEditors;
    byId("reveal").disabled = blocked || !hasRevision || !windowsEditors;
    byId("refresh").disabled = operation !== null || Boolean(historyChecking);
    byId("back").disabled = Boolean(operation || pending);
    form.setAttribute("aria-busy", String(operation === "generate" || profileBusy));
    renderGuidance();
    renderTeam();
  }

  function showGodot() {
    const path = byId("godot-path");
    path.hidden = !godotPath;
    path.textContent = godotPath;
    setText(byId("godot-state"), godotPath ? "" : "Не выбран. Можно собрать игру сейчас и указать редактор позже.");
  }

  function showStudio() {
    const path = byId("studio-path");
    path.hidden = !studioPath;
    path.textContent = studioPath;
    const hint = !windowsEditors ? "Файл можно собрать здесь и открыть в Roblox Studio на Windows."
      : studioPath ? "" : "Studio не найден в обычных папках. Укажите редактор вручную или продолжайте сборку.";
    setText(byId("studio-state"), hint);
    byId("studio").hidden = !windowsEditors;
  }

  function archiveLabel(item) {
    const date = new Date(item.created_at || "");
    const time = Number.isFinite(date.getTime())
      ? new Intl.DateTimeFormat(LoomisI18n.language, {dateStyle: "medium", timeStyle: "short"}).format(date)
      : "";
    return [time, item.revision_id, item.title].filter(Boolean).join(" · ");
  }

  function newestGames() {
    const newest = new Map();
    for (const item of revisions) if (!newest.has(item.game_id)) newest.set(item.game_id, item);
    return newest;
  }

  function replaceGameList(container, key, build) {
    if (container.dataset.contents === key) return;
    const previous = container.contains(document.activeElement) ? document.activeElement.dataset.gameId : "";
    container.dataset.contents = key;
    container.replaceChildren(...build());
    if (previous) {
      const replacement = [...container.querySelectorAll("button")].find(button => button.dataset.gameId === previous);
      if (replacement) replacement.focus({preventScroll: true});
      else if (container === libraryList) gameLibrarySearch.focusFallback();
      else document.getElementById("new-game-button").focus({preventScroll: true});
    }
  }

  function renderLibrary() {
    const pendingBox = document.getElementById("game-library-pending");
    pendingBox.hidden = !pending && operation !== "generate";
    // Keep an existing focused card instead of replacing it on every receipt check.
    const newest = [...newestGames().values()];
    const visible = gameLibrarySearch.apply(newest, item => {
      const profile = engines[item.engine] || engines.godot4;
      return [item.title, profile.name, item.engine, profile.format].join(" ");
    });
    const key = JSON.stringify(visible.map(item => [item.game_id, item.revision_id, item.title, item.engine]));
    const recent = newest.slice(0, 4);
    const recentKey = JSON.stringify(recent.map(item => [item.game_id, item.revision_id, item.title, item.engine]));
    replaceGameList(recentList, recentKey, () => recent.map(item => {
      const profile = engines[item.engine] || engines.godot4;
      const button = document.createElement("button");
      button.className = "project-button recent-game-button";
      button.dataset.userContent = "";
      button.dataset.gameId = item.game_id;
      button.type = "button";
      button.title = item.title;
      button.setAttribute("aria-label", item.title);
      button.setAttribute("aria-haspopup", "dialog");
      const art = document.createElement("img");
      art.src = "/static/engines/" + profile.art + ".svg";
      art.alt = "";
      const name = document.createElement("span");
      name.className = "project-name";
      name.dataset.userContent = "";
      name.textContent = item.title;
      button.append(art, name);
      button.onclick = () => openDialog(button, item);
      return button;
    }));
    document.getElementById("sidebar-recent-games").hidden = !recent.length;
    replaceGameList(libraryList, key, () => visible.map(item => {
      const profile = engines[item.engine] || engines.godot4;
      const row = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "game-library-card";
      button.dataset.gameId = item.game_id;
      button.setAttribute("aria-haspopup", "dialog");
      const artwork = document.createElement("img");
      artwork.src = "/static/engines/" + profile.art + ".svg";
      artwork.alt = "";
      const copy = document.createElement("span");
      const title = document.createElement("strong");
      title.dataset.userContent = "";
      title.textContent = item.title;
      const subtitle = document.createElement("small");
      subtitle.dataset.userContent = "";
      subtitle.textContent = profile.name + " · " + profile.format;
      copy.append(title, subtitle);
      button.append(artwork, copy);
      button.onclick = () => openDialog(button, item);
      row.append(button);
      return row;
    }));
    const empty = document.getElementById("game-library-status");
    const isEmpty = loadedLibrary && !libraryError && !catalogTruncated && operation !== "bootstrap" && !newest.length;
    document.getElementById("game-library-empty").hidden = !isEmpty || !pendingBox.hidden || !document.getElementById("game-library-filter").hidden;
    // The sidebar uses the same successful snapshot as the library, never a placeholder while loading.
    document.getElementById("sidebar-game-empty").hidden = !isEmpty;
    const message = libraryError || (operation === "bootstrap" ? "Загружаем игры…"
      : catalogTruncated ? "В очень большой библиотеке могут отображаться не все игры или версии." : "");
    if (empty.dataset.text !== message) {
      empty.dataset.text = message;
      setText(empty, message);
    }
  }

  function updateGameChoices(preferredGame = selectedGame, preferredRevision = version.value) {
    selectedGame = newestGames().has(preferredGame) ? preferredGame : "";
    updateRevisionChoices(preferredRevision);
    renderLibrary();
  }

  function updateRevisionChoices(preferredRevision = "") {
    const related = revisions.filter(item => item.game_id === selectedGame);
    version.replaceChildren();
    for (const item of related) {
      const choice = new Option(archiveLabel(item), item.revision_id);
      choice.setAttribute("data-user-content", "");
      version.append(choice);
    }
    if (related.some(item => item.revision_id === preferredRevision)) version.value = preferredRevision;
    byId("revision-row").hidden = !related.length;
    showSelection();
  }

  function showMaterials() {
    const existing = Boolean(selectedVersion());
    for (const row of materialRows) {
      const material = assets.get(row.dataset.role);
      const name = row.querySelector("[data-asset-name]");
      name.hidden = !material;
      name.textContent = material?.name || "";
      row.querySelector("[data-asset-reset]").hidden = !material;
      setText(row.querySelector("[data-asset-state]"),
        material ? "" : existing ? "Не заменять материал из исходной сборки" : "Без файла");
    }
  }

  function showSelection() {
    const pick = selectedVersion();
    const selectedEngine = chosenEngine();
    const roblox = selectedEngine === "roblox-studio";
    const profile = engines[selectedEngine] || engines.godot4;
    if (editing) {
      setText(byId("title"), pick ? "Доработка игры" : profile.create);
      setText(byId("engine-label"), profile.name);
      setText(byId("intro"), profile.intro);
    }
    byId("format").textContent = profile.format;
    setText(byId("editor-help"), profile.setup);
    brief.placeholder = LoomisI18n.translate(pick ? "Опишите правки для выбранной версии." : profile.example);
    setText(byId("back"), pick ? "← К списку игр" : "← Выбрать другой движок");
    byId("godot-profile").hidden = roblox;
    byId("studio-profile").hidden = !roblox;
    byId("roblox-materials").hidden = !roblox;
    setText(byId("materials-title"), roblox ? "Материалы для ручного импорта (необязательно)" : "Материалы (необязательно)");
    setText(byId("png-label"), roblox ? "Изображение (PNG)" : "Фон (PNG)");
    setText(byId("wav-label"), roblox ? "Аудиофайл (WAV)" : "Звук чекпоинта (WAV)");
    const key = pick ? pick.game_id + ":" + pick.revision_id : "new:" + selectedEngine;
    if (activeDraft !== key) {
      if (activeDraft) {
        drafts.set(activeDraft, brief.value);
        draftMaterials.set(activeDraft, new Map(assets));
        draftTeams.set(activeDraft, {preset_id: Number(model.value), reviewer_ids: [...reviewerIds]});
      }
      brief.value = drafts.get(key) || "";
      const roster = draftTeams.get(key) || pick?.team;
      desiredLead = String(roster?.preset_id || model.value);
      reviewerIds = Array.isArray(roster?.reviewer_ids) ? [...roster.reviewer_ids] : [];
      if (modelCatalog.some(item => String(item.id) === desiredLead)) model.value = desiredLead;
      activeDraft = key;
      assets.clear();
      for (const [role, asset] of draftMaterials.get(key) || []) assets.set(role, asset);
      const path = byId("roblox-path");
      path.textContent = "";
      path.hidden = true;
    }
    setText(byId("request-label"), pick ? "Что изменить в этой игре?" : profile.briefLabel);
    setText(byId("build"), pick ? "Собрать новую версию" : "Собрать игру");
    byId("result-name").textContent = pick?.title || "";
    byId("result-path").textContent = pick?.project_path || "";
    // Opening the editor is not a playtest. This bridge does not run the game.
    setText(byId("playtest"), "Игровой прогон не выполнен.");
    showMaterials();
    syncControls();
  }

  function applyCatalog(snapshot, keepHistory = false) {
    catalogTruncated = snapshot.truncated === true;
    const items = snapshot.revisions || [];
    const selected = keepHistory && selectedGame
      ? revisions.filter(item => item.game_id === selectedGame
        && !items.some(candidate => candidate.game_id === item.game_id && candidate.revision_id === item.revision_id))
      : [];
    setRevisions([...items, ...selected]);
  }

  async function loadSelectedHistory() {
    if (!selectedGame || pending || !dialog.open
        || typeof window.pywebview?.api?.game_dev_history !== "function") return;
    const selected = selectedGame;
    const epoch = workspaceEpoch;
    const view = dialogGeneration;
    const request = {};
    historyChecking = request;
    const current = () => historyChecking === request && epoch === workspaceEpoch
      && view === dialogGeneration && dialog.open && selectedGame === selected && !pending;
    syncControls();
    showStatus("Загружаем версии игры…", "working");
    let timer;
    try {
      const result = await Promise.race([
        invoke("game_dev_history", selected), new Promise(resolve => { timer = setTimeout(() => resolve(null), 7_000); }),
      ]);
      if (!current()) return;
      if (!result) throw backendFailure("connection");
      const history = (result.revisions || []).filter(item => isRevision(item) && item.game_id === selected);
      const preferred = version.value;
      if (!history.length) {
        showStatus("Не удалось подтвердить наличие сохранённой сборки. Проверьте папку игры.", "error");
        return;
      }
      const previous = revisions.find(item => item.game_id === selected && item.revision_id === preferred);
      if (previous && !history.some(item => item.revision_id === preferred)) {
        // Do not silently change the base to another revision. Native use of
        // this exact ID still checks that its files exist before execution.
        history.push(previous);
      }
      setRevisions([...revisions.filter(item => item.game_id !== selected), ...history]);
      updateGameChoices(selected, preferred);
      showStatus("");
    } catch (error) {
      if (current()) {
        showStatus("Не удалось загрузить версии игры. Проверьте сохранённую сборку.", "error");
      }
    } finally {
      clearTimeout(timer);
      if (historyChecking === request) {
        historyChecking = null;
        syncControls();
      }
    }
  }

  async function refreshModelChoices() {
    if (!isReady || workspace.inert || modelRead) return;
    const request = {};
    const epoch = workspaceEpoch;
    const current = () => modelRead === request && epoch === workspaceEpoch && !workspace.inert;
    const hint = byId("model-hint");
    const retry = byId("retry-models");
    modelRead = request;
    modelsReady = false;
    retry.hidden = true;
    hint.hidden = false;
    setText(hint, "Загружаем список моделей…");
    syncControls();
    try {
      const result = await readBeforeDeadline("game_dev_models", MODEL_READ_MS);
      if (!current()) return;
      const previous = String(pending?.preset_id || desiredLead || model.value);
      const models = Array.isArray(result.models) ? result.models.filter(item =>
        Number.isSafeInteger(item?.id) && item.id > 0 && typeof item.name === "string") : [];
      modelCatalog = models;
      model.replaceChildren(...models.map(item => {
        const option = new Option(item.name, String(item.id));
        option.setAttribute("data-user-content", "");
        return option;
      }));
      if (models.some(item => String(item.id) === previous)) model.value = previous;
      modelsReady = true;
      hint.hidden = models.length > 0;
      setText(hint, models.length ? "" : "Добавьте текстовую модель с HTTPS API в разделе «Модели».");
    } catch (error) {
      if (!current()) return;
      modelCatalog = [];
      model.replaceChildren();
      setText(hint, ["read_timeout", "connection"].includes(error.gameDevCode)
        ? "Не удалось загрузить список моделей. Сохранённые игры по-прежнему можно открыть."
        : (Object.hasOwn(messages, error.gameDevCode) ? messages[error.gameDevCode] : messages.unknown));
      retry.hidden = false;
    } finally {
      if (current()) {
        modelRead = null;
        syncControls();
      }
    }
  }

  byId("retry-models").onclick = () => {
    brief.focus({preventScroll: true});
    void refreshModelChoices();
  };

  function refreshProfile() {
    return perform("bootstrap", async () => {
      const epoch = workspaceEpoch;
      const profile = await readBeforeDeadline("game_dev_bootstrap", PROFILE_READ_MS, true);
      isReady = true;
      profileBusy = profile.busy === true;
      if (pending?.request_id !== profile.pending?.request_id) {
        phase = "";
        failedChecks = 0;
      }
      pending = profile.pending || null;

      setGuidance(profile.guidance || null);
      if (epoch !== workspaceEpoch) return;
      godotPath = typeof profile.godot_path === "string" ? profile.godot_path : "";
      studioPath = typeof profile.studio_path === "string" ? profile.studio_path : "";
      windowsEditors = profile.studio_supported === true;
      showGodot();
      showStudio();
      const buildRoot = typeof profile.build_root === "string" ? profile.build_root : "";
      byId("root-row").hidden = !buildRoot;
      byId("root").textContent = buildRoot;
      applyCatalog(profile, dialog.open && editing && !pending);
      loadedLibrary = true;
      if (pending && dialog.open) {
        showForm(engines[pending.engine] ? pending.engine : newEngine,
          revisions.find(item => item.game_id === pending.game_id));
      } else {
        updateGameChoices();
      }
      showStatus(profileBusy ? messages.busy : pending ? messages.pending : "");
      void refreshModelChoices();
      if (pending && !profileBusy) {
        brief.value = pending.request || brief.value;
      } else if (dialog.open && editing && selectedGame && !profileBusy) {
        await loadSelectedHistory();
      }
    }, "Загружаем игры…");
  }

  const motionAllowed = () => !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  let formEntrance = null;
  function showPicker(restoreFocus = false) {
    formEntrance?.cancel();
    editing = false;
    picker.hidden = false;
    workflow.hidden = true;
    dialog.dataset.step = "picker";
    setText(byId("engine-label"), "Новая игра");
    setText(byId("title"), "Выберите движок");
    setText(byId("intro"), "Форма создания и формат проекта зависят от движка.");
    dialog.scrollTop = 0;
    (restoreFocus && lastEngineButton ? lastEngineButton : byId("title")).focus({preventScroll: true});
  }

  function showForm(engineId, item, animate = false) {
    editing = true;
    picker.hidden = true;
    workflow.hidden = false;
    dialog.dataset.step = "form";
    newEngine = engineId;
    updateGameChoices(item?.game_id || "", item?.revision_id || "");
    dialog.scrollTop = 0;
    if (dialog.open) byId("title").focus({preventScroll: true});
    if (animate && motionAllowed() && typeof workflow.animate === "function") {
      formEntrance?.cancel();
      formEntrance = workflow.animate([
        {opacity: 0.1, transform: "translateY(7px)"},
        {opacity: 1, transform: "translateY(0)"},
      ], {duration: 185, easing: "cubic-bezier(.2,.7,.25,1)"});
    }
  }

  function openDialog(button, item, resume = false) {
    if (dialog.open || workspace.inert) return;
    catalogGeneration += 1;
    dialogGeneration += 1;
    openingButton = button;
    openingCardList = [libraryList, recentList].find(container => container.contains(button));
    // Do not discard the active flow while a local build is taking place.
    if (!(operation === "generate" && editing)) {
      if (pending || resume) {
        showForm(engines[pending?.engine] ? pending.engine : newEngine,
          revisions.find(entry => entry.game_id === pending?.game_id) || selectedVersion());
        if (pending?.request) brief.value = pending.request;
      } else if (item) showForm(engines[item.engine] ? item.engine : "godot4", item);
      else showPicker();
    }
    dialog.showModal();
    byId("title").focus({preventScroll: true});
    if (!operation && (!isReady || profileBusy)) void refreshProfile();
    else if (!operation && item && !pending && typeof window.pywebview?.api?.game_dev_history === "function") {
      void loadSelectedHistory();
    } else scheduleCheck();
  }

  for (const button of createButtons) button.onclick = () => openDialog(button);
  for (const tile of engineButtons) {
    tile.onclick = () => {
      if (!engines[tile.dataset.engine] || !dialog.open || pending || operation === "generate") return;
      lastEngineButton = tile;
      showForm(tile.dataset.engine, null, true);
      if (!isReady && !operation) void refreshProfile();
    };
  }
  byId("back").onclick = () => {
    if (pending || operation) return;
    if (selectedVersion()) dialog.close();
    else showPicker(true);
  };
  document.getElementById("game-library-resume").onclick = (event) => openDialog(event.currentTarget, null, true);
  workspace.addEventListener("loomis-games-visible", () => {
    if (!operation) void refreshProfile();
    renderLibrary();
  });

  async function refreshVisibleCatalog() {
    if (workspace.inert || libraryPage.classList.contains("hidden") || dialog.open || operation
        || document.visibilityState !== "visible" || catalogCheck) return;
    if (!isReady || profileBusy) {
      void refreshProfile();
      return;
    }
    if (typeof window.pywebview?.api?.game_dev_catalog !== "function") return;
    const generation = catalogGeneration;
    const epoch = workspaceEpoch;
    const check = {};
    catalogCheck = check;
    let timer;
    try {
      const result = await Promise.race([
        invoke("game_dev_catalog"), new Promise(resolve => { timer = setTimeout(() => resolve(null), 7_000); }),
      ]);
      if (epoch !== workspaceEpoch || generation !== catalogGeneration) return;
      if (!result) throw backendFailure("connection");
      libraryError = "";
      applyCatalog(result);
      loadedLibrary = true;
      updateGameChoices();
    } catch (error) {
      if (epoch === workspaceEpoch && generation === catalogGeneration) {
        libraryError = error.gameDevCode === "account_required" ? messages.account_required
          : "Не удалось обновить игры. Повторим автоматически.";
        renderLibrary();
      }
    } finally {
      clearTimeout(timer);
      if (catalogCheck === check) catalogCheck = null;
    }
  }

  window.addEventListener("online", refreshVisibleCatalog);
  document.addEventListener("visibilitychange", refreshVisibleCatalog);
  setInterval(refreshVisibleCatalog, 12_000);

  workspace.addEventListener("loomis-workspace-locked", () => {
    workspaceEpoch += 1;
    catalogCheck = null;
    historyChecking = null;
    if (dialog.open) dialog.close();
    isReady = false;
    operation = null;
    profileBusy = false;
    pending = null;
    guidance = null;
    guidanceBusy = guidanceEdited = false;
    guidanceFeedback = "";
    guidanceVersion += 1;
    byId("guidance-text").value = "";
    phase = "";
    clearTimeout(pollTimer);
    failedChecks = 0;
    byId("design-usage").hidden = true;
    byId("team-progress").hidden = true;
    godotPath = "";
    studioPath = "";
    windowsEditors = false;
    modelRead = null;
    modelsReady = false;
    modelCatalog = [];
    reviewerIds = [];
    desiredLead = "";
    draftTeams.clear();
    byId("team").open = false;
    model.replaceChildren();
    byId("model-hint").hidden = true;
    byId("retry-models").hidden = true;
    brief.value = "";
    activeDraft = "";
    newEngine = "godot4";
    assets.clear();
    drafts.clear();
    draftMaterials.clear();
    gameLibrarySearch.reset();
    byId("setup").open = false;
    selectedGame = "";
    loadedLibrary = false;
    libraryError = "";
    catalogTruncated = false;
    lastEngineButton = null;
    showPicker();
    byId("root-row").hidden = true;
    byId("root").textContent = "";
    byId("roblox-path").hidden = true;
    byId("roblox-path").textContent = "";
    setRevisions([]);
    updateGameChoices();
    showGodot();
    showStudio();
    showStatus();
  });
  byId("close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    dialogGeneration += 1;
    historyChecking = null;
    syncControls();
    clearTimeout(pollTimer);
    // The workspace may have been locked by sign-out.
    const visible = button => button && !button.hidden && !button.closest("[inert]") && button.getClientRects().length
      && getComputedStyle(button).visibility === "visible";
    const originalGame = openingButton?.dataset.gameId;
    const replacement = originalGame && openingCardList?.querySelector(`[data-game-id="${CSS.escape(originalGame)}"]`);
    const destination = [openingButton, replacement, ...createButtons].find(visible);
    destination?.focus({preventScroll: true});
    openingButton = openingCardList = null;
    formEntrance?.cancel();
  });
  byId("refresh").addEventListener("click", () => { void refreshProfile(); });
  version.addEventListener("change", () => {
    showSelection();
    showStatus(profileBusy ? messages.busy : "");
  });

  byId("godot").addEventListener("click", () => {
    if (!isReady || profileBusy) return;
    void perform("godot", async () => {
      const result = await invoke("game_dev_select_godot");
      godotPath = typeof result.godot_path === "string" ? result.godot_path : "";
      showGodot();
    });
  });

  byId("studio").addEventListener("click", () => {
    if (!isReady || profileBusy || !windowsEditors) return;
    void perform("studio", async () => {
      const result = await invoke("game_dev_select_studio");
      studioPath = typeof result.studio_path === "string" ? result.studio_path : "";
      showStudio();
    });
  });

  for (const row of materialRows) {
    const role = row.dataset.role;
    row.querySelector("[data-asset-pick]").addEventListener("click", () => {
      if (!isReady || profileBusy) return;
      void perform("material", async () => {
        const {asset} = await invoke("game_dev_select_asset", role);
        if (typeof asset?.token === "string" && typeof asset?.name === "string") {
          assets.set(role, asset);
          showMaterials();
        }
      });
    });
    row.querySelector("[data-asset-reset]").addEventListener("click", () => {
      assets.delete(role);
      showMaterials();
      row.querySelector("[data-asset-pick]").focus();
    });
  }

  const designStates = {
    running: "Ждём ответ модели. ТЗ и материалы сохранены на этом ПК.",
    not_found: "Сервер пока не получил ТЗ. Можно отправить сохранённый запрос.",
    not_sent: "Не удалось подключиться к модели. Запрос не дошёл до неё.",
    rejected: "Провайдер отклонил запрос. Проверьте настройки модели.",
    invalid_design: "Модель ответила, но результат не прошёл проверку игры.",
    outcome_unknown: "Ответ модели не подтверждён. Запрос не был отправлен повторно.",
  };

  function updateDesign(result, expectedGuidanceVersion = guidanceVersion) {
    phase = result.state;
    failedChecks = 0;
    const hasTeamProgress = Number.isInteger(result.team_size) && Number.isInteger(result.team_completed);
    byId("team-progress").hidden = !hasTeamProgress;
    if (hasTeamProgress) byId("team-count").textContent = result.team_completed + " / " + result.team_size;
    if (expectedGuidanceVersion === guidanceVersion && Object.hasOwn(result, "guidance")) {
      setGuidance(result.guidance);
    }
    if (phase === "no_job") {
      pending = null;
      byId("design-usage").hidden = true;
      applyCatalog(result, dialog.open && editing);
      updateGameChoices();
      showStatus(messages.no_job);
      return;
    }
    if (result.request_id && phase !== "ready") {
      pending = {...pending, request_id: result.request_id, preset_id: result.preset_id || pending?.preset_id};
    }
    const revision = result.revision;
    byId("design-usage").hidden = phase === "not_found" || (phase === "running" && !result.known_tokens && !result.usage_unknown);
    byId("known-tokens").textContent = String(result.known_tokens || 0);
    byId("unknown-tokens").hidden = result.usage_unknown !== true;
    if (phase === "ready" && isRevision(revision)) {
      pending = null;
      setRevisions([revision, ...revisions.filter(
        item => item.game_id !== revision.game_id || item.revision_id !== revision.revision_id)]);
      brief.value = "";
      drafts.delete(activeDraft);
      draftMaterials.delete(activeDraft);
      draftTeams.delete(activeDraft);
      activeDraft = "";
      assets.clear();
      updateGameChoices(revision.game_id, revision.revision_id);
      showStatus(revision.engine === "roblox-studio"
        ? "Версия Roblox сохранена. Откройте файл .rbxlx в Roblox Studio."
        : "Сборка сохранена. Откройте её в Godot, чтобы проверить игру.", "success");
      if (dialog.open) status.scrollIntoView({block: "nearest"});
    } else {
      showStatus(designStates[phase] || messages.unknown, phase === "running" ? "working" : "error");
    }
  }

  function canCheckAutomatically() {
    return dialog.open && !workspace.inert && !document.hidden && !profileBusy
      && Boolean(pending) && ["", "running", "connection"].includes(phase);
  }

  function scheduleCheck() {
    clearTimeout(pollTimer);
    if (!canCheckAutomatically()) return;
    const wait = failedChecks ? Math.min(30000, CHECK_INTERVAL * (2 ** Math.min(failedChecks, 5))) : CHECK_INTERVAL;
    pollTimer = setTimeout(() => {
      if (canCheckAutomatically() && !operation) void checkDesign(false, true);
    }, wait);
  }

  function checkDesign(retry, quiet = false) {
    return perform("check-design", async () => {
      const epoch = workspaceEpoch;
      const version = guidanceVersion;
      try {
        updateDesign(await invoke("game_dev_resume_design", retry), version);
      } catch (error) {
        if (epoch !== workspaceEpoch) throw error;
        if (error.gameDevCode === "connection") {
          phase = "connection";
          failedChecks += 1;
        } else {
          // Auth, validation, and local disk errors need an explicit next action.
          phase = error.gameDevCode || "error";
        }
        throw error;
      }
    }, "", quiet);
  }

  function checkOnReturn() {
    if (!canCheckAutomatically() || operation) return;
    clearTimeout(pollTimer);
    void checkDesign(false, true);
  }

  window.addEventListener("online", checkOnReturn);
  document.addEventListener("visibilitychange", checkOnReturn);

  byId("check-design").onclick = () => { void checkDesign(phase === "not_found"); };
  byId("drop-design").onclick = () => {
    void perform("drop-design", async () => {
      const result = await invoke("game_dev_dismiss_design");
      setGuidance(result.guidance || null);
      pending = null;
      phase = "";
      byId("design-usage").hidden = true;
      byId("team-progress").hidden = true;
      showStatus("Запрос закрыт. ТЗ остаётся в поле ввода.");
    });
  };
  const guidanceMessages = {
    saved: "Уточнение сохранено. Текущий запрос продолжится без изменений.",
    ready: "Готова исходная версия. Применение уточнения отправит новый запрос модели и создаст отдельную версию.",
    submitted: "Уточнение отправлено в отдельном запросе. Проверьте сборку.",
    applied: "По уточнению сохранена отдельная версия.",
    closed: "Запрос по уточнению был закрыт. Исходная версия сохранена.",
    no_base: "Исходная сборка не готова. Уточнение сохранено, но пока не применено.",
  };

  function setGuidance(note) {
    guidance = note;
    if (!guidanceEdited) byId("guidance-text").value = guidance?.text || "";
    renderGuidance();
  }

  function renderGuidance() {
    const source = pending?.request_id;
    const editing = Boolean(source && (!guidance || guidance.request_id === source || guidance.state === "submitted"));
    const editor = byId("guidance-text");
    byId("guidance").hidden = !(source || guidance || guidanceEdited);
    editor.readOnly = !editing || guidanceBusy;
    byId("guidance-base").hidden = !guidance?.title;
    byId("guidance-base").textContent = guidance?.title ?? "";
    byId("guidance-save").hidden = !editing;
    byId("guidance-save").disabled = guidanceBusy || !editor.value.trim();
    byId("guidance-apply").hidden = Boolean(pending) || guidance?.state !== "ready";
    byId("guidance-apply").disabled = guidanceBusy || operation !== null;
    byId("guidance-copy").hidden = !guidanceEdited || Boolean(pending) || !editor.value.trim();
    byId("guidance-copy").disabled = operation !== null || !selectedVersion();
    byId("guidance-close").hidden = !guidance;
    byId("guidance-close").disabled = guidanceBusy || operation !== null;
    const readyTeam = guidance?.state === "ready" && guidance.team_size > 1;
    setText(byId("guidance-state"), guidanceFeedback || (readyTeam
      ? "Готова исходная версия. Применение отправит новый запрос команде моделей и создаст отдельную версию."
      : guidanceMessages[guidance?.state]) || "Запишите правку, не прерывая текущий запрос модели.");
  }

  async function changeGuidance(action) {
    if (guidanceBusy) return;
    const epoch = workspaceEpoch;
    const version = ++guidanceVersion;
    guidanceBusy = true;
    guidanceFeedback = "";
    renderGuidance();
    try {
      if (action === "save") {
        const {guidance: saved} = await invoke("game_dev_save_guidance", pending.request_id, byId("guidance-text").value);
        guidanceEdited = false;
        setGuidance(saved);
      } else {
        await invoke("game_dev_clear_guidance", guidance.request_id);
        guidanceEdited = false;
        setGuidance(null);
      }
    } catch (error) {
      if (epoch === workspaceEpoch) guidanceFeedback = messages[error.gameDevCode] || messages.unknown;
    } finally {
      if (epoch === workspaceEpoch) {
        guidanceVersion = version + 1;
        guidanceBusy = false;
        renderGuidance();
      }
    }
  }

  byId("guidance-text").addEventListener("input", () => {
    guidanceEdited = true;
    guidanceFeedback = "";
    renderGuidance();
  });
  byId("guidance-save").onclick = () => { void changeGuidance("save"); };
  byId("guidance-close").onclick = () => { void changeGuidance("close"); };
  byId("guidance-copy").onclick = () => {
    if (!pending && selectedVersion() && guidanceEdited) {
      const note = byId("guidance-text").value.trim();
      brief.value = brief.value.trim() ? brief.value.trim() + "\n\n" + note : note;
      guidanceEdited = false;
      setGuidance(guidance);
      brief.focus();
    }
  };
  byId("guidance-apply").onclick = () => {
    void perform("apply-guidance", async () => {
      const epoch = workspaceEpoch;
      try {
        const result = await invoke("game_dev_apply_guidance", guidance.request_id);
        pending = {request: guidance.text};
        updateDesign(result);
      } catch (error) {
        if (epoch !== workspaceEpoch) throw error;
        const profile = await invoke("game_dev_bootstrap", true).catch(() => null);
        if (epoch !== workspaceEpoch) throw error;
        pending = profile?.pending || (!profile && error.gameDevCode === "connection" ? {request: guidance.text} : null);
        if (profile) setGuidance(profile.guidance || null);
        phase = error.gameDevCode || "error";
        if (phase === "connection" && pending) failedChecks = 1;
        throw error;
      }
    }, "Отправляем уточнение отдельным запросом модели…");
  };

  model.addEventListener("change", () => {
    desiredLead = model.value;
    reviewerIds = selectedReviewers();
    syncControls();
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!isReady || !modelsReady || operation || profileBusy || pending || historyChecking) return;
    const source = selectedVersion();
    const data = {
      request: brief.value.trim(),
      preset_id: Number(model.value),
      background: assets.get("background")?.token || null,
      checkpoint_sound: assets.get("checkpoint_sound")?.token || null,
    };
    if (!data.request || !data.preset_id) return;
    const reviewers = selectedReviewers();
    if (reviewers.length) data.reviewer_ids = reviewers;
    if (chosenEngine() === "roblox-studio") data.engine = "roblox-studio";
    if (source) {
      data.game_id = source.game_id;
      data.prior_revision = source.revision_id;
    }
    void perform("generate", async () => {
      const epoch = workspaceEpoch;
      try {
        const result = await invoke("game_dev_generate", data);
        pending = {request: data.request, preset_id: data.preset_id, reviewer_ids: data.reviewer_ids,
          engine: data.engine || "godot4", game_id: data.game_id};
        updateDesign(result);
      } catch (error) {
        if (epoch !== workspaceEpoch) throw error;
        const profile = await invoke("game_dev_bootstrap", true).catch(() => null);
        if (epoch !== workspaceEpoch) throw error;
        pending = profile?.pending || (!profile && error.gameDevCode === "connection" ? {request: data.request} : null);
        phase = error.gameDevCode || "error";
        if (phase === "connection" && pending) failedChecks = 1;
        throw error;
      }
    }, "Сохраняем ТЗ и отправляем запрос модели…");
  });

  function showEditorSetup(engine) {
    byId("setup").open = true;
    byId(engine).focus();
  }

  async function openEditor(engine) {
    const pick = selectedVersion();
    const isStudio = engine === "studio";
    if (!isReady || profileBusy || operation || historyChecking || !pick || !dialog.open
        || isStudio !== (pick.engine === "roblox-studio")
        || (isStudio && (!windowsEditors || !studioPath))) return;
    const view = dialogGeneration;
    const epoch = workspaceEpoch;
    const current = () => dialog.open && view === dialogGeneration && epoch === workspaceEpoch
      && selectedVersion()?.game_id === pick.game_id && selectedVersion()?.revision_id === pick.revision_id;
    const missingEditor = isStudio ? "no_studio" : "no_godot";
    let needsEditor = false;
    await perform("open-editor", async () => {
      try {
        await invoke(isStudio ? "game_dev_open_studio" : "game_dev_open", pick.game_id, pick.revision_id);
      } catch (error) {
        if (!current()) return;
        if (error.gameDevCode === missingEditor) {
          if (isStudio) {
            studioPath = "";
            showStudio();
          } else {
            godotPath = "";
            showGodot();
          }
        }
        needsEditor = error.gameDevCode === missingEditor || error.gameDevCode === "editor_launch_failed";
        if (error.gameDevCode === "connection") {
          showStatus("Открытие редактора не подтверждено. Проверьте, появилось ли его окно.", "error");
          return;
        }
        throw error;
      }
      if (!current()) return;
      showStatus(isStudio ? "Запрошено открытие этой версии в Roblox Studio."
        : "Запрошено открытие этой версии в Godot. Когда редактор откроется, нажмите F5.", "success");
    }, "Запрашиваем открытие редактора…");
    if (needsEditor && current()) showEditorSetup(engine);
  }

  byId("open-godot").onclick = () => { void openEditor("godot"); };
  byId("open-studio").onclick = () => { void openEditor("studio"); };
  byId("configure-studio").onclick = () => showEditorSetup("studio");

  byId("reveal").addEventListener("click", () => {
    const pick = selectedVersion();
    if (!isReady || profileBusy || !windowsEditors || !pick) return;
    void perform("reveal", async () => {
      await invoke("game_dev_reveal", pick.game_id, pick.revision_id);
      showStatus("Папка сборки передана Проводнику.", "success");
    });
  });

  byId("export-roblox").addEventListener("click", () => {
    const pick = selectedVersion();
    if (!isReady || operation || profileBusy || !pick) return;
    void perform("export-roblox", async () => {
      const path = byId("roblox-path");
      path.textContent = "";
      path.hidden = true;
      const {place_path: placePath} = await invoke("game_dev_export_roblox", pick.game_id, pick.revision_id);
      if (typeof placePath !== "string" || !placePath.endsWith(".rbxlx")) {
        throw backendFailure("unknown");
      }
      path.textContent = placePath;
      path.hidden = false;
      showStatus("Файл Roblox сохранён локально. Studio не запускалась.", "success");
    }, "Экспортируем файл Roblox…");
  });

  showMaterials();
  syncControls();
  showPicker();
  exposeEntryPoints();
  window.addEventListener("pywebviewready", exposeEntryPoints);
})();
