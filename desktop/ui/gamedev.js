/* Game files stay local; the embedded backend handles the configured model. */
(() => {
  const byId = (id) => document.getElementById("local-games-" + id);
  const dialog = byId("dialog");
  const workspace = document.getElementById("app-screen");
  // A workspace dialog makes the page inert without signing the account out.
  const workspaceLocked = () => workspace.classList.contains("hidden");
  const gamePage = document.getElementById("game-workspace-page");
  const workTitle = document.getElementById("game-workspace-title");
  const workContent = document.getElementById("game-workspace-content");
  const visibleWorkspace = () => editing && !gamePage.classList.contains("hidden");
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
      name: "Godot 4", art: "godot", format: "project.godot", create: "Новая игра в Godot",
      setup: "Чтобы открыть сборку, выберите исполняемый файл Godot 4.3 или новее, а не папку и не ярлык.",
    },
    unity: {name: "Unity", art: "unity", format: "C#", native: true},
    unreal: {name: "Unreal Engine", art: "unreal", format: "C++", native: true},
    "roblox-studio": {
      name: "Roblox Studio", art: "roblox", format: ".rbxlx", create: "Новая игра в Roblox Studio",
      setup: "Выберите установленный RobloxStudioBeta.exe или RobloxStudio.exe, а не ярлык и не установщик. Loomis не публикует игру.",
    },
  };
  const version = byId("revision");
  const status = byId("status");
  const create = byId("create");
  const nameInput = byId("name");
  const dimension = create.elements.namedItem("dimension");
  const defaultDimension = engine => engine === "roblox-studio" ? "3D" : "2D";
  const gameDimension = item => item?.dimension || defaultDimension(item?.engine || newEngine);
  let chosenDimension = "";
  for (const radio of dimension) radio.onchange = () => { chosenDimension = dimension.value; };
  let creating = false;
  let workspaceData = null;
  let gameWorkspaces = [];
  let materialRows = [];
  let gameNotes = [];
  let editorReady = false;
  const noteDrafts = new Map();
  const feedbackDrafts = new Map();
  let createIds = [];
  let createMode = "";
  let createGroup = null;
  let gameModelMode = "";
  let workspaceRead = null;
  let editorChecking = false;
  let gameServerIssues = [];
  const draftWrites = new Map();
  const AUTOSAVE_MS = 320;
  let stage = "brief";
  const gamePlans = new Map();
  let planWatch;
  let locationChoice = null;
  let checkEpoch = 0;
  bindSpecResize(brief, byId("request-resize"));

  const modelPanels = [byId("creation-models"), byId("workspace-models")];
  const modelIds = () => [Number(model.value), ...selectedReviewers()].filter(Boolean);
  const hasGameModelChoice = () => createMode === "manual"
    || (["hub", "group"].includes(createMode) && createIds.length > 0);
  mountCreationModelPanel(modelPanels[0], "local-games");
  modelPanels[1].append(byId("model-panel").content.cloneNode(true));
  for (const [index, panel] of modelPanels.entries()) {
    const openModels = (mode) => {
      if (operation || pending || teamChanging || activeGamePlan()?.busy) return;
      if (mode === "manual") {
        if (!index) {
          createMode = "manual";
          createIds = [];
          createGroup = null;
          syncControls();
        }
        return;
      }
      const generation = dialogGeneration;
      const epoch = workspaceEpoch;
      const stillOpen = () => (index ? visibleWorkspace() : dialog.open) && generation === dialogGeneration && epoch === workspaceEpoch
        && (index ? editing : creating);
      const ids = index ? modelIds() : createMode === mode ? createIds : [];
      void openGameModelPicker(mode, modelCatalog, ids, stillOpen, (ids, group) => {
        if (index) {
          void changeRoster(ids, {mode}).catch(error => notify(error.message));
        } else {
          createMode = ids.length ? mode : "";
          createIds = ids;
          createGroup = group ?? null;
        }
        syncControls();
      }, index ? gamePage : dialog, index ? null : createGroup?.id);
    };
    for (const button of panel.querySelectorAll("[data-model-mode]")) {
      button.onclick = () => openModels(button.dataset.modelMode);
    }
    if (!index) byId("edit-models").onclick = () => openModels(createMode);
  }

  function applyTeam(ids) {
    desiredLead = String(ids[0] || "");
    reviewerIds = ids.slice(1);
    model.value = desiredLead;
    if (!ids.length) gameModelMode = "";
  }

  const messages = {
    account_required: "Войдите в подтверждённый аккаунт Loomis, чтобы открыть локальные игры.",
    unavailable: "Раздел доступен только в приложении Loomis на ПК. Если вы уже в нём, запустите приложение заново.",
    busy: "На этом ПК уже идёт сборка. Список обновится автоматически.",
    invalid_input: "Проверьте выбранную модель, ТЗ и исходную версию.",
    result_saved: "Ответ модели сохранён. Проверьте папку игры и место на диске. Можно отложить запись проекта и вернуться к ней в «Играх» без нового запроса.",
    result_held: "В «Играх» есть отложенный результат для этой игры. Сначала сохраните его.",
    repair_done: "Исправленная версия уже есть в сохранениях.",
    source_limit: "Выберите меньше правок. Предел контекста исходников — 96 КиБ.",
    source_changed: "Файлы изменились. Проверьте правки ещё раз.",
    source_missing: "Не удалось найти исходники выбранной версии в истории. Выберите другую версию.",
    plan_conflict: "План уже изменился или готовится. Проверьте ответ.",
    plan_stale: "ТЗ или команда изменились. Для разработки нужен новый утверждённый план.",
    plan_required: "Сначала утвердите план для текущего ТЗ и команды.",
    connection: "Связь прервалась. Loomis проверит сохранённую сборку, не отправляя запрос повторно.",
    pending: "Сначала проверьте состояние сохранённой сборки.",
    no_job: "Незавершённой сборки нет. Список версий обновлён.",
    guidance_stale: "Сборка или уточнение изменились. Проверьте текущее состояние.",
    guidance_pending: "Сначала примените или уберите предыдущее уточнение.",
    file_picker_failed: "Не открылось системное окно выбора файла. Попробуйте ещё раз.",
    editor_path_invalid: "Выберите исполняемый файл установленного редактора, а не ярлык или установщик.",
    editor_settings_failed: "Путь к редактору не сохранён. Проверьте доступ к профилю Loomis.",
    editor_launch_failed: "Не удалось запустить редактор. Сборка не изменилась. Проверьте установку или укажите редактор заново.",
    no_godot: "Сначала укажите исполняемый файл Godot.",
    no_studio: "Сначала укажите исполняемый файл Roblox Studio.",
    missing_revision: "Сборка недоступна на этом ПК. Вернитесь к списку игр и выберите другую.",
    io_error: "Не удалось записать или открыть файлы на этом ПК. Проверьте права доступа и свободное место.",
    builder_unavailable: "ТЗ и материалы можно сохранять. Сборка для этого движка пока недоступна.",
    workspace_location: "Папка игры недоступна. Проверьте, что локальный диск подключён, или выберите другую папку.",
    components_missing: "Нужны компоненты. Перепроверьте окружение перед сборкой.",
    editor_required: "Редактор не найден. Укажите путь, чтобы создать игру.",
    delete_unsafe: "Loomis не может безопасно удалить эту папку. Проверьте, нет ли в ней ссылок или другой рабочей папки.",
    delete_changed: "Папка игры изменилась. Откройте окно удаления заново и проверьте путь.",
    delete_failed: "Не удалось удалить папку игры. Закройте редактор и повторите попытку.",
    delete_partial: "Удаление не завершилось. Часть файлов игры могла быть удалена. Проверьте папку перед новой попыткой.",
    workspace_exists: "Такая папка уже есть. Выберите другое название или папку.",
    note_limit: "В игре можно хранить до 40 заметок.",
    workspace_name: "Введите название игры (до 100 символов).",
    material_name: "Проверьте название файла или папки.",
    material_limit: "Лимит материалов: 32 МБ на файл, 128 МБ всего, до 256 элементов.",
    material_duplicate: "Файл или папка с таким названием уже есть.",
    material_not_empty: "Сначала удалите содержимое папки.",
    material_partial: "Часть файлов могла добавиться. Проверьте обновлённый список материалов.",
    unknown: "Приложение не завершило действие. Повторите попытку.",
  };

  let workspaceEpoch = 0;
  let isReady = false;
  let operation = null;
  let profileBusy = false;
  let modelRead = null;
  let modelsReady = false;
  let modelCatalog = [];
  let teamChanging = false;
  let reviewerIds = [];
  let desiredLead = "";
  const draftTeams = new Map();
  const PROFILE_READ_MS = 9_000;
  const MODEL_READ_MS = 7_000;
  let godotPath = "";
  let studioPath = "";
  let windowsEditors = false;
  let revisions = [];
  const activeSaveIds = new Map();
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
  let workspaceTools = null;
  let openingButton = null;
  let openingCardList = null;
  let pending = null;
  let heldResults = [];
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
  const drafts = new Map();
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
    if (workspaceLocked()) throw backendFailure("account_required");
    let api = window.pywebview?.api;
    if (typeof api?.[method] !== "function" && typeof desktopSessionAPI !== "undefined") {
      api = await desktopSessionAPI || window.pywebview?.api;
    }
    if (typeof api?.[method] !== "function") throw backendFailure("unavailable");
    let result;
    try {
      result = await api[method](...args);
    } catch {
      if (epoch !== workspaceEpoch || workspaceLocked()) throw backendFailure("account_required");
      throw backendFailure("connection");
    }
    if (epoch !== workspaceEpoch || workspaceLocked()) throw backendFailure("account_required");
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
      showStatus(text,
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
    for (const [index, panel] of modelPanels.entries()) {
      const mode = index ? gameModelMode : createMode;
      const ids = index ? modelIds() : createIds;
      panel.querySelector("[data-model-mode=manual]").hidden = Boolean(index);
      for (const button of panel.querySelectorAll("[data-model-mode]")) {
        const active = mode === button.dataset.modelMode;
        button.classList.toggle("active", active);
        button.setAttribute("aria-pressed", String(active));
        button.disabled = Boolean(operation || pending || teamChanging) || (button.dataset.modelMode !== "manual" && !modelsReady);
      }
      const names = ids.map(id => modelCatalog.find(item => item.id === id)?.name ?? String(id));
      if (!index) {
        renderCreationModelSelection("local-games", createGroup ? [createGroup.name] : names);
        byId("edit-models").disabled = Boolean(operation || pending || teamChanging || !modelsReady);
        continue;
      }
      panel.querySelector("[data-model-badges]").replaceChildren(...names.map(name => element("span", "project-model-badge", name)));
      setText(panel.querySelector("[data-model-panel-note]"), ids.length
        ? "Все модели получат ТЗ. Первая ведёт проект и продолжит работу, даже если советники не ответят."
        : "Выберите модели перед сборкой.");
    }
  }

  const t = (message) => LoomisI18n.translate(message);
  const checkLabels = {
    credentials: "проверьте ключ и доступ",
    not_found: "модель не найдена",
    limited: "провайдер ограничил запросы",
    empty: "модель вернула пустой ответ",
    timeout: "истекло время ожидания ответа",
    unconfirmed: "ответ не подтверждён",
    channel_unavailable: "у провайдера нет доступного канала для этой модели",
    unavailable: "модель недоступна для игры",
    rejected: "провайдер отклонил проверку",
  };

  async function checkOne(options) {
    let checked;
    try {
      checked = await invoke("game_dev_check_team", options);
    } catch (error) {
      throw Object.assign(new Error(t(error.gameDevCode === "invalid_input"
        ? "Играм нужна текстовая модель с HTTPS API." : "Результат проверки моделей не подтверждён. Loomis не повторил запрос.")),
        {halt: true});
    }
    const rows = Array.isArray(checked.models) ? checked.models : [];
    const expected = options.preset_ids || [];
    if (checked.state === "ready" && (expected.length
      ? rows.length !== expected.length || expected.some((id, index) => rows[index]?.id !== id)
      : rows.length !== 1 || !Number.isSafeInteger(rows[0]?.id) || rows[0].id <= 0)) {
      throw Object.assign(new Error(t("Результат проверки моделей не подтверждён. Loomis не повторил запрос.")), {halt: true});
    }
    if (checked.state !== "ready" || !rows.length || rows.some(row => row.state !== "ready")) {
      const bad = rows.find(row => row.state !== "ready" && row.state !== "not_checked");
      const modelName = bad?.name || modelCatalog.find(item => item.id === bad?.id)?.name;
      const cause = t(checkLabels[bad?.state] || "ответ не подтверждён");
      throw Object.assign(new Error(checked.state === "checking" ? t("Проверка моделей уже идёт.")
        : [modelName, cause].filter(Boolean).join(": ")), {
        halt: checked.state === "checking" || !bad || (expected.length && bad.id !== expected[0]),
      });
    }
    return rows;
  }

  // Keep receipts for this selection only. A retry always needs a separate
  // click. A confirmed lead lets a new draft persist each success immediately.
  async function checkRoster(ids, current, {previous = [], persist} = {}) {
    const ready = new Set(ids.filter(id => previous.includes(id)));
    const names = id => modelCatalog.find(item => item.id === id)?.name || "#" + id;
    const failures = new Map();
    const panel = element("dialog", "glass-panel");
    panel.id = "game-team-check";
    const title = element("strong", "", t("Проверяем ответ моделей…"));
    panel.setAttribute("aria-label", title.textContent);
    const rows = element("div", "stack");
    rows.dataset.userContent = "";
    rows.setAttribute("role", "status");
    const actions = element("div", "spec-buttons");
    const hint = element("small", "hint", uiCopy(
      "До 120 с и 256 токенов ответа на модель. Проверка и каждый повтор могут расходовать токены.",
      "Up to 120 s and 256 output tokens per model. Checks and retries may cost tokens."));
    panel.append(title, rows, hint, actions);
    document.body.append(panel);
    const button = (host, label, run) => {
      const b = element("button", "button secondary small", label);
      b.type = "button";
      b.onclick = run;
      host.append(b);
      return b;
    };
    const selected = () => ids.filter(id => ready.has(id));
    let stopped = false, decide, checking, started;
    const stop = () => {
      stopped = true;
      if (decide) decide(null);
      else actions.replaceChildren(element("span", "hint", uiCopy("Завершаем проверку…", "Finishing check…")));
    };
    panel.oncancel = event => { event.preventDefault(); stop(); };
    function render() {
      rows.replaceChildren();
      for (const id of ids) {
        const state = ready.has(id) ? uiCopy("готова", "ready")
          : checking === id ? Math.floor((performance.now() - started) / 1000) + uiCopy(" с", " s")
          : uiCopy("не проверена", "not checked");
        const row = element("div", "local-games-actions");
        row.append(element("span", "", failures.get(id) || names(id) + " — " + state));
        if (decide && !ready.has(id)) {
          const retry = button(row, failures.has(id) ? uiCopy("Повторить", "Retry") : uiCopy("Проверить", "Check"),
            () => decide(id));
          retry.dataset.probeId = id;
        }
        rows.append(row);
      }
    }
    const watch = setInterval(() => {
      if (!current()) stop();
      else if (checking) render();
    }, 500);
    try {
      panel.showModal();
      let queue = ids.filter(id => !ready.has(id));
      while (current()) {
        decide = null;
        actions.replaceChildren();
        if (queue.length > 1) button(actions, uiCopy("Остановить после этой", "Stop after this one"), stop);
        for (const id of queue) {
          if (stopped || !current()) break;
          checking = id;
          started = performance.now();
          failures.delete(id);
          render();
          try {
            await checkOne({preset_ids: [id]});
          } catch (error) {
            failures.set(id, error.message);
            if (error.halt) break;
            continue;
          } finally {
            checking = null;
          }
          if (!current()) return null;
          ready.add(id);
          if (persist && ready.has(ids[0])) await persist(selected());
        }
        if (!current()) return null;
        if (ready.size === ids.length) return stopped && !persist ? null : ids;
        if (ids.length === 1 && failures.size) throw new Error(failures.get(ids[0]));
        const available = selected();
        const choice = await new Promise(resolve => {
          decide = resolve;
          title.textContent = uiCopy("Результаты проверки", "Check results");
          actions.replaceChildren();
          render();
          if (available.length && (persist || available.some(id => !previous.includes(id))
              || available.join() !== previous.join())) {
            const label = !ready.has(ids[0])
              ? uiCopy("Назначить ведущей", "Use as lead") + " · " + names(available[0])
              : uiCopy("Продолжить с подключёнными", "Continue with connected models");
            button(actions, label, () => resolve("accept")).id = "game-team-accept";
          }
          button(actions, persist ? uiCopy("Открыть черновик", "Open draft") : uiCopy("Оставить прежнюю команду", "Keep current team"), stop);
        });
        if (!choice || !current()) return null;
        if (choice === "accept") {
          if (persist && !ready.has(ids[0])) await persist(available);
          return available;
        }
        stopped = false;
        title.textContent = t("Проверяем ответ моделей…");
        queue = [choice];
      }
      return null;
    } finally {
      clearInterval(watch);
      panel.close();
      panel.remove();
    }
  }

  function localTeamIds() {
    return [Number(desiredLead), ...reviewerIds].filter(Boolean);
  }

  async function changeRoster(ids, {mode, manual} = {}) {
    if (!selectedGame || !isReady || workspaceRead || pending || operation || teamChanging) {
      throw new Error(t("Команда недоступна, пока идёт сборка или сохранение."));
    }
    const previous = localTeamIds();
    if (ids.length + Number(Boolean(manual)) > 3) throw new Error(t("В команду игры можно подключить не больше трёх моделей."));
    const game = selectedGame;
    const epoch = workspaceEpoch;
    const stillCurrent = () => game === selectedGame && epoch === workspaceEpoch && visibleWorkspace() && !workspaceLocked();
    teamChanging = true;
    syncControls();
    try {
      if (manual) {
        const [item] = await checkOne({manual: {name: manual.name, provider: manual.provider, model: manual.model,
          base_url: manual.settings.base_url, api_key: manual.settings.api_key}});
        if (!stillCurrent()) throw new Error(t("Нельзя изменить команду другой игры."));
        const details = {...item, provider: manual.provider, model: manual.model};
        modelCatalog.push(details);
        model.append(new Option(details.name, String(details.id)));
        ids = [...ids, details.id];
      } else {
        const verify = ids.filter(id => !previous.includes(id));
        if (verify.length) {
          ids = await checkRoster(ids, stillCurrent, {previous});
          if (!ids) return;
        }
        if (!stillCurrent()) throw new Error(t("Нельзя изменить команду другой игры."));
      }
      // Team and brief are independent native patches; don't lose either on disk.
      if (!await flushGameDraft(game) || !stillCurrent()) throw new Error(t("Не удалось сохранить команду."));
      try {
        await saveGameDraft(game, null, ids);
      } catch (error) {
        if (!stillCurrent()) return;
        const confirmed = await readSavedTeam(game);
        if (JSON.stringify(confirmed) !== JSON.stringify(ids)) throw error;
      }
      if (!stillCurrent()) return;
      if (workspaceData?.game_id === game) workspaceData.model_ids = ids;
      for (const key of draftTeams.keys()) if (key.startsWith(game + ":")) draftTeams.set(key, ids);
      applyTeam(ids);
      if (mode) gameModelMode = mode;
    } catch (error) {
      throw error.gameDevCode ? new Error(t(messages[error.gameDevCode] || "Не удалось сохранить команду.")) : error;
    } finally {
      if (epoch === workspaceEpoch) {
        teamChanging = false;
        syncControls();
      }
    }
  }

  function openGameAgentModal({manual = false, preselected = [], fromTeam = false, checkFailed = false} = {}) {
    const game = selectedGame;
    const epoch = workspaceEpoch;
    const current = () => selectedGame === game && epoch === workspaceEpoch && visibleWorkspace() && !workspaceLocked();
    const target = {game: {
      current,
      eligible: id => modelCatalog.some(item => item.id === id) && !localTeamIds().includes(id),
      add: ids => changeRoster([...localTeamIds(), ...ids]),
      manual: candidate => changeRoster(localTeamIds(), {manual: candidate}),
    }, afterSave: () => fromTeam ? byId("team-button").click() : showModal()};
    if (checkFailed) {
      openCreationModelRecovery(target, preselected);
      const report = document.getElementById("agent-probe-report");
      report.textContent = checkFailed;
      report.hidden = false;
    }
    else openAgentModal(target, manual, preselected);
  }

  byId("team-button").onclick = () => {
    if (!selectedGame || !visibleWorkspace() || workspaceLocked()) return;
    const game = selectedGame;
    const epoch = workspaceEpoch;
    const view = dialogGeneration;
    const current = () => selectedGame === game && epoch === workspaceEpoch
      && view === dialogGeneration && visibleWorkspace() && !workspaceLocked();
    let rendered, timer, reads = 0, inFlight = false, started = false, stale = false;
    const signals = new Map();
    let agents = new Map();
    const modalCurrent = () => current() && gameTeamView === team
      && !document.getElementById("workspace-team-modal").inert;
    const queueProgress = (delay) => {
      clearTimeout(timer);
      if (started && modalCurrent() && !document.hidden) timer = setTimeout(readProgress, delay);
    };
    const paintSignals = () => {
      const labels = {sleeping: "Спит", waiting: "Ждёт своей очереди",
        working: "Работает", completed: "Задача выполнена", error: "Агент недоступен"};
      for (const [id, {light, name}] of signals) {
        const agent = agents.get(id);
        const status = Object.hasOwn(labels, agent?.status) ? agent.status : "sleeping";
        const label = status === "error" && agent?.last_error
          ? t(agent.last_error) : t(labels[status]);
        renderAgentStatus(light, status, stale ? label + " · " + t("Последний подтверждённый статус") : label, name);
      }
    };
    async function readProgress() {
      if (!started || !modalCurrent() || inFlight || document.hidden) return;
      const read = ++reads;
      const live = () => started && modalCurrent() && reads === read;
      inFlight = true;
      let delay = 0;
      try {
        const result = await readBeforeDeadline("game_dev_progress", PROFILE_READ_MS, game);
        if (!live()) return;
        const expected = pending?.game_id === game ? pending.request_id : null;
        if (expected && result.request_id && result.request_id !== expected) {
          agents.clear(); // A previous attempt cannot describe the current receipt.
          delay = CHECK_INTERVAL;
        } else {
          agents = new Map((Array.isArray(result.agents) ? result.agents : [])
            .filter(row => Number.isSafeInteger(row?.id) && row.id > 0)
            .map(row => [row.id, row]));
          delay = result.state === "running" || (result.state == null && (pending || operation === "generate"))
            ? CHECK_INTERVAL : 0;
        }
        stale = false;
        paintSignals();
      } catch {
        if (!live()) return;
        stale = true;
        paintSignals();
        delay = 3_000;
      } finally {
        if (live()) {
          inFlight = false;
          if (delay) queueProgress(delay);
        }
      }
    }
    const resumeProgress = () => {
      if (document.hidden) clearTimeout(timer);
      else if (!inFlight) queueProgress(0);
    };
    const team = {
      current,
      add: () => openGameAgentModal({fromTeam: true}),
      start: () => {
        if (started || typeof window.pywebview?.api?.game_dev_progress !== "function") return;
        started = true;
        document.addEventListener("visibilitychange", resumeProgress);
        window.addEventListener("online", resumeProgress);
        queueProgress(0);
      },
      stop: () => {
        started = inFlight = false;
        reads += 1;
        clearTimeout(timer);
        rendered = undefined;
        document.removeEventListener("visibilitychange", resumeProgress);
        window.removeEventListener("online", resumeProgress);
      },
      render: () => {
        if (!modalCurrent()) return;
        const ids = localTeamIds();
        const add = document.getElementById("add-agent-button");
        const busy = Boolean(operation || pending || teamChanging || workspaceRead);
        add.hidden = Boolean(pending || ids.length >= 3);
        add.disabled = !modelsReady || busy;
        const rows = ids.map(id => modelCatalog.find(item => item.id === id) || {id, name: String(id)});
        const key = JSON.stringify(rows);
        if (rendered === key) return;
        rendered = key;
        signals.clear();
        renderWorkspaceTeamCards(rows.map(agent => {
          const {card, light} = makeWorkspaceAgentCard(agent, event => {
            if (!current() || operation || pending || teamChanging || workspaceRead) return;
            openContextMenu(event, {kind: "game-agent", item: agent, team, current,
              remove: () => {
                if (!current()) throw new Error(t("Нельзя изменить команду другой игры."));
                rendered = undefined;
                return changeRoster(localTeamIds().filter(id => id !== agent.id));
              }});
          });
          signals.set(agent.id, {light, name: agent.name});
          return card;
        }));
        paintSignals();
      },
    };
    showWorkspaceTeam(team);
    if (!modelsReady) void refreshModelChoices();
  };

  function acceptanceKey(item) {
    return activeProjectKey + ":accepted:" + item.game_id + ":" + item.revision_id;
  }

  function gameState(item) {
    const id = item?.game_id || selectedGame;
    const session = gamePlans.get(id);
    if (item?.location_missing) return "blocked";
    if (heldResults.includes(id) || (phase === "result_saved" && pending?.game_id === id)) return "paused";
    if ((id === selectedGame && operation === "generate") || pending?.game_id === id) {
      return ["not_found", "not_sent", "rejected", "invalid_design", "outcome_unknown", "channel_unavailable"].includes(phase)
        ? "paused" : "running";
    }
    if (session?.busy || session?.plan?.state === "running") return "planning";
    if (session?.error || (session?.missing?.length && (id !== selectedGame || planMatchesDraft(session.plan)))) return "paused";
    if (session?.plan?.state === "ready" && (id !== selectedGame || planMatchesDraft(session.plan))) return "awaiting_approval";
    if (item?.revision_id) return localStorage.getItem(acceptanceKey(item)) ? "completed" : "review_pending";
    return session?.plan?.state === "approved" && (id !== selectedGame || planMatchesDraft(session.plan))
      ? "approved" : "draft";
  }

  byId("confirm-build").onclick = () => {
    const item = selectedVersion();
    if (!item || operation || pending || stage !== "final" || !visibleWorkspace()) return;
    const key = acceptanceKey(item);
    if (localStorage.getItem(key)) localStorage.removeItem(key);
    else localStorage.setItem(key, "1");
    syncControls();
    renderLibrary();
  };

  function gameComponents() {
    const session = activeGamePlan();
    const names = !pending && session?.missing?.length && planMatchesDraft(session.plan) ? session.missing : [];
    const box = byId("components");
    const failed = Boolean(session?.error && !pending && stage === "develop");
    const key = JSON.stringify([selectedGame, session?.epoch, session?.plan?.digest, names, failed, LoomisI18n.language]);
    if (key !== box.dataset.key) {
      box.dataset.key = key;
      const valid = () => planTokenCurrent(session) && visibleWorkspace() && box.dataset.key === key;
      const recheck = async () => {
        if (!valid()) return;
        await readGamePlan(session);
        if (!planTokenCurrent(session) || !visibleWorkspace()) return;
        if (session.error) notify(session.error);
        const intent = session.intent;
        if (!intent || session.reading || session.error || session.missing?.length) return;
        session.intent = null;
        if (stage === "develop" && intent.view === dialogGeneration && intent.digest === approvedGamePlan()?.digest
            && intent.source === selectedVersion()?.revision_id && !byId("build").disabled) form.requestSubmit();
      };
      if (failed) {
        box.dataset.contents = "error";
        box.hidden = false;
        const text = element("span", "", uiCopy("Не удалось проверить план игры.", "Could not check the game plan."));
        text.setAttribute("role", "status");
        box.replaceChildren(text, componentButton(uiCopy("Перепроверить", "Recheck"), recheck));
        return true;
      }
      const open = () => componentHelp(names, valid, recheck);
      paintComponentNotice(box, names, open, recheck);
      if (names.length && visibleWorkspace() && session.prompt !== key && !document.querySelector("dialog[open]")) {
        session.prompt = key;
        open();
      }
    }
    return failed || names.length > 0;
  }

  function syncControls() {
    byId("stats-button").disabled = Boolean(workspaceRead);
    const blocked = !isReady || operation !== null || teamChanging || profileBusy || Boolean(historyChecking);
    if (operation === "create") create.setAttribute("aria-busy", "true");
    else create.removeAttribute("aria-busy");
    if (creating) paintCreationValidation(create, gameCreationIssues());
    byId("location-pick").disabled = Boolean(operation);
    byId("location-reset").disabled = Boolean(operation);
    byId("environment-pick").disabled = blocked;
    byId("environment-retry").disabled = Boolean(operation);
    byId("review").disabled = Boolean(workspaceRead || operation || !brief.value.trim());
    byId("note-open").disabled = noteDrafts.has(selectedGame);
    byId("note-save").disabled = !byId("note-text").value.trim();
    for (const button of fields.querySelectorAll("#local-games-notes-list .spec-row-action, .game-excerpt-button")) {
      button.disabled = noteDrafts.has(selectedGame) || button.hasAttribute("aria-busy");
    }
    byId("create-back").disabled = Boolean(operation);
    nameInput.disabled = Boolean(operation);
    for (const radio of dimension) radio.disabled = Boolean(operation);
    version.disabled = Boolean(historyChecking);
    fields.disabled = blocked || Boolean(pending) || Boolean(workspaceRead);
    byId("pending").hidden = !pending;
    byId("check-design").disabled = operation !== null;
    byId("hold-design").hidden = phase !== "result_saved" || !pending?.request_id;
    byId("hold-design").disabled = operation !== null;
    byId("hold-design").textContent = uiCopy("Отложить запись проекта", "Save project later");
    byId("drop-design").disabled = operation !== null;
    byId("drop-design").hidden = !["not_found", "outcome_unknown", "not_sent", "rejected", "invalid_design", "channel_unavailable"].includes(phase);
    setText(byId("check-design"), phase === "not_found" ? "Отправить сохранённое ТЗ" : "Проверить сборку");
    byId("godot").disabled = blocked;
    byId("studio").disabled = blocked || !windowsEditors;
    model.disabled = !modelsReady;
    const profile = engines[chosenEngine()];
    const native = Boolean(profile?.native);
    const help = byId("native-help");
    help.hidden = !native;
    if (native) {
      help.textContent = chosenEngine() === "unity"
        ? uiCopy("Unity 6 · Команда напишет код на C# по вашему ТЗ. Для запуска откройте сцену Loomis и нажмите Play. Вложения остаются на ПК.",
                 "Unity 6 · The team will write C# for your game. Open the Loomis scene and press Play. Attachments stay on this PC.")
        : uiCopy("Unreal Engine 5 · Команда напишет код по вашему ТЗ. Для запуска соберите модуль C++ в редакторе. Вложения остаются на ПК.",
                 "Unreal Engine 5 · The team will write code for your game. Build the C++ module before playing. Attachments stay on this PC.");
      byId("open-native").textContent = uiCopy("Открыть в ", "Open in ") + profile.name;
    }
    const buildView = stage === "develop" || stage === "final";
    byId("setup").hidden = native || !buildView
      || !selectedVersion() || (chosenEngine() === "roblox-studio" ? !windowsEditors || Boolean(studioPath) : Boolean(godotPath))
      && !byId("setup").open;
    const missing = gameComponents();
    const pick = selectedVersion();
    const confirmBuild = byId("confirm-build");
    confirmBuild.hidden = stage !== "final" || !pick || Boolean(pending);
    confirmBuild.disabled = blocked;
    confirmBuild.textContent = pick && localStorage.getItem(acceptanceKey(pick))
      ? uiCopy("Вернуть на проверку", "Return to review") : uiCopy("Подтвердить завершение", "Confirm completion");
    showStageTag(document.getElementById("game-stage-tag"), gameState(pick));
    byId("extended-output").disabled = blocked || Boolean(pending);
    byId("build").disabled = missing || activeGamePlan()?.error || activeGamePlan()?.reading || blocked || Boolean(pending) || Boolean(workspaceRead)
      || !modelsReady || !approvedGamePlan();
    const roblox = chosenEngine() === "roblox-studio";
    const hasRevision = Boolean(selectedVersion());
    // After reopening a pending edit the native receipt owns the exact base.
    // The local library may show a newer revision; do not present it as that base.
    byId("grid").hidden = !hasRevision || Boolean(pending);
    byId("result").hidden = !buildView || !hasRevision || Boolean(pending);
    byId("final-description").hidden = stage !== "final";
    setText(byId("result-title"), stage === "final" ? "Финал" : "Выбранная сборка");
    const gdCheck = chosenEngine() === "godot4";
    byId("script-check").hidden = pick?.kind !== "source" || (!gdCheck && !windowsEditors);
    byId("script-check").textContent = gdCheck ? uiCopy("Проверить скрипты в Godot", "Check scripts in Godot")
      : roblox ? uiCopy("Проверить Luau", "Check Luau") : uiCopy("Проверить компиляцию", "Check compilation");
    byId("repair").textContent = gdCheck ? uiCopy("Исправить и перепроверить", "Repair and recheck")
      : uiCopy("Создать исправленную версию", "Create repaired revision");
    byId("script-check").disabled = byId("repair").disabled = blocked || Boolean(pending);
    byId("open-godot").disabled = blocked || !hasRevision || roblox || native;
    byId("export-roblox").disabled = blocked || !hasRevision || roblox || native || Boolean(pick?.kind);
    byId("open-native").hidden = !native || !windowsEditors;
    byId("open-native").disabled = blocked || !hasRevision || !native || !windowsEditors;
    byId("open-godot").hidden = roblox || native;
    byId("export-roblox").hidden = roblox || native || ["source", "collection"].includes(selectedVersion()?.kind);
    byId("open-studio").hidden = !roblox || !windowsEditors;
    byId("open-studio").disabled = blocked || !hasRevision || !studioPath || !windowsEditors;
    byId("configure-studio").hidden = !roblox || !windowsEditors || Boolean(studioPath);
    byId("configure-studio").disabled = blocked;
    byId("reveal").hidden = !windowsEditors;
    byId("reveal").disabled = blocked || !hasRevision || !windowsEditors;
    renderStages();
    paintWorkspaceTools();
    form.setAttribute("aria-busy", String(operation === "generate" || profileBusy));
    renderGuidance();
    renderTeam();
    if (gameTeamView?.current()) gameTeamView.render();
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
    for (const item of revisions) {
      if (!newest.has(item.game_id) || activeSaveIds.get(item.game_id) === item.revision_id) {
        newest.set(item.game_id, item);
      }
    }
    for (const item of gameWorkspaces) {
      const build = newest.get(item.game_id);
      newest.set(item.game_id, build ? {...build, title: item.title, dimension: item.dimension || build.dimension} : item);
    }
    return new Map([...newest].sort((a, b) => String(b[1].created_at || "").localeCompare(String(a[1].created_at || ""))));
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
    const heldBox = document.getElementById("game-library-held");
    heldBox.hidden = !heldResults.length;
    const heldKey = JSON.stringify([heldResults, Boolean(pending || operation), LoomisI18n.language,
      heldResults.map(id => { const game = newest.find(item => item.game_id === id); return [game?.title, game?.location_missing]; })]);
    if (heldBox.dataset.key !== heldKey) {
      heldBox.dataset.key = heldKey;
      heldBox.replaceChildren(...heldResults.map(id => {
        const row = element("div", "game-library-pending glass-panel");
        const label = element("p", "");
        label.dataset.userContent = "";
        label.textContent = (newest.find(item => item.game_id === id)?.title || id)
          + uiCopy(" · Ответ модели сохранён", " · Model response saved");
        const button = element("button", "button secondary");
        button.type = "button";
        button.disabled = Boolean(pending || operation);
        button.textContent = uiCopy("Записать проект без запроса к модели", "Save project without a model call");
        button.onclick = () => void publishHeldResult(id);
        row.append(label, button);
        if (newest.find(item => item.game_id === id)?.location_missing) {
          const recover = element("button", "button secondary", uiCopy("Выбрать новую папку", "Choose new location"));
          recover.type = "button";
          recover.disabled = button.disabled;
          recover.onclick = () => void publishHeldResult(id, true);
          row.append(recover);
        }
        return row;
      }));
    }
    const tile = document.getElementById("welcome-create-game");
    const target = newest.find(item => item.game_id === pending?.game_id) || newest.find(item => !item.location_missing);
    tile.dataset.userContent = "";
    tile.querySelector("strong").textContent = target ? uiCopy("Вернуться к игре", "Return to game")
      : uiCopy("Создать игру", "Create game");
    tile.querySelector("small").textContent = target ? target.title + " · " + t(projectCollectionStatus(gameState(target)))
      : uiCopy("Выбрать движок", "Choose an engine");
    tile.onclick = () => openDialog(tile, target);
    tile.setAttribute("aria-controls", target ? "game-workspace-page" : "local-games-dialog");
    if (target) tile.removeAttribute("aria-haspopup");
    else tile.setAttribute("aria-haspopup", "dialog");
    const visible = gameLibrarySearch.apply(newest, item => {
      const profile = engines[item.engine] || engines.godot4;
      return [item.title, profile.name, item.engine, gameDimension(item), profile.format].join(" ");
    });
    const key = JSON.stringify(visible.map(item => [item.game_id, item.revision_id, item.title, item.engine, item.dimension, item.location_missing, gameState(item), LoomisI18n.language]));
    const recent = newest.slice(0, 4);
    const recentKey = JSON.stringify(recent.map(item => [item.game_id, item.revision_id, item.title, item.engine, item.dimension, item.location_missing, gameState(item), LoomisI18n.language]));
    replaceGameList(recentList, recentKey, () => recent.map(item => {
      const profile = engines[item.engine] || engines.godot4;
      const button = document.createElement("button");
      button.className = "project-button recent-game-button";
      button.dataset.userContent = "";
      button.dataset.gameId = item.game_id;
      button.type = "button";
      button.title = item.title;
      button.setAttribute("aria-label", item.title);
      bindGameMenu(button, item);
      button.setAttribute("aria-controls", "game-workspace-page");
      const art = document.createElement("img");
      art.src = "/static/engines/" + profile.art + ".svg";
      art.alt = "";
      const name = document.createElement("span");
      name.className = "project-name";
      name.dataset.userContent = "";
      name.textContent = item.title;
      const tag = document.createElement("span");
      showStageTag(tag, gameState(item), true);
      button.append(art, name, tag);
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
      bindGameMenu(button, item);
      button.setAttribute("aria-controls", "game-workspace-page");
      const artwork = document.createElement("img");
      artwork.src = "/static/engines/" + profile.art + ".svg";
      artwork.alt = "";
      const copy = document.createElement("span");
      const title = document.createElement("strong");
      title.dataset.userContent = "";
      title.textContent = item.title;
      const subtitle = document.createElement("small");
      subtitle.dataset.userContent = "";
      subtitle.textContent = profile.name + " · " + gameDimension(item) + " · " + (item.location_missing ? LoomisI18n.translate("Папка недоступна")
        : item.revision_id ? profile.format : LoomisI18n.translate("Без сборки"));
      const tag = document.createElement("span");
      showStageTag(tag, gameState(item));
      const line = document.createElement("div");
      line.className = "lm-title";
      line.append(title, tag);
      copy.append(line, subtitle);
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

  const gameMenu = document.getElementById("game-context-menu");
  let gameMenuTarget = null;
  let gameMenuButton = null;
  function closeGameMenu(restoreFocus = false) {
    gameMenu.inert = true;
    if (restoreFocus) gameMenuButton?.focus({preventScroll: true});
    gameMenuTarget = gameMenuButton = null;
  }
  function bindGameMenu(button, item) {
    const open = event => {
      event.preventDefault();
      if (operation || workspace.inert) return;
      gameDeleteRequest += 1;
      closeProjectContextMenu();
      closeContextMenu();
      gameMenuTarget = item;
      gameMenuButton = button;
      positionContextMenu(gameMenu, event, button);
      gameMenu.inert = false;
      gameMenu.querySelector("button").focus({preventScroll: true});
    };
    button.addEventListener("contextmenu", open);
    button.addEventListener("keydown", event => {
      if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) open(event);
    });
  }

  function renameLocalGame(item) {
    openWorkspaceRename({
      title: "Переименовать игру", name: item.title, maxLength: 100,
      emptyMessage: messages.workspace_name,
      submit: async (button, title) => {
        if (operation || workspaceLocked()) return;
        const id = item.game_id;
        const epoch = workspaceEpoch;
        const revision = modalRevision;
        button.disabled = true;
        try {
          await perform("game-action", async () => {
            try {
              const outcome = await invoke("game_dev_workspace_action", id, "rename", title);
              if (epoch !== workspaceEpoch || workspaceLocked()) return;
              if (revision === modalRevision) showModal();
              const current = newestGames().get(id);
              if (current) {
                gameWorkspaces = [{...current, title: outcome.title}, ...gameWorkspaces.filter(work => work.game_id !== id)];
              }
              if (workspaceData?.game_id === id) workspaceData = {...workspaceData, title: outcome.title};
              if (selectedGame === id) showSelection();
            } catch (error) {
              if (epoch === workspaceEpoch && !workspaceLocked()) {
                notify(messages[error.gameDevCode] || messages.unknown);
              }
            }
          }, "", true);
        } finally {
          button.disabled = false;
        }
      },
    });
  }

  async function actOnGame(id, action, {deleteFiles = false, ticket = null} = {}) {
    const epoch = workspaceEpoch;
    let completed = false;
    await perform("game-action", async () => {
      try {
        if (action === "delete" && !await flushGameDraft(id)) throw backendFailure("io_error");
        const outcome = deleteFiles
          ? await invoke("game_dev_workspace_action", id, action, null, true, ticket)
          : await invoke("game_dev_workspace_action", id, action, null);
        if (deleteFiles && outcome.files_deleted !== true) throw backendFailure("delete_failed");
        if (action === "delete") {
          if (outcome.cleanup_warning) notify("Папка игры удалена, но не удалось очистить её индекс Loomis.");
          draftWrites.delete(id);
          noteDrafts.delete(id);
          feedbackDrafts.delete(id);
          gameWorkspaces = gameWorkspaces.filter(work => work.game_id !== id);
          revisions = revisions.filter(work => work.game_id !== id);
          for (const key of drafts.keys()) if (key.startsWith(id + ":")) { drafts.delete(key); draftTeams.delete(key); }
          if (selectedGame === id) {
            activeDraft = "";
            workspaceData = null;
            materialRows = [];
            updateGameChoices("", "");
            if (visibleWorkspace()) showHubPage(false, "games");
          }
        }
        completed = true;
      } catch (error) {
        if (epoch === workspaceEpoch && !workspaceLocked()) notify(messages[error.gameDevCode] || messages.unknown);
      }
    }, "", true);
    return completed;
  }
  let gameDeleteRequest = 0;
  async function confirmGameDeletion(item, opener) {
    const epoch = workspaceEpoch;
    const revision = modalRevision;
    const request = ++gameDeleteRequest;
    const current = () => epoch === workspaceEpoch && request === gameDeleteRequest && !workspaceLocked();
    let info;
    try {
      info = await readBeforeDeadline("game_dev_workspace_action", 4000, item.game_id, "delete_info", null);
    } catch {
      // If the folder cannot be verified, only offer to remove the list entry.
    }
    if (!current() || revision !== modalRevision || operation || workspace.inert
        || dialog.open || !opener?.isConnected || !opener.getClientRects().length) return;
    const allowed = info?.can_delete_files === true && typeof info.folder_path === "string"
      && typeof info.delete_token === "string";
    openGameDeleteConfirmation({
      title: item.title,
      path: allowed ? info.folder_path : "",
      deleteToken: allowed ? info.delete_token : null,
      current,
      remove: (deleteFiles, ticket) => actOnGame(item.game_id, "delete", {deleteFiles, ticket}),
    });
  }
  gameMenu.addEventListener("click", event => {
    const action = event.target.closest("[data-game-action]")?.dataset.gameAction;
    if (!action || !gameMenuTarget || operation) return;
    const item = gameMenuTarget;
    const opener = gameMenuButton;
    closeGameMenu(true);
    if (action === "reveal") return void actOnGame(item.game_id, action);
    if (action === "rename") return renameLocalGame(item);
    if (action === "delete") return void confirmGameDeletion(item, opener);
  });
  gameMenu.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      event.preventDefault();
      closeGameMenu(true);
    } else if (["ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) {
      event.preventDefault();
      const items = [...gameMenu.querySelectorAll("button:not([hidden]):enabled")];
      const index = items.indexOf(document.activeElement);
      const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1
        : (index + (event.key === "ArrowUp" ? -1 : 1) + items.length) % items.length;
      items[next]?.focus();
    }
  });
  gameMenu.addEventListener("focusout", event => {
    if (!gameMenu.contains(event.relatedTarget)) closeGameMenu();
  });
  document.addEventListener("pointerdown", event => {
    if (!gameMenu.contains(event.target)) closeGameMenu();
  });
  window.addEventListener("resize", () => closeGameMenu());

  function updateGameChoices(preferredGame = selectedGame, preferredRevision = version.value) {
    selectedGame = newestGames().has(preferredGame) || workspaceData?.game_id === preferredGame ? preferredGame : "";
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

  function paintNoteComposer() {
    const draft = noteDrafts.get(selectedGame);
    byId("note-text").value = draft?.text ?? "";
    byId("note-composer").hidden = !draft;
    byId("note-open").setAttribute("aria-expanded", String(Boolean(draft)));
    setText(byId("note-save"), draft?.id ? "Сохранить изменения" : "Добавить");
    if (draft) byId("notes").open = true;
  }

  function editGameNote(note) {
    if (!selectedGame || operation || workspaceRead || pending) return;
    if (noteDrafts.has(selectedGame)) return;
    noteDrafts.set(selectedGame, {id: note?.id ?? null, text: note?.text ?? "",
      key: note?.id ?? newGamePlanId().replaceAll("-", "")});
    paintNoteComposer();
    syncControls();
    byId("note-text").focus();
  }

  // Only a confirmed copy joins the visible brief. No hidden inputs go to planning or generation.
  const excerpt = byId("excerpt");
  const excerptText = byId("excerpt-text");
  const excerptAdd = byId("excerpt-add");
  const excerptCount = byId("excerpt-count");
  let excerptSource = null;
  let excerptRequest = 0;

  function excerptCurrent(source) {
    return source && source.request === excerptRequest && source.game === selectedGame && source.epoch === workspaceEpoch
      && source.draft === activeDraft && source.original === brief.value && source.row.isConnected
      && stage === "brief" && visibleWorkspace() && !workspaceLocked()
      && !pending && !workspaceRead && !noteDrafts.has(selectedGame);
  }

  function updateExcerpt() {
    const text = excerptText.value.trim();
    const previous = excerptSource?.original || "";
    const combined = previous.trim() ? previous + "\n\n" + text : text;
    const over = combined.length - brief.maxLength;
    const duplicate = text && ("\n" + previous.trim() + "\n").includes("\n" + text + "\n");
    excerptAdd.disabled = !text || over > 0 || Boolean(duplicate);
    excerptCount.toggleAttribute("data-error", over > 0 || Boolean(duplicate));
    excerptCount.textContent = duplicate ? uiCopy("Этот текст уже есть в ТЗ.", "This text is already in the brief.")
      : over > 0 ? uiCopy("Сократите текст на " + over + " симв.", "Remove " + over + " characters.")
      : uiCopy("Размер ТЗ", "Brief length") + " · " + combined.length + " / " + brief.maxLength;
    return combined;
  }

  function clearExcerpt() {
    excerptSource = null;
    excerptText.value = "";
    excerptCount.textContent = "";
  }

  excerpt.addEventListener("close", () => { if (!excerpt.open) clearExcerpt(); });
  byId("excerpt-cancel").onclick = () => excerpt.close();
  excerptText.oninput = updateExcerpt;
  byId("excerpt-form").onsubmit = event => {
    event.preventDefault();
    const combined = updateExcerpt();
    if (excerptAdd.disabled) return;
    if (!excerptCurrent(excerptSource) || fields.disabled) {
      excerpt.close();
      return;
    }
    excerpt.close();
    brief.value = combined;
    brief.dispatchEvent(new Event("input", {bubbles: true}));
    brief.focus();
    brief.setSelectionRange(combined.length, combined.length);
    brief.scrollTop = brief.scrollHeight;
    void flushGameDraft(selectedGame);
  };

  function excerptButton(row, note, path) {
    const button = element("button", "button secondary game-excerpt-button", uiCopy("В ТЗ", "To brief"));
    button.type = "button";
    button.title = uiCopy("Добавить в ТЗ", "Add to brief");
    button.setAttribute("aria-label", button.title);
    button.onclick = async () => {
      if (excerpt.open || fields.disabled || button.disabled) return;
      const source = {request: ++excerptRequest, game: selectedGame, epoch: workspaceEpoch,
        draft: activeDraft, original: brief.value, row};
      if (!excerptCurrent(source)) return;
      let text = note;
      if (path) {
        button.setAttribute("aria-busy", "true");
        button.disabled = true;
        try {
          const result = await invoke("game_dev_material", source.game, path.slice(0, -1), "preview", path.at(-1));
          text = result.text;
        } catch {
          if (excerptCurrent(source)) notify(uiCopy("Выберите непустой TXT или MD в UTF-8 размером до 64 КБ.",
            "Choose a non-empty UTF-8 TXT or MD file up to 64 KB."));
          return;
        } finally {
          button.removeAttribute("aria-busy");
          button.disabled = noteDrafts.has(selectedGame);
        }
      }
      if (!excerptCurrent(source) || fields.disabled || document.querySelector("dialog[open]")
          || typeof text !== "string" || !text.trim()) return;
      excerptSource = source;
      excerptText.value = text;
      updateExcerpt();
      excerpt.showModal();
    };
    return button;
  }

  function renderGameNotes() {
    const list = byId("notes-list");
    const key = JSON.stringify([selectedGame, gameNotes]);
    if (list.dataset.entries === key) return;
    list.dataset.entries = key;
    byId("notes-empty").hidden = Boolean(gameNotes.length);
    const expanded = new Set(list.dataset.game === selectedGame
      ? [...list.children].filter(row => row.firstElementChild.open).map(row => row.dataset.noteId) : []);
    list.dataset.game = selectedGame;
    list.replaceChildren(...gameNotes.map(note => {
      const row = specNoteRow(note.text, () => editGameNote(note),
        () => changeGameNote("remove", note.id, null));
      row.querySelector(".spec-note-actions").prepend(excerptButton(row, note.text));
      row.dataset.noteId = note.id;
      row.firstElementChild.open = expanded.has(note.id);
      return row;
    }));
  }

  function changeGameNote(action, id, value) {
    if (!selectedGame || operation || workspaceRead || pending) return;
    const game = selectedGame;
    const epoch = workspaceEpoch;
    const draft = noteDrafts.get(game);
    void perform("note", async () => {
      if (!await flushGameDraft(game) || epoch !== workspaceEpoch) throw backendFailure("io_error");
      const result = await invoke("game_dev_note", game, action, id, value);
      if (epoch !== workspaceEpoch) return;
      if (draft && noteDrafts.get(game) === draft && (action !== "remove" || draft.id === id)) {
        noteDrafts.delete(game);
        queueGameDraft({note: null}, game);
      }
      if (selectedGame !== game) return;
      gameNotes = result.notes || [];
      renderGameNotes();
      paintNoteComposer();
    });
  }

  byId("note-open").onclick = () => editGameNote(null);
  byId("note-text").oninput = ({target}) => {
    const draft = noteDrafts.get(selectedGame);
    if (draft) {
      draft.text = target.value;
      queueGameDraft({note: {...draft}});
    }
    syncControls();
  };
  byId("note-cancel").onclick = () => {
    const previousId = noteDrafts.get(selectedGame)?.id;
    noteDrafts.delete(selectedGame);
    queueGameDraft({note: null});
    paintNoteComposer();
    syncControls();
    const previousRow = [...byId("notes-list").children].find(row => row.dataset.noteId === previousId);
    (previousRow?.querySelector(".spec-row-action") || byId("note-open")).focus();
  };
  byId("note-save").onclick = () => {
    const draft = noteDrafts.get(selectedGame);
    if (draft?.text.trim()) changeGameNote(draft.id ? "edit" : "add", draft.key, draft.text.trim());
  };

  function showMaterials(animateNew = false) {
    const list = byId("material-list");
    // Previously imported nested paths remain intact and visible.
    const files = materialRows.filter(item => !item.directory);
    const key = JSON.stringify([selectedGame, files]);
    if (list.dataset.entries === key) return;
    list.dataset.entries = key;
    byId("material-empty").hidden = Boolean(files.length);
    const existing = list.dataset.game === selectedGame
      ? new Map([...list.children].map(row => [row.dataset.path, row])) : new Map();
    if (list.dataset.game !== selectedGame) list.replaceChildren();
    list.dataset.game = selectedGame;
    const rows = files.map(item => {
      const path = JSON.stringify(item.path);
      if (existing.has(path)) {
        const row = existing.get(path);
        existing.delete(path);
        return row;
      }
      const row = specAttachmentRow(item.path.join(" / "), () => changeMaterial("remove", item.path));
      if (/\.(txt|md)$/i.test(item.path.at(-1))) {
        const actions = element("div", "spec-note-actions");
        actions.append(excerptButton(row, null, item.path), row.querySelector(".spec-attachment-remove"));
        row.append(actions);
      }
      row.dataset.path = path;
      if (animateNew) {
        row.classList.add("attachment-enter");
        row.addEventListener("animationend", () => row.classList.remove("attachment-enter"), {once: true});
      }
      return row;
    });
    for (const row of existing.values()) row.remove();
    rows.forEach((row, index) => {
      if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null);
    });
  }

  const editorWarning = () => uiCopy(
    "Редактор может выполнить код проекта. Вы доверяете файлам этой версии и хотите её открыть?",
    "The editor may run project code. Open this revision only if you trust its files.");
  let repairTicket = null;
  function showScriptCheck(report) {
    const hint = byId("script-report");
    repairTicket = report?.ticket || null;
    byId("repair").hidden = !repairTicket;
    hint.hidden = !report;
    if (!report) {
      hint.textContent = "";
    } else if (report.status === "passed") {
      hint.textContent = uiCopy("Код прошёл проверку компилятора. Игровой процесс не проверялся.",
        "Compiler check passed. Gameplay was not tested.") + " (" + report.checked + "/" + report.total + ")";
      if (report.warnings?.length) {
        const advice = {
          BrickColorType: uiCopy("Для Color3 используйте Color вместо BrickColor.", "Use Color for a Color3 value, not BrickColor."),
          ServerLocalPlayer: uiCopy("LocalPlayer недоступен на сервере.", "LocalPlayer is unavailable on the server."),
          InvalidBaseplate: uiCopy("Создайте основание как Part.", "Create the baseplate as a Part."),
          MissingWorldObject: uiCopy("Ожидание объекта в пустом мире может не завершиться.", "Waiting for an object in the empty world may never finish."),
          MissingSharedObject: uiCopy("Проверьте создание объекта в ReplicatedStorage.", "Check that the object is created in ReplicatedStorage.")
        };
        hint.textContent += " " + uiCopy("Проверьте в Studio Play", "Check in Studio Play") + " · " +
          report.warnings.map(item => item.replace(/: (\w+)$/, (match, kind) =>
            Object.hasOwn(advice, kind) ? " — " + advice[kind] : match)).join(" · ");
      }
    } else if (report.status === "failed") {
      hint.textContent = uiCopy("Ошибка компиляции", "Compiler error") + " · " + report.issues.join(" · ");
    } else {
      hint.textContent = uiCopy("Проверка не завершена. Проверьте редактор, компилятор и доступ к диску.",
        "Check incomplete. Check your editor, compiler and disk access.");
    }
  }

  byId("script-check").onclick = async () => {
    const epochAtClick = workspaceEpoch;
    const pick = selectedVersion();
    if (!pick || !await confirmAction(chosenEngine() === "roblox-studio" ? uiCopy(
      "Выберите доверенный официальный luau-compile.exe. Он проверит скрипты снимка без ручных правок во временной папке. Компилятор работает с вашими правами. Play и Output проверяются отдельно в Studio.",
      "Choose a trusted official luau-compile.exe. It checks saved scripts without local edits in a temporary folder, with your permissions. Verify Play and Output separately in Studio.") : chosenEngine() !== "godot4" ? uiCopy(
      "Проверить сохранённый код без ручных правок? Сборка во временной папке может выполнять код с вашими правами. Продолжайте только для доверенного кода. Проверка может занять до 10 минут.",
      "Compile the saved snapshot without local edits? This can execute code with your permissions in a temporary directory. Continue only for trusted code. This may take up to 10 minutes.") : uiCopy(
      "Запустить Godot для проверки скриптов сохранённого снимка? Проверяется временная копия без ручных правок. Это не песочница. Продолжайте только для доверенного кода.",
      "Run Godot on a temporary copy of the saved scripts without local edits? This is not a sandbox. Only continue for trusted code.")) || operation || pending || !visibleWorkspace() || epochAtClick !== workspaceEpoch
        || selectedGame !== pick.game_id || selectedVersion()?.revision_id !== pick.revision_id) return;
    void perform("script-check", async () => {
      showScriptCheck(null);
      const report = await invoke("game_dev_check_scripts", pick.game_id, pick.revision_id);
      if (report.cancelled) { showStatus(""); return; }
      if (pick.game_id === selectedGame && pick.revision_id === selectedVersion()?.revision_id) {
        showScriptCheck(report);
        showStatus("");
      }
    }, uiCopy("Проверяем код…", "Checking code…"));
  };

  byId("repair").onclick = async () => {
    const epochAtClick = workspaceEpoch;
    const pick = selectedVersion();
    const ticket = repairTicket;
    if (!ticket || !pick || !await confirmAction(chosenEngine() === "roblox-studio" ? uiCopy(
      "Передать ведущей модели снимок кода и номера строк ошибок? Одна попытка, до 4 096 токенов ответа. Возможна плата за запрос. Выбранный компилятор Luau повторно проверит код без запуска Studio.",
      "Send the code snapshot and error locations to the lead? One attempt, up to 4,096 output tokens. Charges may apply. The selected Luau compiler will recheck the code without launching Studio.") : chosenEngine() !== "godot4" ? uiCopy(
      "Передать ведущей модели снимок кода и номера ошибок? Одна попытка, до 4 096 токенов ответа. Запрос может быть платным. Проверьте исправленную версию отдельно.",
      "Send the code snapshot and error locations to the lead? One attempt, up to 4,096 output tokens. Charges may apply. Check the new version separately.") : uiCopy(
      "Разрешить одну попытку исправления? Ведущая модель получит снимок кода и номера строк ошибок. Ответ до 4 096 токенов. Возможна плата за запрос. Godot проверит новую версию в отдельной папке без песочницы.",
      "Allow one repair attempt? The lead model receives the code snapshot and error locations. Up to 4,096 output tokens. Charges may apply. Godot will check the new version in a temporary directory without a sandbox.")) || operation || pending || !visibleWorkspace() || epochAtClick !== workspaceEpoch
        || selectedGame !== pick.game_id || selectedVersion()?.revision_id !== pick.revision_id) return;
    void perform("repair", async () => {
      showScriptCheck(null);
      const epoch = workspaceEpoch;
      try {
        const response = await invoke("game_dev_repair_scripts", pick.game_id, pick.revision_id, ticket);
        pending = {game_id: pick.game_id, engine: pick.engine || "godot4", preset_id: response.preset_id};
        updateDesign(response);
      } catch (error) {
        if (epoch === workspaceEpoch) {
          const info = await invoke("game_dev_bootstrap", true).catch(() => null);
          if (epoch === workspaceEpoch && info?.pending) pending = info.pending;
        }
        throw error;
      }
    }, uiCopy("Исправляем скрипты…", "Repairing scripts…"));
  };

  const editReview = byId("edit-review");
  const editList = byId("edit-list");

  async function reviewEdits(source) {
    const preview = await readBeforeDeadline("game_dev_source_changes", 15000, source.game_id, source.revision_id);
    const files = Object.entries(preview.changes);
    const selection = {digest: preview.digest, names: []};
    if (!files.length && !preview.skipped.length) return selection;
    if (selectedGame !== source.game_id || source.revision_id !== selectedVersion()?.revision_id
        || !visibleWorkspace() || workspaceLocked()) return null;
    editList.replaceChildren();
    const skipped = byId("edit-skipped");
    skipped.hidden = !preview.skipped.length;
    skipped.textContent = skipped.hidden ? "" : uiCopy("Не удалось прочитать. Останется исходный код — ",
      "Could not read. Keeping the original code for ") + preview.skipped.join(", ");
    const submit = byId("edit-submit");
    const refresh = () => {
      selection.names = [...editList.querySelectorAll("input:checked")].map(item => item.value);
      submit.textContent = selection.names.length
        ? uiCopy("Передать выбранные и собрать", "Share selected and build") + " (" + selection.names.length + ")"
        : uiCopy("Собрать без правок", "Build without edits");
    };
    for (const [name, change] of files) {
      const row = element("details", "stack");
      const action = change.before === null ? uiCopy("Добавить", "Add")
        : change.after === null ? uiCopy("Удалить", "Delete") : "";
      const summary = element("summary", "", action ? action + " · " + name : name);
      summary.setAttribute("data-user-content", "");
      row.append(summary);
      for (const [title, code] of [[uiCopy("Было", "Original"), change.before], [uiCopy("Сейчас", "Local"), change.after]]) {
        if (code === null) continue;
        const pre = element("pre", "", code);
        pre.setAttribute("data-user-content", "");
        pre.tabIndex = 0;
        row.append(element("b", "", title), pre);
      }
      if (preview.comparison) {
        const other = preview.comparison.files[name];
        const conflict = other !== change.before && other !== change.after;
        const heading = uiCopy("Последний снимок", "Latest snapshot") + " · " + preview.comparison.revision;
        const pre = element("pre", "", other ?? uiCopy("Файла нет", "File absent"));
        pre.setAttribute("data-user-content", "");
        pre.tabIndex = 0;
        row.append(element("b", "", heading), pre);
        if (conflict) {
          summary.textContent += uiCopy(" · Конфликт", " · Conflict");
          row.append(element("small", "hint", uiCopy(
            "Локальный файл и последний снимок расходятся. Сборка продолжит выбранную версию без автоматического слияния.",
            "The local file and latest snapshot differ. The build continues from the selected revision without auto-merge.")));
        }
      }
      const choose = element("label", "spec-buttons");
      const box = document.createElement("input");
      box.type = "checkbox";
      box.value = name;
      box.onchange = refresh;
      choose.append(box, document.createTextNode(change.after === null
        ? uiCopy("Исключить из новой версии", "Remove from next revision")
        : uiCopy("Передать файл команде", "Share file with team")));
      row.append(choose);
      editList.append(row);
    }
    refresh();
    editReview.returnValue = "";
    editReview.showModal();
    return new Promise(resolve => editReview.addEventListener("close", () => {
      editList.replaceChildren();
      skipped.textContent = "";
      resolve(editReview.returnValue === "build" ? selection : null);
    }, {once: true}));
  }

  const sourcePanel = byId("source");
  const sourceFile = byId("source-file");
  const sourceText = byId("source-text");
  let sourceRead = 0;

  function resetSource() {
    sourceRead++;
    sourcePanel.open = false;
    sourceFile.replaceChildren();
    sourceFile.onchange = null;
    sourceText.textContent = "";
  }

  sourcePanel.ontoggle = async () => {
    const pick = selectedVersion();
    if (!sourcePanel.open || pick?.kind !== "source") return resetSource();
    const request = ++sourceRead;
    const current = () => request === sourceRead && visibleWorkspace() && sourcePanel.open
      && selectedGame === pick.game_id && selectedVersion()?.revision_id === pick.revision_id;
    sourceText.textContent = "…";
    try {
      const result = await invoke("game_dev_source_preview", pick.game_id, pick.revision_id);
      if (!current()) return;
      const names = Object.keys(result.files).sort();
      sourceFile.replaceChildren(...names.map(name => new Option(name, name)));
      sourceFile.onchange = () => { sourceText.textContent = result.files[sourceFile.value]; };
      sourceFile.onchange();
    } catch {
      if (current()) sourceText.textContent = uiCopy("Не удалось прочитать исходники.", "Could not read the source files.");
    }
  };

  function showSelection() {
    const pick = selectedVersion();
    const profile = engines[chosenEngine()] || engines.godot4;
    const meta = workspaceData?.game_id === selectedGame && workspaceData || newestGames().get(selectedGame);
    const roblox = chosenEngine() === "roblox-studio";
    if (editing) {
      workTitle.textContent = meta?.title || LoomisI18n.translate("Рабочее окно игры");
      byId("work-dimension").textContent = gameDimension(meta);
      byId("work-dimension").hidden = false;
      const folder = byId("work-folder");
      const path = meta?.folder_path || "";
      folder.hidden = !path;
      folder.title = path;
      folder.querySelector("span").textContent = path;
    }
    brief.placeholder = LoomisI18n.translate(pick ? "Опишите правки для выбранной версии." : "Опишите свою идею. Жанр указывать не нужно.");
    setText(byId("editor-help"), profile.setup || "");
    byId("godot-profile").hidden = roblox || Boolean(profile.native);
    byId("studio-profile").hidden = !roblox;
    const key = pick ? pick.game_id + ":" + pick.revision_id : selectedGame + ":draft";
    if (activeDraft !== key) {
      if (activeDraft) {
        drafts.set(activeDraft, brief.value);
        draftTeams.set(activeDraft, modelIds());
      }
      brief.value = drafts.get(key) ?? (workspaceData?.game_id === selectedGame ? workspaceData.brief : "") ?? "";
      const ids = draftTeams.get(key) || (workspaceData?.game_id === selectedGame && workspaceData.model_ids)
        || (pick?.team ? [pick.team.preset_id, ...pick.team.reviewer_ids] : []);
      applyTeam(ids);
      activeDraft = key;
      const path = byId("roblox-path");
      path.textContent = "";
      path.hidden = true;
    }
    setText(byId("request-label"), pick ? "Что изменить в этой игре?" : "Текст ТЗ");
    setText(byId("build"), pick ? "Собрать новую версию" : "Собрать игру");
    sourcePanel.hidden = pick?.kind !== "source";
    if (sourcePanel.dataset.revision !== key) {
      resetSource();
      sourcePanel.dataset.revision = key;
      byId("extended-output").checked = false;
      showScriptCheck(null);
    }
    byId("result-name").textContent = pick?.title || "";
    byId("result-path").textContent = pick?.project_path || "";
    setText(byId("playtest"), pick?.kind === "source"
      ? "Код не запускался. Если редактор сообщит об ошибке, добавьте её текст в ТЗ для следующей версии."
      : "Игровой прогон не выполнен.");
    showMaterials();
    renderGameNotes();
    paintDraftStatus();
    syncControls();
  }

  function applyCatalog(snapshot, keepHistory = false) {
    catalogTruncated = snapshot.truncated === true;
    heldResults = Array.isArray(snapshot.held_results) ? snapshot.held_results : [];
    if (Array.isArray(snapshot.workspaces)) {
      gameWorkspaces = snapshot.workspaces.filter(item => typeof item?.game_id === "string"
        && typeof item.title === "string" && Object.hasOwn(engines, item.engine));
    }
    const items = snapshot.revisions || [];
    const selected = keepHistory && selectedGame
      ? revisions.filter(item => item.game_id === selectedGame
        && !items.some(candidate => candidate.game_id === item.game_id && candidate.revision_id === item.revision_id))
      : [];
    activeSaveIds.clear();
    for (const item of items.filter(isRevision).sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")))) {
      if (!activeSaveIds.has(item.game_id)) activeSaveIds.set(item.game_id, item.revision_id);
    }
    setRevisions([...items, ...selected]);
  }

  async function loadSelectedHistory() {
    if (!selectedVersion() || pending || !visibleWorkspace()
        || typeof window.pywebview?.api?.game_dev_history !== "function") return;
    const selected = selectedGame;
    const epoch = workspaceEpoch;
    const view = dialogGeneration;
    const request = {};
    historyChecking = request;
    const current = () => historyChecking === request && epoch === workspaceEpoch
      && view === dialogGeneration && visibleWorkspace() && selectedGame === selected && !pending;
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
      if (result.active_revision_id) activeSaveIds.set(selected, result.active_revision_id);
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

  function toolSessionCurrent(session) {
    return workspaceTools === session && session.game === selectedGame
      && session.epoch === workspaceEpoch && session.selection === dialogGeneration
      && session.modal === modalRevision && !workspaceLocked() && !byId(session.kind + "-modal").inert;
  }

  byId("stats-button").onclick = async () => {
    if (!selectedGame || !visibleWorkspace() || workspaceLocked()) return;
    const game = selectedGame;
    const view = dialogGeneration;
    const epoch = workspaceEpoch;
    const body = openStatsModal();
    const modal = modalRevision;
    const current = () => game === selectedGame && view === dialogGeneration
      && epoch === workspaceEpoch && modal === modalRevision && !workspaceLocked();
    try {
      const stats = await readBeforeDeadline("game_dev_stats", PROFILE_READ_MS, game);
      if (!current()) return;
      const ids = localTeamIds();
      const names = new Map(modelCatalog.map(item => [item.id, item.name]));
      if (ids.some(id => !names.has(id))) {
        // The game can be opened before the model catalog has arrived.
        // Look up labels only, not a provider availability or billable check.
        try {
          const result = await readBeforeDeadline("game_dev_models", MODEL_READ_MS);
          for (const item of result.models || []) names.set(item.id, item.name);
        } catch { /* The shared renderer falls back to the model's id. */ }
      }
      if (!current()) return;
      const combined = new Map((stats.agents || []).map(agent => [agent.agent_id, agent]));
      const tokensIncomplete = stats.usage_unknown || stats.agents_truncated
        || [...combined.values()].some(agent => agent.tokens_unknown);
      for (const id of ids) {
        const name = names.get(id);
        const existing = combined.get(id);
        if (existing) {
          if (name) combined.set(id, {...existing, name});
        } else {
          combined.set(id, {agent_id: id, name, tokens: tokensIncomplete ? null : 0,
            contribution_percent: stats.attribution_incomplete || stats.agents_truncated ? null : 0});
        }
      }
      renderActiveWorkspaceStats(body, {...stats,
        agents: [...combined.values()].sort((a, b) => a.agent_id - b.agent_id)});
    } catch (error) {
      if (current()) setText(body, messages[error.gameDevCode] || messages.unknown);
    }
  };

  function paintWorkspaceTools() {
    const session = workspaceTools;
    if (!session || !toolSessionCurrent(session)) return;
    const {kind, history, error} = session;
    const blocked = Boolean(operation || pending || workspaceRead || profileBusy || teamChanging || session.confirming);
    if (kind === "cycle") {
      const presentation = {
        brief: ["Шаг 1 из 4", "Подготовьте ТЗ", "Опишите задачу и добавьте материалы. Затем можно перейти к плану."],
        plan: ["Шаг 2 из 4", "Обсуждение плана", "Попросите команду составить план, уточните его и утвердите перед разработкой."],
        develop: ["Шаг 3 из 4", "Разработка игры", "Соберите новую версию или вернитесь к последнему сохранению."],
        final: ["Шаг 4 из 4", "Финал", "Откройте сохранённую сборку в редакторе для проверки игры."],
      }[stage];
      setText(byId("cycle-stage"), presentation[0]);
      setText(byId("cycle-stage-title"), presentation[1]);
      setText(byId("cycle-description"), presentation[2]);
      const next = stage === "plan" ? (approvedGamePlan() ? "develop" : "plan") : "brief";
      const nextButton = byId("cycle-next");
      setText(nextButton, {brief: "Перейти к ТЗ", develop: "К разработке", plan: "К обсуждению плана"}[next]);
      nextButton.disabled = next === "develop" && blocked;
      nextButton.onclick = () => {
        showModal();
        goStage(next);
        if (next === "brief") brief.scrollIntoView({block: "nearest"});
      };
      const preflight = byId("cycle-preflight");
      const engine = chosenEngine();
      const tool = engines[engine]?.name || "";
      const canChooseEditor = Boolean(windowsEditors || engine === "godot4");
      const editorKey = JSON.stringify([engine, tool, canChooseEditor, session.editorFound,
        session.editorError, session.editorMessage, session.checking, blocked]);
      if (preflight.dataset.state !== editorKey) {
        preflight.dataset.state = editorKey;
        const installed = session.editorFound === true;
        renderPreflight(preflight, {
          pending: session.checking,
          error: session.editorError,
          tools: typeof session.editorFound === "boolean" ? [{tool, installed,
            status: installed ? "Найден" : "Не найден"}] : undefined,
        }, {pickerFor: () => canChooseEditor, pickerDisabled: blocked, pickTool: () => void pickWorkspaceEditor(session)});
        preflight.querySelector(".editor-help")?.remove();
        if (session.editorFound === false && !session.checking) {
          const get = componentButton(uiCopy("Получить редактор", "Get editor"),
            () => componentHelp([engine], () => toolSessionCurrent(session), () => recheckWorkspaceEditor(session)));
          get.classList.add("editor-help");
          preflight.append(get);
        }
        if (session.editorMessage) setInlineFeedback(preflight.querySelector("[role=status]"), session.editorMessage);
      }
      byId("cycle-recheck").disabled = session.checking || Boolean(operation);
      byId("cycle-development").hidden = stage !== "develop";
      if (stage !== "develop") return;
      const latest = history?.revisions[0];
      const active = history?.active_revision_id || latest?.revision_id;
      const rollback = byId("cycle-rollback");
      rollback.disabled = blocked || !latest || latest.revision_id === active && latest.revision_id === version.value;
      rollback.onclick = () => void restoreSave(session, latest);
      setText(byId("cycle-state"), error || (!history ? "Загрузка сохранений…"
        : !latest ? "Сохранений пока нет."
        : rollback.disabled && !blocked ? "Последнее сохранение уже активно." : ""));
    } else if (kind === "saves") {
      const label = byId("saves-state");
      setText(label, error || (!history ? "Загрузка сохранений…" : !history.revisions.length ? "Сохранений пока нет."
        : history.stats?.truncated ? "Показан не весь список сохранений." : ""));
      const list = byId("saves-list");
      const key = JSON.stringify([history?.active_revision_id, history?.revisions.map(item => item.revision_id), blocked]);
      if (list.dataset.render === key) return;
      const previous = list.contains(document.activeElement) ? document.activeElement.dataset.revisionId : "";
      list.dataset.render = key;
      list.replaceChildren(...(history?.revisions || []).map(item => {
        const active = item.revision_id === (history.active_revision_id || history.revisions[0]?.revision_id);
        const row = element("li", "spec-attachment-row");
        const label = element("span", "spec-attachment-name", archiveLabel(item));
        label.dataset.userContent = "";
        const button = element("button", "button secondary", LoomisI18n.translate(active ? "Активное" : "Восстановить"));
        button.type = "button";
        button.dataset.revisionId = item.revision_id;
        button.disabled = blocked || active;
        button.onclick = () => void restoreSave(session, item);
        row.append(label, button);
        return row;
      }));
      if (previous) [...list.querySelectorAll("button")].find(button => button.dataset.revisionId === previous)?.focus();
    }
  }

  async function loadToolHistory(session) {
    try {
      const result = await readBeforeDeadline("game_dev_history", PROFILE_READ_MS, session.game);
      if (!toolSessionCurrent(session)) return;
      session.history = {...result, revisions: (result.revisions || [])
        .filter(item => isRevision(item) && item.game_id === session.game)
        .sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")))};
    } catch (error) {
      if (toolSessionCurrent(session)) session.error = messages[error.gameDevCode] || "Не удалось загрузить сохранения.";
    }
    if (toolSessionCurrent(session)) paintWorkspaceTools();
  }

  async function recheckWorkspaceEditor(session) {
    if (!toolSessionCurrent(session) || session.checking) return;
    session.checking = true;
    session.editorError = false;
    session.editorMessage = "";
    paintWorkspaceTools();
    try {
      const engine = chosenEngine();
      const result = await readBeforeDeadline("game_dev_editor_environment", PROFILE_READ_MS, engine);
      if (!toolSessionCurrent(session)) return;
      session.editorFound = result.found === true;
      if (session.editorFound && activeGamePlan()?.missing?.includes(engine)) void readGamePlan(activeGamePlan());
      if (result.found && typeof result.editor_path === "string") {
        if (engine === "godot4") { godotPath = result.editor_path; showGodot(); }
        if (engine === "roblox-studio") { studioPath = result.editor_path; showStudio(); }
      }
    } catch {
      if (toolSessionCurrent(session)) session.editorError = true;
    } finally {
      session.checking = false;
      if (toolSessionCurrent(session)) paintWorkspaceTools();
    }
  }

  async function pickWorkspaceEditor(session) {
    if (!toolSessionCurrent(session) || operation) return;
    const engine = chosenEngine();
    await perform("select-editor", async () => {
      try {
        await invoke(engine === "godot4" ? "game_dev_select_godot"
          : engine === "roblox-studio" ? "game_dev_select_studio" : "game_dev_select_additional_editor", ...(
          engine === "godot4" || engine === "roblox-studio" ? [] : [engine]));
      } catch (error) {
        if (toolSessionCurrent(session)) {
          session.editorMessage = messages[error.gameDevCode] || messages.unknown;
        }
        return;
      }
      await recheckWorkspaceEditor(session);
    }, "", true);
  }

  async function restoreSave(session, target) {
    if (!target || !toolSessionCurrent(session) || operation || pending || session.confirming) return;
    session.confirming = true;
    try {
      if (!await confirmAction("Переключиться на выбранное сохранение? Другие сборки, ТЗ и материалы останутся на месте.")
          || !toolSessionCurrent(session) || operation || pending) return;
      const game = selectedGame;
      const epoch = workspaceEpoch;
      session.error = "";
      await perform("restore-save", async () => {
        if (!await flushGameDraft(game)) {
          session.error = "Сначала дождитесь сохранения ТЗ.";
          return;
        }
        try {
          const result = await invoke("game_dev_restore_save", game, target.revision_id);
          if (epoch !== workspaceEpoch || game !== selectedGame) return;
          const item = result.revision;
          if (!isRevision(item) || item.game_id !== game) throw backendFailure("missing_revision");
          setRevisions([item, ...revisions.filter(row => row.game_id !== game || row.revision_id !== item.revision_id)]);
          stage = "develop";
          activeSaveIds.set(game, item.revision_id);
          updateGameChoices(game, item.revision_id);
          session.history.active_revision_id = item.revision_id;
          showStatus("Сохранение восстановлено. Другие сборки не изменились.", "success");
        } catch (error) {
          if (epoch === workspaceEpoch && game === selectedGame) {
            session.error = messages[error.gameDevCode] || "Не удалось восстановить сохранение.";
            showStatus(session.error, "error");
          }
        }
      }, "", true);
    } finally {
      session.confirming = false;
      if (toolSessionCurrent(session)) paintWorkspaceTools();
    }
  }

  for (const kind of ["cycle", "saves"]) {
    byId(kind + "-button").onclick = () => {
      if (!selectedGame || !visibleWorkspace() || workspaceLocked()) return;
      showModal(byId(kind + "-modal").id);
      const session = workspaceTools = {kind, game: selectedGame, epoch: workspaceEpoch,
        selection: dialogGeneration, modal: modalRevision};
      byId("saves-list").dataset.render = "";
      paintWorkspaceTools();
      if (kind !== "cycle" || stage === "develop") void loadToolHistory(session);
      if (kind === "cycle") {
        byId("cycle-recheck").onclick = () => void recheckWorkspaceEditor(session);
        void recheckWorkspaceEditor(session);
      }
    };
  }

  async function refreshModelChoices() {
    if (!isReady || workspaceLocked() || modelRead) return;
    const request = {};
    const epoch = workspaceEpoch;
    const current = () => modelRead === request && epoch === workspaceEpoch && !workspaceLocked();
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
      model.value = models.some(item => String(item.id) === previous) ? previous : "";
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
    byId("retry-models").focus({preventScroll: true});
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
      const wasWindows = windowsEditors;
      windowsEditors = profile.studio_supported === true;
      if (creating && wasWindows !== windowsEditors) void checkEditor();
      showGodot();
      showStudio();
      defaultLocation = profile.workspace_root || profile.build_root || "";
      renderLocation();
      applyCatalog(profile, visibleWorkspace() && !pending);
      loadedLibrary = true;
      if (pending && (dialog.open || visibleWorkspace())) {
        showForm(engines[pending.engine] ? pending.engine : newEngine,
          newestGames().get(pending.game_id));
      } else {
        updateGameChoices();
      }
      showStatus(profileBusy ? messages.busy : pending ? messages.pending : "");
      void refreshModelChoices();
      if (pending && !profileBusy) {
        brief.value = pending.request || brief.value;
      } else if (visibleWorkspace() && selectedGame && !profileBusy) {
        await loadGameWorkspace();
        await loadSelectedHistory();
      }
    }, "Загружаем игры…");
  }

  const motionAllowed = () => !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  let formEntrance = null;
  let dialogResize = null;
  function cancelEntrance() {
    formEntrance?.cancel();
    dialogResize?.cancel();
  }

  function showPicker(restoreFocus = false) {
    const from = restoreFocus && dialog.open ? dialog.getBoundingClientRect() : null;
    cancelEntrance();
    editing = creating = false;
    checkEpoch += 1;
    byId("dialog").querySelector(".local-games-content").append(status);
    create.hidden = true;
    byId("create-back").hidden = true;
    picker.hidden = false;
    delete byId("title").dataset.userContent;
    workflow.hidden = true;
    dialog.dataset.step = "picker";
    setText(byId("engine-label"), "Новая игра");
    setText(byId("title"), "Выберите движок");
    setText(byId("intro"), "Для каждого движка можно создать игру и сохранить её идею.");
    dialog.scrollTop = 0;
    (restoreFocus && lastEngineButton ? lastEngineButton : byId("title")).focus({preventScroll: true});
    if (from) animateEntrance(picker, -1, from);
  }

  function animateEntrance(surface, direction = 1, from = null) {
    if (!motionAllowed() || typeof surface.animate !== "function") return;
    const timing = {duration: 185, easing: "cubic-bezier(.2,.7,.25,1)"};
    formEntrance?.cancel();
    formEntrance = surface.animate([
      {opacity: 0.25, transform: `translateX(${direction * 8}px)`},
      {opacity: 1, transform: "translateX(0)"},
    ], timing);
    if (from && Math.abs(from.height - dialog.offsetHeight) > 2) {
      dialogResize = dialog.animate([
        {height: `${from.height}px`, overflow: "hidden"},
        {height: `${dialog.offsetHeight}px`, overflow: "hidden"},
      ], timing);
    }
  }

  function showCreation(engineId) {
    const from = dialog.open ? dialog.getBoundingClientRect() : null;
    cancelEntrance();
    creating = true;
    editing = false;
    gameServerIssues = [];
    clearCreationValidation(create);
    picker.hidden = workflow.hidden = true;
    create.hidden = false;
    byId("create-back").hidden = false;
    newEngine = engineId;
    dimension.value = chosenDimension || defaultDimension(engineId);
    dialog.dataset.step = "creation";
    renderLocation();
    void checkEditor(true);
    delete byId("title").dataset.userContent;
    setText(byId("engine-label"), engines[engineId].name);
    setText(byId("title"), "Создать игру");
    setText(byId("create-submit"), "Создать игру");
    setText(byId("intro"), "ТЗ и материалы можно добавить в рабочем окне игры.");
    syncControls();
    nameInput.focus();
    animateEntrance(create, 1, from);
  }

  function activeGamePlan() {
    return gamePlans.get(selectedGame);
  }

  function planMatchesDraft(plan) {
    return Boolean(plan && typeof plan.brief === "string" && Array.isArray(plan.model_ids)
      && (!plan.dimension || plan.dimension === gameDimension(workspaceData || newestGames().get(selectedGame)))
      && (plan.prior_revision ? plan.prior_revision === selectedVersion()?.revision_id
        : (plan.base_request_id || null) === (selectedVersion()?.kind === "source" ? selectedVersion().request_id : null))
      && plan.brief.trim() === brief.value.trim()
      && JSON.stringify(plan.model_ids) === JSON.stringify(modelIds()));
  }

  function pendingPlanFeedback(plan) {
    const draft = feedbackDrafts.get(selectedGame);
    return plan?.request_id && draft?.request_id === plan.request_id ? draft.text : "";
  }

  function approvedGamePlan() {
    const session = activeGamePlan();
    const plan = session?.plan;
    return session && !session.busy && !session.sent && plan?.state === "approved" && plan.digest
      && planMatchesDraft(plan) && !pendingPlanFeedback(plan).trim() ? plan : null;
  }

  const gamePlanStates = {
    running: "Команда готовит план. Можно закрыть это окно и вернуться позже.",
    ready: "Проверьте план. Его можно уточнить или утвердить.",
    approved: "План утверждён.",
    invalid_plan: "Ответ команды не удалось превратить в план. Можно запросить новый.",
    not_sent: "Запрос к модели не был отправлен. Можно попробовать ещё раз.",
    channel_unavailable: "У провайдера нет доступного канала для этой модели. Попробуйте позже или выберите другую модель.",
    rejected: "Провайдер отклонил запрос. Проверьте настройки моделей.",
    outcome_unknown: "Ответ команды не подтверждён. Loomis не отправил запрос повторно.",
  };

  function planTokenCurrent(session) {
    return selectedGame === session.game && workspaceEpoch === session.epoch
      && gamePlans.get(session.game) === session && !workspaceLocked();
  }

  function scheduleGamePlanRead(session) {
    clearTimeout(planWatch);
    if (!planTokenCurrent(session) || !visibleWorkspace() || document.hidden
      || session.busy || (!session.readFailures && (session.error || session.plan?.state !== "running"))) return;
    const delay = Math.min(30000, 2200 * 2 ** Math.min(session.readFailures || 0, 4));
    planWatch = setTimeout(() => { if (visibleWorkspace()) void readGamePlan(session); }, delay);
  }

  function applyGamePlan(session, result) {
    if (!planTokenCurrent(session)) return;
    session.plan = result.plan || null;
    session.missing = result.missing_components || [];
    if (session.intent?.digest !== session.plan?.digest) session.intent = null;
    renderLibrary();
    if (session.sent && session.sent.request_id === session.plan?.request_id) {
      if (session.sent.parent_request_id && session.sent.parent_request_id === feedbackDrafts.get(session.game)?.request_id) {
        feedbackDrafts.delete(session.game);
        queueGameDraft({feedback: null}, session.game);
      }
      session.sent = null;
    }
    if (session.plan?.text) session.lastProposal = session.plan;
    session.error = "";
    session.readFailures = 0;
    session.loaded = true;
  }

  async function readGamePlan(session) {
    if (!planTokenCurrent(session) || session.busy || session.reading) return;
    session.reading = true;
    syncControls();
    try {
      applyGamePlan(session, await readBeforeDeadline("game_dev_plan_get", PROFILE_READ_MS, session.game));
      if (planTokenCurrent(session)) session.checked = Boolean(session.sent);
    } catch (error) {
      if (!planTokenCurrent(session)) return;
      const transient = ["connection", "read_timeout", "busy"].includes(error.gameDevCode);
      session.readFailures = transient ? (session.readFailures || 0) + 1 : 0;
      session.error = transient ? uiCopy("Связь прервалась. Loomis проверит план автоматически.",
        "Connection interrupted. Loomis will check the plan automatically.")
        : "Не удалось проверить план. Попробуйте проверить ответ.";
    } finally {
      session.reading = false;
      if (planTokenCurrent(session)) {
        syncControls();
        scheduleGamePlanRead(session);
      }
    }
  }

  function openGamePlan() {
    if (!selectedGame) return;
    const session = activeGamePlan() || {game: selectedGame, epoch: workspaceEpoch};
    session.intent = null;
    gamePlans.set(session.game, session);
    void readGamePlan(session);
  }

  function resumePlanChecks() {
    const session = activeGamePlan();
    if (!document.hidden && visibleWorkspace() && (session?.plan?.state === "running" || session?.readFailures)) {
      void readGamePlan(session);
    }
  }
  document.addEventListener("visibilitychange", resumePlanChecks);
  window.addEventListener("online", resumePlanChecks);

  function renderModelIssues(node, result) {
    const issues = Array.isArray(result?.issues) ? result.issues : [];
    node.hidden = !issues.length;
    node.replaceChildren();
    if (!issues.length) return;
    for (const issue of issues) {
      const model = modelCatalog.find(item => item.id === issue.id);
      const role = issue.lead ? uiCopy("Ведущая", "Lead") : uiCopy("Советник", "Advisor");
      const name = model?.name || "#" + issue.id;
      node.append(element("div", "", role + " · " + name + " — " + t(issue.error)));
    }
    if (issues.some(issue => !issue.lead) && !issues.some(issue => issue.lead)) {
      if (["ready", "approved"].includes(result.state)) {
        node.append(element("div", "", uiCopy("Ведущая справилась без этих рекомендаций.",
          "The lead completed the task without these suggestions.")));
      } else if (result.state === "running") {
        node.append(element("div", "", uiCopy("Работа продолжается без этих рекомендаций.",
          "Work continues without these suggestions.")));
      }
    }
    if (result.usage_unknown) node.append(element("div", "", t("Часть расхода не подтверждена.")));
  }

  function renderGamePlan() {
    if (stage !== "plan") return;
    const session = activeGamePlan();
    const plan = session?.plan;
    const matching = planMatchesDraft(plan);
    const approved = approvedGamePlan();
    const completed = !!plan?.text && matching && ["ready", "approved"].includes(plan.state);
    const value = completed ? pendingPlanFeedback(plan) : "";
    const hasFeedback = Boolean(value.trim());
    const shownPlan = plan?.text ? plan : session?.lastProposal;
    const working = session?.busy || plan?.state === "running";
    const ready = isReady && modelsReady && !!model.value && !!brief.value.trim();
    const canMutate = session?.loaded && ready && !pending && !workspaceRead && !operation
      && !profileBusy && !teamChanging && !working && !session.reading;
    const retry = !!session?.sent || (matching && plan && !["running", "ready", "approved"].includes(plan.state));
    byId("plan-text").textContent = brief.value;
    const explanation = session?.error || (!session?.loaded ? "Загрузка плана…"
      : session.sent ? "Отправка плана не подтверждена. Проверьте ответ перед повтором."
      : plan?.state === "running" ? gamePlanStates.running
      : draftWrites.get(selectedGame)?.failed
        ? uiCopy("Черновик не сохранён. Не закрывайте окно, Loomis повторит попытку.",
                 "Draft not saved. Keep the window open while Loomis retries.")
      : hasFeedback ? uiCopy("Нажмите «Уточнить план» или очистите поле, чтобы оставить текущий план.",
                             "Select “Revise plan” or clear the field to keep the current plan.")
      : plan && !matching && (plan.base_request_id || selectedVersion()?.kind === "source")
        ? uiCopy("Для текущей версии, ТЗ и команды нужен новый план.", "Create a new plan for this revision, brief and team.")
      : plan && !matching ? "ТЗ или команда изменились. Для разработки нужен новый утверждённый план."
      : plan?.state === "ready" && plan.question ? "Модель задала вопрос. Можно утвердить план по ТЗ без ответа или уточнить детали."
      : plan ? gamePlanStates[plan.state] : !model.value ? "Подключите модель, чтобы составить план." : "");
    setText(byId("plan-status"), explanation || "");
    renderModelIssues(byId("plan-issues"), matching ? plan : null);
    byId("plan-proposal").hidden = !shownPlan;
    setText(byId("plan-heading"), shownPlan?.question ? "План по ТЗ" : "План работы");
    const question = completed && plan.state === "ready" && plan.question;
    byId("plan-question").hidden = !question;
    byId("plan-question").textContent = question || "";
    byId("plan-proposal-text").textContent = shownPlan?.text || "";
    const rows = Array.isArray(shownPlan?.responses) ? shownPlan.responses.filter(row => typeof row?.text === "string") : [];
    byId("plan-responses").hidden = !rows.length;
    const answers = byId("plan-response-list");
    const key = JSON.stringify(rows);
    if (answers.dataset.rows !== key) {
      answers.dataset.rows = key;
      answers.replaceChildren(...rows.map(row => {
        const item = element("li", "stack");
        const label = modelCatalog.find(model => model.id === row.id)?.name;
        if (label) {
          const caption = element("strong", "", label);
          caption.dataset.userContent = "";
          item.append(caption);
        }
        const body = element("p", "game-plan-brief", row.text);
        body.dataset.userContent = "";
        item.append(body);
        return item;
      }));
    }
    byId("plan-start").hidden = (completed && !session?.sent) || (working && !session?.sent);
    setText(byId("plan-start"), retry ? "Запросить план снова" : "Составить план");
    byId("plan-start").disabled = !canMutate;
    byId("plan-check").hidden = !session?.error && !session?.sent && plan?.state !== "running";
    byId("plan-check").disabled = Boolean(session?.reading || session?.busy);
    byId("plan-revision").hidden = !completed;
    if (byId("plan-feedback").value !== value) byId("plan-feedback").value = value;
    byId("plan-feedback").disabled = !canMutate || Boolean(session?.sent);
    byId("plan-revise").hidden = !completed;
    byId("plan-revise").disabled = !canMutate || Boolean(session?.sent) || !byId("plan-feedback").value.trim();
    byId("plan-approve").hidden = !completed || plan.state !== "ready";
    byId("plan-approve").disabled = !canMutate || hasFeedback || !plan?.digest || Boolean(session?.sent);
    byId("develop").hidden = !approved;
    byId("develop").disabled = !approved || !canMutate;
  }

  function newGamePlanId() {
    return (crypto.randomUUID?.() || Array.from(crypto.getRandomValues(new Uint8Array(16)),
      byte => byte.toString(16).padStart(2, "0")).join(""));
  }

  async function actOnGamePlan(action) {
    const session = activeGamePlan();
    if (!session?.loaded || session.busy || session.reading || session.plan?.state === "running"
      || !selectedGame || !model.value || !brief.value.trim() || pending || operation || teamChanging || workspaceRead) return;
    const previous = session.plan;
    const matching = planMatchesDraft(previous);
    let params = session.sent;
    if (action === "approve" && (!matching || previous.state !== "ready" || !previous.digest
        || params || pendingPlanFeedback(previous).trim())) return;
    const feedback = byId("plan-feedback").value.trim();
    if (action === "revise" && (!matching || !previous?.text || !feedback || params)) return;
    const displaced = params && !planMatchesDraft(params);
    if (action !== "approve" && displaced && !session.checked) {
      session.error = "Сначала проверьте ответ старого запроса. Текущее ТЗ или команда отличаются.";
      syncControls();
      return;
    }
    const game = selectedGame;
    const text = brief.value.trim();
    const ids = modelIds();
    session.busy = true;
    session.error = "";
    syncControls();
    try {
      if (action === "start" && (displaced || !params && previous?.state === "outcome_unknown")) {
        const proceed = await confirmAction("Ответ предыдущего запроса не подтверждён. Новый запрос может повторно списать токены. Отправить?");
        if (!proceed || !planTokenCurrent(session)) return;
        if (displaced) params = null;
      }
      if (!await flushGameDraft(game) || !planTokenCurrent(session)) {
        if (planTokenCurrent(session)) session.error = "Сначала дождитесь сохранения ТЗ.";
        return;
      }
      if (text !== brief.value.trim() || JSON.stringify(ids) !== JSON.stringify(modelIds())) {
        session.error = "ТЗ или команда изменились. Повторите действие с актуальными данными.";
        return;
      }
      if (workspaceData?.game_id !== game || workspaceData.brief !== text
          || JSON.stringify(workspaceData.model_ids) !== JSON.stringify(ids)) {
        await saveGameDraft(game, text, ids);
      }
      if (!planTokenCurrent(session)) return;
      if (text !== brief.value.trim() || JSON.stringify(ids) !== JSON.stringify(modelIds())) {
        session.error = "ТЗ или команда изменились. Повторите действие с актуальными данными.";
        return;
      }
      const result = action === "approve"
        ? await invoke("game_dev_plan_approve", game, previous.request_id, previous.digest)
        : await (async () => {
          const base = selectedVersion();
          params ||= {request_id: newGamePlanId(), brief: text, model_ids: ids,
            ...(base?.kind === "source" ? {prior_revision: base.revision_id} : {})};
          if (action === "revise") Object.assign(params, {parent_request_id: previous.request_id, feedback});
          else if (matching && !params.parent_request_id && previous?.parent_request_id && previous.feedback
              && !["running", "ready", "approved"].includes(previous.state)) {
            Object.assign(params, {parent_request_id: previous.parent_request_id, feedback: previous.feedback});
          }
          session.sent = params;
          session.checked = false;
          return invoke("game_dev_plan_start", game, params);
        })();
      applyGamePlan(session, result);
    } catch (error) {
      if (planTokenCurrent(session)) {
        if (params && error.gameDevCode !== "connection") session.sent = null;
        session.readFailures = error.gameDevCode === "connection" ? 1 : 0;
        session.error = ["plan_conflict", "plan_stale", "plan_required", "source_missing", "result_held", "invalid_input"].includes(error.gameDevCode)
          ? messages[error.gameDevCode] : action === "approve"
            ? "Не удалось подтвердить утверждение плана. Проверьте ответ."
            : "Не удалось подтвердить отправку плана. Проверьте ответ.";
      }
    } finally {
      session.busy = false;
      if (planTokenCurrent(session)) {
        syncControls();
        scheduleGamePlanRead(session);
        renderLibrary();
      }
    }
  }

  function renderStages() {
    const approved = approvedGamePlan();
    const buildView = stage === "develop" || stage === "final";
    const anchors = gamePage.querySelectorAll("[data-game-stage]");
    for (const button of anchors) {
      const target = button.dataset.gameStage;
      const current = target === stage;
      button.parentElement.classList.toggle("active", current);
      if (current) button.setAttribute("aria-current", "step");
      else button.removeAttribute("aria-current");
      button.disabled = Boolean(pending) || operation === "generate"
        || (target === "plan" && (!brief.value.trim() || Boolean(workspaceRead)))
        || (target === "develop" && ((!approved && !selectedVersion()) || Boolean(workspaceRead)))
        || (target === "final" && !selectedVersion());
    }
    byId("spec").hidden = stage !== "brief";
    byId("plan").hidden = stage !== "plan";
    byId("options").hidden = !buildView;
    form.classList.toggle("glass-panel", buildView);
    byId("build-actions").hidden = stage !== "develop";
    byId("workspace-models").hidden = stage === "brief" || stage === "final";
    byId("grid").hidden ||= !buildView;
    renderGamePlan();
  }

  function goStage(next, focus = true) {
    if (next === "plan" && !brief.value.trim()) return;
    if (next === "develop" && !approvedGamePlan() && !selectedVersion()) return;
    if (next === "final" && !selectedVersion()) return;
    const changed = stage !== next;
    if (changed && activeGamePlan()) activeGamePlan().intent = null;
    stage = next;
    if (next === "plan" && !activeGamePlan()?.loaded) openGamePlan();
    syncControls();
    if (changed) {
      workContent.scrollTop = 0;
      playPageTransition("workspace-record-switch", 155, gamePage);
    }
    if (focus) {
      const destination = next === "brief" ? brief : byId({plan: "plan", develop: "workspace-models", final: "result"}[next]);
      if (destination !== brief) destination.tabIndex = -1;
      destination.focus({preventScroll: true});
    }
  }

  gamePage.querySelectorAll("[data-game-stage]").forEach(button => {
    button.onclick = () => {
      if (stage === "brief" && button.dataset.gameStage === "plan") persistBrief("plan");
      else goStage(button.dataset.gameStage);
    };
  });
  byId("review").onclick = () => persistBrief("plan");
  byId("develop").onclick = () => goStage("develop");
  byId("plan-start").onclick = () => void actOnGamePlan("start");
  byId("plan-revise").onclick = () => void actOnGamePlan("revise");
  byId("plan-approve").onclick = () => void actOnGamePlan("approve");
  byId("plan-check").onclick = () => { const session = activeGamePlan(); if (session) void readGamePlan(session); };
  byId("plan-feedback").oninput = ({target}) => {
    const plan = activeGamePlan()?.plan;
    if (!plan?.request_id || !planMatchesDraft(plan)) return;
    const feedback = target.value ? {request_id: plan.request_id, text: target.value} : null;
    if (feedback) feedbackDrafts.set(selectedGame, feedback);
    else feedbackDrafts.delete(selectedGame);
    queueGameDraft({feedback});
    renderStages();
  };
  brief.addEventListener("input", () => {
    queueGameDraft({text: brief.value});
    syncControls();
  });
  brief.addEventListener("blur", () => {
    if (draftWrites.get(selectedGame)?.pending) void flushGameDraft(selectedGame);
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && draftWrites.get(selectedGame)?.pending) void flushGameDraft(selectedGame);
  });
  window.addEventListener("online", () => {
    for (const [game, entry] of draftWrites) if (entry.pending) void flushGameDraft(game);
  });

  function showForm(engineId, item, animate = false) {
    const changing = selectedGame && selectedGame !== item?.game_id;
    const switching = changing && visibleWorkspace();
    if (changing && draftWrites.get(selectedGame)?.pending) void flushGameDraft(selectedGame);
    cancelEntrance();
    creating = false;
    editing = true;
    create.hidden = picker.hidden = true;
    workflow.hidden = false;
    newEngine = engineId;
    if (selectedGame !== (item?.game_id || "")) {
      gameModelMode = "";
      byId("design-issues").hidden = true;
      byId("plan-feedback").value = "";
      workspaceData = null;
      materialRows = [];
      gameNotes = [];
      byId("notes").open = false;
      byId("materials-fold").open = false;
      byId("setup").open = false;
    }
    stage = pending || item?.revision_id ? "develop" : "brief";
    updateGameChoices(item?.game_id || "", item?.revision_id || "");
    paintNoteComposer();
    workContent.prepend(status);
    if (dialog.open) dialog.close();
    showHubPage(false, "game");
    openGamePlan();
    workContent.scrollTop = 0;
    document.getElementById("sidebar").classList.remove("open");
    workTitle.focus({preventScroll: true});
    if (switching) playPageTransition("workspace-record-switch", 155, gamePage);
    else if (animate) animateEntrance(workflow);
  }

  async function loadGameWorkspace() {
    if (!selectedGame || !editing || pending || workspaceData?.game_id === selectedGame) return;
    const game = selectedGame;
    const epoch = workspaceEpoch;
    const view = dialogGeneration;
    const read = {};
    workspaceRead = read;
    syncControls();
    try {
      const result = await readBeforeDeadline("game_dev_workspace", PROFILE_READ_MS, game);
      if (epoch !== workspaceEpoch || view !== dialogGeneration || selectedGame !== game) return;
      workspaceData = {...result.workspace, folder_path: result.folder_path || ""};
      materialRows = result.materials || [];
      gameNotes = result.notes || [];
      const writing = draftWrites.get(game);
      if (!writing?.pending && !writing?.writing) {
        if (result.drafts?.note && !noteDrafts.has(game)) noteDrafts.set(game, result.drafts.note);
        if (result.drafts?.feedback && !feedbackDrafts.has(game)) feedbackDrafts.set(game, result.drafts.feedback);
      }
      paintNoteComposer();
      if (activeDraft && !drafts.has(activeDraft)) brief.value = workspaceData.brief;
      if (!draftTeams.has(activeDraft)) applyTeam(workspaceData.model_ids || []);
      showSelection();
    } catch (error) {
      if (epoch === workspaceEpoch && view === dialogGeneration) showStatus(messages[error.gameDevCode] || messages.unknown, "error");
    } finally {
      if (workspaceRead === read) {
        workspaceRead = null;
        syncControls();
      }
    }
  }

  function gameCreationIssues() {
    const issues = [];
    const name = nameInput.value.trim();
    if (!name || Array.from(name).length > 100 || /[\x00-\x1f]/.test(nameInput.value)) {
      issues.push({target: nameInput, message: messages.workspace_name});
    }
    const modes = byId("creation-models").querySelector(".project-model-tabs");
    if (!hasGameModelChoice()) issues.push({target: modes, focus: modes.querySelector("button:enabled"),
      message: "Выберите модели, пресет или «Добавить в проекте»."});
    if (!editorReady) {
      const pick = byId("environment-pick");
      issues.push({target: byId("editor-check"), focus: !pick.hidden && !pick.disabled ? pick : byId("environment-retry"),
        message: editorChecking ? "Проверяем редактор…" : byId("environment-state").textContent || messages.editor_required});
    }
    for (const issue of gameServerIssues) if (!issues.some(row => row.target === issue.target)) issues.push(issue);
    return issues;
  }

  function showGameCreationFailure(error) {
    const path = byId("location");
    const code = error.gameDevCode;
    gameServerIssues = ({
      workspace_name: [{target: nameInput, message: messages.workspace_name}],
      workspace_exists: [{target: path, focus: byId("location-pick"), message: messages.workspace_exists}],
      workspace_location: [{target: path, focus: byId("location-pick"), message: messages.workspace_location}],
    })[code] || [];
    if (gameServerIssues.length || code === "editor_required") paintCreationValidation(create, gameCreationIssues(), true);
  }

  create.addEventListener("submit", event => {
    event.preventDefault();
    if (!creating || !dialog.open || operation || pending || document.getElementById("project-model-dialog").open) return;
    gameServerIssues = [];
    if (!paintCreationValidation(create, gameCreationIssues(), true)) return;
    if (!isReady || profileBusy || teamChanging || historyChecking) {
      showStatus(profileBusy ? messages.busy : "Игры ещё загружаются. Попробуйте ещё раз.", "working");
      return;
    }
    let requestedIds = [...createIds];
    const selectedGroup = createGroup;
    const openManually = createMode === "manual";
    let recovery;
    let creationEpoch;
    void perform("create", async () => {
      const epoch = workspaceEpoch;
      const view = dialogGeneration;
      creationEpoch = epoch;
      const current = () => epoch === workspaceEpoch && view === dialogGeneration && dialog.open;
      // As in Projects, use the preset's current membership, not the
      // earlier picker snapshot. A deleted preset cannot create a draft.
      if (selectedGroup) {
        try {
          const groups = await api("hub/presets");
          if (!current()) return;
          const selected = groups.find(({id}) => id === selectedGroup.id);
          const ids = selected?.models?.map(({id}) => id) || [];
          if (!ids.length || ids.length > 3 || new Set(ids).size !== ids.length
              || ids.some(id => !Number.isSafeInteger(id) || id < 1 || id > 2 ** 31 - 1)) {
            createIds = [];
            createMode = "";
            createGroup = null;
            paintCreationValidation(create, gameCreationIssues(), true);
            notify(ids.length > 3 ? "В команду игры можно подключить не больше трёх моделей."
              : "Выбранный пресет больше недоступен.");
            return;
          }
          requestedIds = ids;
        } catch (error) {
          if (current()) notify(error.message);
          return;
        }
      }
      if (!current()) return;
      let result;
      try {
        // Create the same recoverable empty draft as Projects first. No
        // paid model check should run for an invalid folder/editor.
        result = await invoke("game_dev_create_workspace", nameInput.value.trim(), newEngine, [], locationChoice?.key ?? null, dimension.value);
      } catch (error) {
        if (error.gameDevCode === "editor_required" && epoch === workspaceEpoch && view === dialogGeneration) {
          editorReady = false;
          setText(byId("environment-state"), messages.editor_required);
          byId("environment-pick").hidden = newEngine !== "godot4" && !windowsEditors;
        }
        if (epoch === workspaceEpoch && view === dialogGeneration && dialog.open) showGameCreationFailure(error);
        throw error;
      }
      if (workspaceEpoch !== epoch) return;
      const item = {...result.workspace, folder_path: result.folder_path || ""};
      gameWorkspaces = [item, ...gameWorkspaces.filter(work => work.game_id !== item.game_id)];
      let checkFailed = false;
      if (current() && requestedIds.length) {
        showStatus("Проверяем ответ моделей…", "working");
        try {
          await checkRoster(requestedIds, current, {persist: async ids => {
            await saveGameDraft(item.game_id, null, ids);
            item.model_ids = ids;
          }});
        } catch (error) {
          if (!current()) return;
          if (error.gameDevCode) {
            // A lost write acknowledgement is not permission to re-probe.
            notify(t("Не удалось сохранить команду."));
            item.model_ids = await readSavedTeam(item.game_id) || item.model_ids;
          } else checkFailed = error.message;
        }
      }
      if (current()) {
        showForm(item.engine, item, true);
        workspaceData = item;
        materialRows = [];
        applyTeam(item.model_ids || []);
        gameModelMode = createMode === "manual" ? "" : createMode;
        chosenDimension = "";
        nameInput.value = "";
        locationChoice = null;
        renderLocation();
        createIds = [];
        createMode = "";
        createGroup = null;
        showSelection();
        showStatus();
        if (openManually || checkFailed) recovery = {
          game: item.game_id, manual: openManually, preselected: requestedIds, checkFailed};
      }
    }).then(() => {
      if (recovery?.game === selectedGame && creationEpoch === workspaceEpoch && visibleWorkspace() && !workspaceLocked()) {
        openGameAgentModal(recovery);
      }
    });
  });
  let defaultLocation = "";
  function riskyUnrealPath(folder) {
    // UE 5.7 Win64 generates intermediates up to 113 characters below the revision.
    return /[^\x00-\x7f]/.test(folder) || folder.length + 113 >= 260;
  }

  function renderLocation() {
    const label = byId("location");
    const parent = locationChoice?.path || defaultLocation;
    const name = nameInput.value.trim();
    let component = name.replace(/[<>:"/\\|?*\x00-\x1f]+/g, "-").replace(/^[ .]+|[ .]+$/g, "") || "game";
    if (/^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)/i.test(component)) component = "_" + component;
    const compact = newEngine === "unreal" && (/[^\x00-\x7f]/.test(name) || name.length > 24);
    if (compact) {
      let suffix = 0;
      for (const char of name) suffix = (31 * suffix + char.codePointAt(0)) >>> 0;
      component = "UE-" + suffix.toString(16).padStart(8, "0");
    }
    const sep = parent.includes("\\") ? "\\" : "/";
    const path = name && parent ? parent.replace(/[\\/]+$/, "") + sep + component : (locationChoice?.path || "");
    if (label.value !== path) label.value = path;
    label.title = path;
    const warning = byId("path-warning");
    const risky = newEngine === "unreal" && riskyUnrealPath(path + "\\rev-0000000000000000");
    warning.hidden = !risky && !compact;
    if (!warning.hidden) setText(warning, risky ? uiCopy(
      "Для сборки Unreal Engine выберите короткий путь латиницей, например D:\\Games.",
      "For Unreal Engine builds, choose a short ASCII path such as D:\\Games.") : uiCopy(
      "Для сборки Unreal Engine папка получит короткое имя латиницей. Название игры сохранится.",
      "For Unreal Engine builds, the folder gets a short ASCII name. Your game title stays unchanged."));
    byId("location-reset").hidden = !locationChoice;
  }
  const creationPath = byId("location");
  creationPath.addEventListener("wheel", event => {
    if (creationPath.scrollWidth <= creationPath.clientWidth || event.ctrlKey) return;
    const mode = event.deltaMode;
    const delta = event.deltaX || event.deltaY;
    if (!delta) return;
    const previous = creationPath.scrollLeft;
    if (document.activeElement !== creationPath) creationPath.focus({preventScroll: true});
    creationPath.scrollLeft = previous + delta * (mode === 1 ? 16 : mode === 2 ? creationPath.clientWidth : 1);
    if (creationPath.scrollLeft !== previous) event.preventDefault();
  }, {passive: false});
  nameInput.addEventListener("input", () => {
    gameServerIssues = [];
    renderLocation();
    syncControls();
  });
  renderLocation();

  byId("location-pick").onclick = () => {
    if (!creating || operation) return;
    void perform("location", async () => {
      const result = await invoke("game_dev_choose_location");
      if (!creating || result.cancelled) return;
      locationChoice = result;
      gameServerIssues = [];
      renderLocation();
    });
  };
  byId("location-reset").onclick = () => {
    locationChoice = null;
    gameServerIssues = [];
    renderLocation();
    syncControls();
  };

  async function checkEditor(prompt = false) {
    const check = ++checkEpoch;
    const engine = newEngine;
    const view = dialogGeneration;
    const epoch = workspaceEpoch;
    const current = () => check === checkEpoch && epoch === workspaceEpoch
      && view === dialogGeneration && creating && engine === newEngine;
    const label = byId("environment-state");
    editorReady = false;
    editorChecking = true;
    const get = byId("get-editor");
    get.hidden = true;
    byId("environment-pick").hidden = true;
    setText(label, "Проверяем редактор…");
    syncControls();
    try {
      const environmentResult = await readBeforeDeadline("game_dev_editor_environment", PROFILE_READ_MS, engine);
      if (!current()) return;
      editorReady = environmentResult.found === true;
      if (editorReady && typeof environmentResult.editor_path === "string") {
        if (engine === "godot4") { godotPath = environmentResult.editor_path; showGodot(); }
        if (engine === "roblox-studio") { studioPath = environmentResult.editor_path; showStudio(); }
      }
      const missing = engine !== "godot4" && !windowsEditors
        ? "Для этого движка требуется редактор на Windows."
        : messages.editor_required;
      setText(label, editorReady ? "Редактор найден." : missing);
      get.hidden = editorReady;
      get.textContent = uiCopy("Получить редактор", "Get editor");
      get.onclick = () => componentHelp([engine], current, () => checkEditor(), {creation: true});
      if (prompt && !editorReady && window.pywebview?.api?.install_components) get.click();
      byId("environment-pick").hidden = (engine !== "godot4" && !windowsEditors)
        || (editorReady && !engines[engine]?.native);
      if (editorReady && engines[engine]?.native && environmentResult.editor_path) {
        setText(label, uiCopy("Редактор найден. ", "Editor found. ") + environmentResult.editor_path);
      }
    } catch (error) {
      if (current()) {
        setText(label, "Не удалось проверить редактор. Перепроверьте или укажите путь.");
        byId("environment-pick").hidden = engine !== "godot4" && !windowsEditors;
      }
    } finally {
      if (current()) {
        editorChecking = false;
        syncControls();
      }
    }
  }
  byId("environment-retry").onclick = () => void checkEditor();
  byId("environment-pick").onclick = () => {
    if (newEngine === "godot4" || newEngine === "roblox-studio") {
      byId(newEngine === "roblox-studio" ? "studio" : "godot").click();
    } else {
      void perform("select-editor", async () => {
        await invoke("game_dev_select_additional_editor", newEngine);
        if (creating) void checkEditor();
      });
    }
  };

  byId("create-back").onclick = () => { if (!operation) showPicker(true); };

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
          newestGames().get(pending?.game_id) || selectedVersion());
        if (pending?.request) brief.value = pending.request;
      } else if (item) showForm(engines[item.engine] ? item.engine : "godot4", item);
      else {
        chosenDimension = "";
        nameInput.value = "";
        locationChoice = null;
        renderLocation();
        createIds = [];
        createMode = "";
        createGroup = null;
        showPicker();
      }
    }
    if (editing && !visibleWorkspace()) showHubPage(false, "game");
    if (!editing) {
      dialog.showModal();
      byId("title").focus({preventScroll: true});
    }
    if (item && !pending) void loadGameWorkspace();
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
      showCreation(tile.dataset.engine);
      if (!isReady && !operation) void refreshProfile();
    };
  }
  byId("back").onclick = () => {
    if (draftWrites.get(selectedGame)?.pending) void flushGameDraft(selectedGame);
    showHubPage(false, "games");
    const trigger = [...libraryList.querySelectorAll("[data-game-id]")].find(button => button.dataset.gameId === selectedGame);
    (trigger || document.getElementById("game-library-create")).focus({preventScroll: true});
  };
  document.getElementById("game-library-resume").onclick = (event) => openDialog(event.currentTarget, null, true);
  workspace.addEventListener("loomis-games-visible", () => {
    if (!operation) void refreshProfile();
    renderLibrary();
  });

  async function refreshVisibleCatalog() {
    if ((dialog.open || visibleWorkspace()) && !workspace.inert && !operation && (!isReady || profileBusy) && document.visibilityState === "visible") {
      void refreshProfile();
      return;
    }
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

  workspace.addEventListener("loomis-page-changed", () => {
    closeGameMenu();
    if (visibleWorkspace()) scheduleCheck();
    else if (activeGamePlan()) activeGamePlan().intent = null;
  });
  window.addEventListener("online", refreshVisibleCatalog);
  document.addEventListener("visibilitychange", refreshVisibleCatalog);
  setInterval(refreshVisibleCatalog, 12_000);

  workspace.addEventListener("loomis-workspace-locked", () => {
    showScriptCheck(null);
    if (editReview.open) editReview.close();
    workspaceEpoch += 1;
    if (excerpt.open) excerpt.close();
    clearExcerpt();
    gamePlans.clear();
    clearTimeout(planWatch);
    byId("plan-feedback").value = "";
    closeGameMenu();
    resetSource();
    workTitle.textContent = "";
    byId("work-folder").hidden = true;
    byId("work-folder").title = "";
    byId("work-folder").querySelector("span").textContent = "";
    byId("plan-text").textContent = "";
    catalogCheck = null;
    historyChecking = workspaceRead = null;
    closeGameModelPicker();
    if (dialog.open) dialog.close();
    isReady = false;
    operation = null;
    profileBusy = false;
    pending = null;
    heldResults = [];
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
    byId("design-issues").hidden = true;
    godotPath = "";
    studioPath = "";
    windowsEditors = false;
    modelRead = null;
    modelsReady = false;
    modelCatalog = [];
    reviewerIds = [];
    desiredLead = "";
    draftTeams.clear();
    workspaceData = null;
    materialRows = gameWorkspaces = [];
    gameNotes = [];
    noteDrafts.clear();
    feedbackDrafts.clear();
    paintNoteComposer();
    createIds = [];
    for (const entry of draftWrites.values()) clearTimeout(entry.timer);
    draftWrites.clear();
    createMode = gameModelMode = "";
    createGroup = null;
    nameInput.value = "";
    model.replaceChildren();
    byId("model-hint").hidden = true;
    byId("retry-models").hidden = true;
    brief.value = "";
    activeDraft = "";
    newEngine = "godot4";
    drafts.clear();
    gameLibrarySearch.reset();
    byId("setup").open = false;
    selectedGame = "";
    loadedLibrary = false;
    libraryError = "";
    catalogTruncated = false;
    lastEngineButton = null;
    showPicker();
    defaultLocation = "";
    locationChoice = null;
    renderLocation();
    byId("roblox-path").hidden = true;
    byId("roblox-path").textContent = "";
    setRevisions([]);
    activeSaveIds.clear();
    workspaceTools = null;
    byId("saves-list").replaceChildren();
    document.getElementById("stats-body").replaceChildren();
    teamChanging = false;
    updateGameChoices();
    showGodot();
    showStudio();
    showStatus();
  });
  byId("close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    cancelEntrance();
    if (dialog.open || visibleWorkspace()) return;
    closeGameModelPicker();
    workspaceRead = null;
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
      if (godotPath) byId("setup").open = false;
      if (creating) void checkEditor();
    });
  });

  byId("studio").addEventListener("click", () => {
    if (!isReady || profileBusy || !windowsEditors) return;
    void perform("studio", async () => {
      const result = await invoke("game_dev_select_studio");
      studioPath = typeof result.studio_path === "string" ? result.studio_path : "";
      showStudio();
      if (studioPath) byId("setup").open = false;
      if (creating) void checkEditor();
    });
  });

  function changeMaterial(action, path = []) {
    if (!selectedGame || !isReady || operation || workspaceRead || pending) return;
    const parent = path.slice(0, -1);
    const name = path.at(-1) ?? null;
    void perform("material", async () => {
      const game = selectedGame;
      const epoch = workspaceEpoch;
      let result;
      try {
        result = await invoke("game_dev_material", game, parent, action, name);
      } catch (error) {
        if (error.gameDevCode === "material_partial") {
          try {
            const fresh = await readBeforeDeadline("game_dev_workspace", PROFILE_READ_MS, game);
            if (epoch === workspaceEpoch && selectedGame === game) {
              materialRows = fresh.materials || [];
              showMaterials();
            }
          } catch { /* Keep the original warning if refresh is unavailable. */ }
        }
        throw error;
      }
      if (epoch !== workspaceEpoch || game !== selectedGame) return;
      if ((!workspaceData || workspaceData.game_id !== game) && result.workspace) workspaceData = result.workspace;
      materialRows = result.materials || [];
      showMaterials(action === "import");
    });
  }
  byId("material-add").onclick = () => changeMaterial("import");

  async function readSavedTeam(game) {
    try {
      const result = await readBeforeDeadline("game_dev_workspace", PROFILE_READ_MS, game);
      if (result.workspace?.game_id === game) return result.workspace.model_ids;
    } catch { /* The last acknowledged draft remains available. */ }
  }

  async function saveGameDraft(gameId, text, ids, extra = {}) {
    const saved = await invoke("game_dev_save_workspace", gameId, text, ids,
      ...(Object.keys(extra).length ? [extra] : []));
    if (workspaceData?.game_id === gameId) {
      if (text !== null && text !== undefined) workspaceData.brief = text;
      if (Array.isArray(ids)) workspaceData.model_ids = [...ids];
    }
    return saved;
  }

  function paintDraftStatus() {
    const entry = draftWrites.get(selectedGame);
    if (stage === "plan") renderGamePlan();
    const message = entry?.failed ? "Не удалось сохранить ТЗ. Последние правки пока в этом окне."
      : entry?.composer ? (entry.pending || entry.writing
        ? uiCopy("Сохраняем черновик…", "Saving draft…")
        : uiCopy("Черновик сохранён на этом ПК", "Draft saved on this PC"))
      : entry?.pending || entry?.writing ? "Сохраняем ТЗ…"
        : entry?.saved ? "ТЗ сохранено" : "";
    const label = byId("draft-status");
    if (label.dataset.state !== message) {
      label.dataset.state = message;
      setText(label, message);
    }
  }

  function queueGameDraft(patch, game = selectedGame) {
    if (!game || !isReady || workspaceLocked()) return;
    if ((workspaceRead || pending) && !("note" in patch || "feedback" in patch)) return;
    const entry = draftWrites.get(game) || {};
    draftWrites.set(game, entry);
    entry.pending = {...entry.pending, ...patch};
    entry.composer = "note" in patch || "feedback" in patch;
    entry.failed = false;
    clearTimeout(entry.timer);
    entry.timer = setTimeout(() => { void flushGameDraft(game); }, AUTOSAVE_MS);
    paintDraftStatus();
  }

  async function flushGameDraft(game) {
    const entry = draftWrites.get(game);
    if (!entry) return true;
    clearTimeout(entry.timer);
    while (entry.writing) if (!await entry.writing) return false;
    if (entry !== draftWrites.get(game)) return false;
    if (!entry.pending) return true;
    // Multiple callers can wake after the same write. Take the next batch
    // once, before awaiting the bridge, and always address the original game.
    const patch = entry.pending;
    entry.pending = null;
    const epoch = workspaceEpoch;
    entry.writing = (async () => {
      try {
        const {text, ids, ...extra} = patch;
        await saveGameDraft(game, text ?? null, ids ?? null, extra);
        if (epoch !== workspaceEpoch) return false;
        if (workspaceData?.game_id === game) {
          if (Object.hasOwn(patch, "text")) workspaceData.brief = patch.text;
          if (Object.hasOwn(patch, "ids")) workspaceData.model_ids = patch.ids;
        }
        entry.saved = true;
        entry.failed = false;
        return true;
      } catch {
        if (epoch === workspaceEpoch) {
          entry.pending = {...patch, ...entry.pending};
          entry.failed = true;
          // Retry transient disk/bridge errors automatically, not in a tight loop.
          clearTimeout(entry.timer);
          entry.timer = setTimeout(() => { void flushGameDraft(game); }, 4000);
        }
        return false;
      } finally {
        entry.writing = null;
        if (selectedGame === game && epoch === workspaceEpoch) paintDraftStatus();
      }
    })();
    const saved = await entry.writing;
    return saved && (!entry.pending || await flushGameDraft(game));
  }

  window.flushLoomisGameDrafts = async () => {
    const results = await Promise.all([...draftWrites.keys()].map(flushGameDraft));
    return results.every(Boolean);
  };

  async function persistBrief(next) {
    if (!selectedGame || operation || workspaceRead || pending) return;
    const game = selectedGame;
    const view = dialogGeneration;
    if (await flushGameDraft(game) && visibleWorkspace() && selectedGame === game
        && view === dialogGeneration && !pending && !operation) goStage(next);
  }

  const designStates = {
    running: "Ждём ответ модели. ТЗ и материалы сохранены на этом ПК.",
    not_found: "Сервер пока не получил ТЗ. Можно отправить сохранённый запрос.",
    not_sent: "Не удалось подключиться к модели. Запрос не дошёл до неё.",
    channel_unavailable: "У провайдера нет доступного канала для этой модели. Попробуйте позже или выберите другую модель.",
    rejected: "Провайдер отклонил запрос. Проверьте настройки модели.",
    invalid_design: "Модель ответила, но результат не прошёл проверку игры.",
    unsupported: "Loomis пока не может собрать эту задумку в выбранном движке. ТЗ и материалы на месте; подмены игры не было.",
    outcome_unknown: "Ответ модели не подтверждён. Запрос не был отправлен повторно.",
  };

  function updateDesign(result, expectedGuidanceVersion = guidanceVersion) {
    phase = result.state;
    failedChecks = 0;
    renderModelIssues(byId("design-issues"), result);
    const hasTeamProgress = Number.isInteger(result.team_size) && Number.isInteger(result.team_completed);
    byId("team-progress").hidden = !hasTeamProgress;
    if (hasTeamProgress) byId("team-count").textContent = result.team_completed + " / " + result.team_size;
    if (expectedGuidanceVersion === guidanceVersion && Object.hasOwn(result, "guidance")) {
      setGuidance(result.guidance);
    }
    if (phase === "no_job") {
      pending = null;
      byId("design-usage").hidden = true;
      applyCatalog(result, visibleWorkspace());
      updateGameChoices();
      showStatus(messages.no_job);
      return;
    }
    if (phase === "unsupported") pending = null;
    if (result.request_id && !["ready", "unsupported"].includes(phase)) {
      pending = {...pending, request_id: result.request_id, preset_id: result.preset_id || pending?.preset_id};
    }
    const revision = result.revision;
    byId("design-usage").hidden = phase === "not_found" || (phase === "running" && !result.known_tokens && !result.usage_unknown);
    byId("known-tokens").textContent = String(result.known_tokens || 0);
    byId("unknown-tokens").hidden = result.usage_unknown !== true;
    if (phase === "ready" && isRevision(revision)) {
      pending = null;
      activeSaveIds.set(revision.game_id, revision.revision_id);
      setRevisions([revision, ...revisions.filter(
        item => item.game_id !== revision.game_id || item.revision_id !== revision.revision_id)]);
      brief.value = "";
      drafts.delete(activeDraft);
      draftTeams.delete(activeDraft);
      activeDraft = "";
      updateGameChoices(revision.game_id, revision.revision_id);
      if (result.script_check && revision.revision_id === selectedVersion()?.revision_id) showScriptCheck(result.script_check);
      showStatus(revision.kind === "source"
        ? "Исходники сохранены. Проверьте код перед открытием в редакторе."
        : revision.engine === "unity"
        ? uiCopy("Проект Unity сохранён. Откройте Assets/Scenes/Loomis.unity и нажмите Play.",
                 "Unity project saved. Open Assets/Scenes/Loomis.unity and press Play.")
        : revision.engine === "unreal"
        ? uiCopy("Проект Unreal сохранён. Для первого запуска нужен компилятор C++ для Unreal Engine.",
                 "Unreal project saved. The first launch requires a compatible C++ toolchain.")
        : revision.engine === "roblox-studio"
        ? "Версия Roblox сохранена. Откройте файл .rbxlx в Roblox Studio."
        : "Сборка сохранена. Откройте её в Godot, чтобы проверить игру.", "success");
      if (visibleWorkspace()) status.scrollIntoView({block: "nearest"});
    } else {
      const explanation = phase === "invalid_design" && result.source_project
        ? "Модель не вернула полный набор корректно оформленных исходников. Закройте запрос и уточните ближайший этап в ТЗ."
        : designStates[phase] || messages.unknown;
      showStatus(explanation, phase === "running" ? "working" : "error");
    }
  }

  function canCheckAutomatically() {
    return visibleWorkspace() && !workspaceLocked() && (!workspace.inert || gameTeamView?.current())
      && !document.hidden && !profileBusy && Boolean(pending) && ["", "running", "connection"].includes(phase);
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
          if (retry && ["plan_required", "source_missing", "invalid_input"].includes(error.gameDevCode)) {
            const profile = await invoke("game_dev_bootstrap", true).catch(() => null);
            if (epoch !== workspaceEpoch) return;
            if (profile) pending = profile.pending || null;
          }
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
  byId("hold-design").onclick = () => {
    if (phase !== "result_saved" || !pending?.request_id) return;
    void perform("hold-design", async () => {
      const result = await invoke("game_dev_hold_result", pending.request_id);
      heldResults = [...new Set([...heldResults, result.game_id])];
      pending = null;
      phase = "";
      showHubPage(false, "games");
    });
  };

  async function publishHeldResult(game, recover = false) {
    if (operation || pending || !heldResults.includes(game)) return;
    const epoch = workspaceEpoch;
    if (recover && !await confirmAction(uiCopy(
      "В выбранной папке будет создана новая папка игры из сохранённого ответа. Старые версии, заметки и материалы останутся на прежнем диске. Нового запроса к модели не будет. Продолжить?",
      "Create a fresh game folder here from the saved response? Earlier revisions, notes and materials stay on the original drive. No model call will be made."))) return;
    if (epoch !== workspaceEpoch || operation || pending || !heldResults.includes(game)) return;
    await perform("publish-held", async () => {
      try {
        const result = await invoke(recover ? "game_dev_recover_result" : "game_dev_publish_result", game);
        if (result.cancelled || epoch !== workspaceEpoch) return;
        const rev = result.revision;
        if (!isRevision(rev) || rev.game_id !== game) throw backendFailure("invalid_input");
        heldResults = heldResults.filter(id => id !== game);
        activeSaveIds.set(game, rev.revision_id);
        setRevisions([rev, ...revisions.filter(r => r.game_id !== game || r.revision_id !== rev.revision_id)]);
        setGuidance(result.guidance || null);
        notify(uiCopy("Проект сохранён. Проверьте исходники перед запуском.", "Project saved. Review the source before running it."));
      } catch (error) {
        if (error.gameDevCode !== "account_required") notify(messages[error.gameDevCode] || messages.io_error);
        throw error;
      }
    });
  }

  byId("drop-design").onclick = () => {
    void perform("drop-design", async () => {
      const result = await invoke("game_dev_dismiss_design");
      setGuidance(result.guidance || null);
      pending = null;
      phase = "";
      byId("design-usage").hidden = true;
      byId("team-progress").hidden = true;
      byId("design-issues").hidden = true;
      showStatus("Запрос закрыт. ТЗ остаётся в поле ввода.");
    });
  };
  const guidanceMessages = {
    saved: "Уточнение сохранено. Текущий запрос продолжится без изменений.",
    ready: "Исходная сборка готова. Перенесите уточнение в ТЗ и утвердите новый план перед сборкой.",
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
    setText(byId("guidance-state"), guidanceFeedback || guidanceMessages[guidance?.state]
      || "Запишите правку, не прерывая текущий запрос модели.");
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
  function bringGuidanceToBrief(value) {
    if (pending || operation || !selectedVersion() || !value.trim()) return;
    const note = value.trim();
    const previous = brief.value.trim();
    const amended = previous === note || previous.endsWith("\n\n" + note)
      ? previous : [previous, note].filter(Boolean).join("\n\n");
    if (amended.length > brief.maxLength) {
      guidanceFeedback = "Уточнение не помещается в ТЗ. Сократите ТЗ или перенесите уточнение вручную.";
      renderGuidance();
      return;
    }
    brief.value = amended;
    queueGameDraft({text: amended});
    guidanceEdited = false;
    guidanceFeedback = "Уточнение добавлено в ТЗ. Проверьте и утвердите новый план перед сборкой.";
    setGuidance(guidance);
    goStage("brief");
  }
  byId("guidance-copy").onclick = () => {
    if (guidanceEdited) bringGuidanceToBrief(byId("guidance-text").value);
  };
  byId("guidance-apply").onclick = () => {
    if (guidance?.state === "ready") bringGuidanceToBrief(guidance.text || "");
  };

  model.addEventListener("change", () => {
    desiredLead = model.value;
    reviewerIds = selectedReviewers();
    syncControls();
  });

  form.noValidate = true;
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (stage !== "develop" || !isReady || !modelsReady || operation || profileBusy || pending || historyChecking || workspaceRead || !selectedGame) return;
    const plan = approvedGamePlan();
    if (!plan || activeGamePlan()?.error || activeGamePlan()?.reading || gameComponents()) return;
    activeGamePlan().intent = null;
    const source = selectedVersion();
    const rawBrief = brief.value;
    const data = {
      request: rawBrief.trim(),
      approved_plan: {request_id: plan.request_id, digest: plan.digest},
      preset_id: Number(model.value),
      game_id: selectedGame, source_project: true,
      ...(byId("extended-output").checked ? {extended_output: true} : {}),
    };
    if (!data.request || !data.preset_id) return;
    const reviewers = selectedReviewers();
    if (reviewers.length) data.reviewer_ids = reviewers;
    if (chosenEngine() !== "godot4") data.engine = chosenEngine();
    if (source) {
      data.game_id = source.game_id;
      data.prior_revision = source.revision_id;
    }
    void perform("generate", async () => {
      const epoch = workspaceEpoch;
      if (source?.kind === "source") {
        const selection = await reviewEdits(source);
        if (!selection || epoch !== workspaceEpoch || !visibleWorkspace() || selectedGame !== data.game_id
            || approvedGamePlan()?.digest !== plan.digest || selectedVersion()?.revision_id !== source.revision_id) return;
        data.review_edits = selection;
      }
      const ids = [data.preset_id, ...(data.reviewer_ids || [])];
      if (!await flushGameDraft(data.game_id)) throw backendFailure("io_error");
      await saveGameDraft(data.game_id, rawBrief, ids);
      if (epoch !== workspaceEpoch) return;
      if (workspaceData?.game_id === data.game_id) workspaceData = {...workspaceData, brief: rawBrief, model_ids: ids};
      try {
        byId("extended-output").checked = false;
        const result = await invoke("game_dev_generate", data);
        pending = {request: data.request, preset_id: data.preset_id, reviewer_ids: data.reviewer_ids,
          engine: data.engine || "godot4", game_id: data.game_id};
        updateDesign(result);
      } catch (error) {
        if (epoch !== workspaceEpoch) throw error;
        if (error.gameDevCode === "components_missing") {
          const session = activeGamePlan();
          if (session?.plan === plan) {
            session.intent = {view: dialogGeneration, digest: plan.digest, source: source?.revision_id};
            session.prompt = null;
            await readGamePlan(session);
          }
          throw error;
        }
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
    byId("setup").hidden = false;
    byId("setup").open = true;
    byId(engine).focus();
  }

  async function openEditor(engine) {
    const pick = selectedVersion();
    const isStudio = engine === "studio";
    if (!isReady || profileBusy || operation || historyChecking || !pick || !visibleWorkspace()
        || isStudio !== (pick.engine === "roblox-studio")
        || (isStudio && (!windowsEditors || !studioPath))) return;
    const view = dialogGeneration;
    const epoch = workspaceEpoch;
    const current = () => visibleWorkspace() && view === dialogGeneration && epoch === workspaceEpoch
      && selectedVersion()?.game_id === pick.game_id && selectedVersion()?.revision_id === pick.revision_id;
    if (pick.kind === "source" && (!await confirmAction(editorWarning()) || !current() || operation)) return;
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

  byId("open-native").onclick = async () => {
    const pick = selectedVersion();
    const epoch = workspaceEpoch;
    const valid = () => epoch === workspaceEpoch && visibleWorkspace() && !workspaceLocked()
      && selectedVersion()?.revision_id === pick.revision_id && selectedGame === pick.game_id;
    if (!pick || !engines[pick.engine]?.native || !windowsEditors || operation || !valid()) return;
    let message = editorWarning();
    if (pick.engine === "unreal" && riskyUnrealPath(pick.project_path.replace(/[\\/][^\\/]+$/, ""))) {
      message += uiCopy(" Если сборка не удастся, скопируйте папку версии в короткий путь латиницей и откройте копию .uproject.",
                        " If the build fails, copy the revision to a short ASCII path and open the copied .uproject.");
    }
    if (!await confirmAction(message)
        || !valid() || operation) return;
    await perform("open-editor", async () => {
      const environment = await invoke("game_dev_editor_environment", pick.engine);
      if (!valid()) return;
      if (!environment.found) {
        const selection = await invoke("game_dev_select_additional_editor", pick.engine);
        if (!valid()) return;
        if (selection.cancelled) {
          showStatus(uiCopy("Выбор редактора отменён.", "Editor selection cancelled."));
          return;
        }
        const session = activeGamePlan();
        if (session?.missing?.includes(pick.engine)) await readGamePlan(session);
        if (!valid()) return;
      }
      await invoke("game_dev_open", pick.game_id, pick.revision_id);
      if (valid()) showStatus(pick.engine === "unreal"
        ? uiCopy("Запрошено открытие в Unreal Engine. Если редактор предложит собрать модуль LoomisGame, подтвердите сборку. Затем нажмите Play.",
                 "Requested launch in Unreal Engine. If prompted, rebuild the LoomisGame module. Then press Play.")
        : uiCopy("Запрошено открытие в Unity. Дождитесь импорта, откройте Assets/Scenes/Loomis.unity и нажмите Play.",
                 "Requested launch in Unity. Wait for import, open Assets/Scenes/Loomis.unity and press Play."));
    }, "Запрашиваем открытие редактора…");
  };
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
