/* This policy explains connectivity and proposes actions. It never grants access. */
const LoomisConnectivity = (() => {
  function classify(probe, deviceOnline) {
    if (probe === "connected" || probe === "authentication_required") return probe;
    if (probe === "service_unavailable" || probe === "local_unreachable") {
      if (deviceOnline === false) return "network_unavailable";
      return probe;
    }
    return "inconclusive";
  }

  function offer({connection, mode, offlineReady, busy}) {
    if (busy !== false || connection === "authentication_required") return null;
    if (mode === "offline" && connection === "connected") return "return_online";
    if (mode === "online" && offlineReady === true && ["network_unavailable", "service_unavailable"].includes(connection)) {
      return "continue_offline";
    }
    return null;
  }

  return Object.freeze({classify, offer});
})();

(() => {
  const panel = document.getElementById("workspace-connection-panel");
  const button = document.getElementById("workspace-connection-check");
  const status = document.getElementById("workspace-connection-detail");
  const workspace = document.getElementById("app-screen");
  if (new URLSearchParams(location.search).get("desktop") !== "1" && !window.pywebview?.api) return;
  panel.hidden = false;
  const messages = {
    connected: "Связь с Loomis есть.",
    network_unavailable: "Не удалось связаться с Loomis. Система сообщает, что нет подключения к сети.",
    service_unavailable: "Сервис Loomis не ответил. Это не обязательно означает, что интернет отключён.",
    local_unreachable: "Приложение не смогло связаться со своей локальной службой.",
    authentication_required: "Loomis не подтвердил текущий вход. Проверьте аккаунт и попробуйте снова.",
    inconclusive: "Не удалось подтвердить связь с Loomis. Попробуйте проверить ещё раз.",
  };

  let current = null;
  function reset() {
    current?.abort();
    current = null;
    button.disabled = false;
    LoomisI18n.setMessage(status, "");
  }

  workspace.addEventListener("loomis-workspace-locked", reset);
  button.addEventListener("click", async () => {
    if (current || workspace.classList.contains("hidden") || !token) return;
    const session = token;
    const controller = current = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 7000);
    button.disabled = true;
    LoomisI18n.setMessage(status, "Проверяем связь с Loomis…");
    let probe = "local_unreachable";
    try {
      // No automatic auth refresh, no application-request retry, no mode switch.
      const response = await fetch("/api/desktop/connection", {
        headers: {Authorization: "Bearer " + session}, cache: "no-store",
        redirect: "error", signal: controller.signal,
      });
      if ([401, 403].includes(response.status)) probe = "authentication_required";
      else if (response.ok) {
        try {
          const result = await response.json();
          probe = ["connected", "authentication_required", "service_unavailable"].includes(result?.status)
            ? result.status : "inconclusive";
        } catch {
          probe = "inconclusive";
        }
      } else {
        probe = "inconclusive";
      }
    } catch {
      // A failure to reach the embedded backend isn't evidence of a Relay outage.
    } finally {
      clearTimeout(timeout);
      if (current !== controller) return;
      current = null;
      button.disabled = false;
    }
    if (workspace.classList.contains("hidden") || !sameSession(session)) return;
    const connection = LoomisConnectivity.classify(probe, navigator.onLine);
    LoomisI18n.setMessage(status, messages[connection]);
  });
})();
