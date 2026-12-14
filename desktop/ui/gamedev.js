/* Game files and inference stay local; the native bridge verifies workspace ownership. */
(() => {
  const byId = (id) => document.getElementById("local-games-" + id);
  const dialog = byId("dialog");
  const workspace = document.getElementById("app-screen");
  const form = byId("form");
  const fields = byId("fields");
  const model = byId("model");
  const url = byId("url");
  const brief = byId("request");
  const game = byId("game");
  const version = byId("revision");
  const status = byId("status");
  const errorDetails = byId("error");
  const launchers = [...document.querySelectorAll("[data-local-games-open]")];
  const materialRows = [...dialog.querySelectorAll("[data-role]")];
  const defaultUrl = "http://127.0.0.1:11434";
  const messages = {
    account_required: "Войдите в подтверждённый аккаунт Loomis, чтобы открыть локальные игры.",
    unavailable: "Раздел доступен только в приложении Loomis на ПК. Если вы уже в нём, запустите приложение заново.",
    busy: "На этом ПК уже идёт сборка. Когда она завершится, обновите список.",
    invalid_input: "Проверьте текст, адрес локального Ollama и выбранные файлы.",
    local_model: "Локальная модель не выдала сборку. Проверьте, что Ollama запущен, модель установлена и облако отключено.",
    model_missing: "Локальная модель недоступна. Выберите установленный тег из ollama list.",
    cloud_enabled: "Отключите облачные функции на самом сервере Ollama и перезапустите его.",
    no_changes: "Модель не предложила изменений. Уточните, что должно измениться.",
    no_godot: "Сначала укажите исполняемый файл Godot.",
    missing_revision: "Сборка недоступна на этом ПК. Обновите список и выберите другую.",
    io_error: "Не удалось записать или открыть файлы на этом ПК. Проверьте права доступа и свободное место.",
    unknown: "Приложение не завершило действие. Повторите попытку.",
  };

  let workspaceEpoch = 0;
  let isReady = false;
  let operation = null;
  let profileBusy = false;
  let godotPath = "";
  let revisions = [];
  let activeDraft = "";
  let openingButton = null;
  let profileLoaded = false;
  const assets = new Map();
  const drafts = new Map();
  const setText = (node, text) => LoomisI18n.setMessage(node, text);

  function exposeEntryPoints() {
    // Don't add desktop-only controls to an ordinary browser session.
    const expected = new URLSearchParams(location.search).get("desktop") === "1";
    if (expected || window.pywebview?.api?.game_dev_bootstrap) {
      launchers.forEach(button => { button.hidden = false; });
    }
  }

  function showStatus(text = "", state = "", detail = "") {
    status.dataset.state = state;
    setText(status, text);
    errorDetails.hidden = !detail;
    errorDetails.open = false;
    errorDetails.querySelector("p").textContent = detail;
  }

  function backendFailure(code, detail = "") {
    return Object.assign(new Error(code), {gameDevCode: code, detail});
  }

  async function invoke(method, ...args) {
    const epoch = workspaceEpoch;
    if (workspace.inert) throw backendFailure("account_required");
    let api = window.pywebview?.api;
    if (typeof api?.[method] !== "function" && typeof desktopSessionAPI !== "undefined") {
      api = await desktopSessionAPI || window.pywebview?.api;
    }
    if (typeof api?.[method] !== "function") throw backendFailure("unavailable");
    const result = await api[method](...args);
    if (epoch !== workspaceEpoch || workspace.inert) throw backendFailure("account_required");
    if (!result?.ok) {
      throw backendFailure(result?.code || "unknown",
        typeof result?.error === "string" ? result.error.slice(0, 1000) : "");
    }
    return result;
  }

  async function perform(kind, work, start = "") {
    if (operation) return;
    const epoch = workspaceEpoch;
    operation = kind;
    syncControls();
    showStatus(start, start ? "working" : "");
    try {
      await work();
    } catch (error) {
      if (epoch !== workspaceEpoch) return;
      if (error.gameDevCode === "busy") profileBusy = true;
      const text = Object.hasOwn(messages, error.gameDevCode) ? messages[error.gameDevCode] : messages.unknown;
      showStatus(text, "error", error.detail || "");
    } finally {
      if (epoch === workspaceEpoch) {
        operation = null;
        syncControls();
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
    return revisions.find(item => item.game_id === game.value && item.revision_id === version.value);
  }

  function syncControls() {
    const blocked = !isReady || operation !== null || profileBusy;
    fields.disabled = blocked;
    byId("godot").disabled = blocked;
    byId("build").disabled = blocked;
    byId("open-godot").disabled = blocked || !selectedVersion();
    byId("export-roblox").disabled = blocked || !selectedVersion();
    byId("refresh").disabled = operation !== null;
    form.setAttribute("aria-busy", String(operation === "generate" || profileBusy));
  }

  function showGodot() {
    const path = byId("godot-path");
    path.hidden = !godotPath;
    path.textContent = godotPath;
    setText(byId("godot-state"), godotPath ? "" : "Не выбран. Можно собрать игру сейчас и указать редактор позже.");
  }

  function archiveLabel(item) {
    const date = new Date(item.created_at || "");
    const time = Number.isFinite(date.getTime())
      ? new Intl.DateTimeFormat(LoomisI18n.language, {dateStyle: "medium", timeStyle: "short"}).format(date)
      : "";
    return [time, item.revision_id, item.title].filter(Boolean).join(" · ");
  }

  function updateGameChoices(preferredGame = game.value, preferredRevision = version.value) {
    const newest = new Map();
    for (const item of revisions) {
      if (!newest.has(item.game_id)) newest.set(item.game_id, item);
    }
    game.replaceChildren(new Option("Новая игра", ""));
    for (const item of newest.values()) {
      const choice = new Option(item.title || item.game_id, item.game_id);
      choice.setAttribute("data-user-content", "");
      game.append(choice);
    }
    game.value = newest.has(preferredGame) ? preferredGame : "";
    updateRevisionChoices(preferredRevision);
  }

  function updateRevisionChoices(preferredRevision = "") {
    const related = revisions.filter(item => item.game_id === game.value);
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
    const key = pick ? pick.game_id + ":" + pick.revision_id : "";
    if (activeDraft !== key) {
      drafts.set(activeDraft, brief.value);
      brief.value = drafts.get(key) || "";
      activeDraft = key;
      assets.clear();
      const path = byId("roblox-path");
      path.textContent = "";
      path.hidden = true;
    }
    setText(byId("request-label"), pick ? "Что изменить в этой игре?" : "Короткое ТЗ для игры");
    setText(byId("build"), pick ? "Собрать новую версию" : "Собрать игру");
    byId("result").hidden = !pick;
    byId("result-name").textContent = pick?.title || "";
    byId("result-path").textContent = pick?.project_path || "";
    // Opening the editor is not a playtest. This bridge does not run the game.
    setText(byId("playtest"), "Игровой прогон не выполнен.");
    showMaterials();
    syncControls();
  }

  function refreshProfile() {
    return perform("bootstrap", async () => {
      const profile = await invoke("game_dev_bootstrap");
      isReady = true;
      profileBusy = profile.busy === true;
      if (!profileLoaded) {
        model.value = typeof profile.model === "string" ? profile.model : "";
        url.value = typeof profile.ollama_url === "string" && profile.ollama_url ? profile.ollama_url : defaultUrl;
        profileLoaded = true;
      }
      godotPath = typeof profile.godot_path === "string" ? profile.godot_path : "";
      showGodot();
      const buildRoot = typeof profile.build_root === "string" ? profile.build_root : "";
      byId("root-row").hidden = !buildRoot;
      byId("root").textContent = buildRoot;
      setRevisions(profile.revisions);
      updateGameChoices();
      showStatus(profileBusy ? messages.busy : "");
    }, "Загружаем локальные игры…");
  }

  for (const button of launchers) {
    button.addEventListener("click", () => {
      if (dialog.open || workspace.inert) return;
      openingButton = button;
      dialog.showModal();
      // Reopening during an active build doesn't start a new operation.
      void refreshProfile();
    });
  }
  workspace.addEventListener("loomis-workspace-locked", () => {
    workspaceEpoch += 1;
    if (dialog.open) dialog.close();
    isReady = false;
    operation = null;
    profileBusy = false;
    profileLoaded = false;
    godotPath = "";
    model.value = brief.value = "";
    url.value = defaultUrl;
    activeDraft = "";
    assets.clear();
    drafts.clear();
    byId("root-row").hidden = true;
    byId("root").textContent = "";
    byId("roblox-path").hidden = true;
    byId("roblox-path").textContent = "";
    setRevisions([]);
    updateGameChoices();
    showGodot();
    showStatus();
  });
  byId("close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    // The workspace may have been locked by sign-out.
    const destination = [openingButton, ...launchers].find(
      button => button && !button.hidden && !button.closest("[inert]") && button.getClientRects().length
        && getComputedStyle(button).visibility === "visible");
    destination?.focus({preventScroll: true});
    openingButton = null;
  });
  byId("refresh").addEventListener("click", () => { void refreshProfile(); });
  game.addEventListener("change", () => {
    updateRevisionChoices();
    showStatus(profileBusy ? messages.busy : "");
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

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!isReady || operation || profileBusy) return;
    const source = selectedVersion();
    const data = {
      request: brief.value.trim(),
      model: model.value.trim(),
      ollama_url: url.value.trim() || defaultUrl,
      background: assets.get("background")?.token || null,
      checkpoint_sound: assets.get("checkpoint_sound")?.token || null,
    };
    if (!data.request || !data.model) {
      showStatus("Сначала введите название установленной модели и короткое ТЗ.", "error");
      (data.model ? brief : model).focus();
      return;
    }
    if (source) {
      data.game_id = source.game_id;
      data.prior_revision = source.revision_id;
    }
    void perform("generate", async () => {
      const {revision} = await invoke("game_dev_generate", data);
      if (!isRevision(revision)) throw backendFailure("unknown");
      setRevisions([revision, ...revisions.filter(
        item => item.game_id !== revision.game_id || item.revision_id !== revision.revision_id)]);
      brief.value = "";
      drafts.delete(activeDraft);
      assets.clear();
      updateGameChoices(revision.game_id, revision.revision_id);
      showStatus("Сборка сохранена. Откройте её в Godot, чтобы проверить игру.", "success");
      if (dialog.open) status.scrollIntoView({block: "nearest"});
    }, "Собираем игру на этом ПК. Панель можно закрыть: сборка продолжится.");
  });

  byId("open-godot").addEventListener("click", () => {
    const pick = selectedVersion();
    if (!isReady || profileBusy || !pick) return;
    void perform("open", async () => {
      await invoke("game_dev_open", pick.game_id, pick.revision_id);
      showStatus("Редактор запущен. Для запуска игры нажмите F5 в Godot.", "success");
    }, "Запрашиваем открытие редактора…");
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
  exposeEntryPoints();
  window.addEventListener("pywebviewready", exposeEntryPoints);
})();
