"use strict";

async function submitLogin() {
  const username = document.getElementById("li-username").value.trim();
  const password = document.getElementById("li-password").value;
  const resultEl = document.getElementById("login-result");
  const btn = document.getElementById("login-submit-btn");

  if (!username || !password) {
    resultEl.textContent = "Username and password are required.";
    resultEl.className = "save-result fail";
    return;
  }

  btn.disabled = true;
  resultEl.textContent = "Logging in...";
  resultEl.className = "save-result";
  try {
    const res = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    const body = await res.json().catch(() => null);
    if (!res.ok) throw new Error((body && body.error) || `HTTP ${res.status}`);
    window.location.href = "/";
  } catch (e) {
    resultEl.textContent = sentence(e.message);
    resultEl.className = "save-result fail";
    btn.disabled = false;
  }
}

document.getElementById("login-submit-btn").addEventListener("click", submitLogin);

// ---------------------------------------------------------------- reset ----
const RESET_PHRASE = "i-want-to-reset-and-delete-files";

function resetModalOpen() {
  return !document.getElementById("reset-modal").classList.contains("hidden");
}

function showResetStep(step) {
  ["warning", "confirm", "done"].forEach((name) => {
    document.getElementById(`reset-step-${name}`).classList.toggle("hidden", name !== step);
  });
}

function openResetModal() {
  document.getElementById("reset-modal").classList.remove("hidden");
  showResetStep("warning");
}

function closeResetModal() {
  if (!document.getElementById("reset-step-done").classList.contains("hidden")) {
    window.location.href = "/setup"; // there's no login to go back to
    return;
  }
  document.getElementById("reset-modal").classList.add("hidden");
  const input = document.getElementById("reset-confirm-input");
  input.value = "";
  document.getElementById("reset-confirm-btn").disabled = true;
  const resultEl = document.getElementById("reset-result");
  resultEl.textContent = "";
  resultEl.className = "save-result";
}

async function submitReset() {
  const input = document.getElementById("reset-confirm-input");
  const btn = document.getElementById("reset-confirm-btn");
  const resultEl = document.getElementById("reset-result");
  if (input.value !== RESET_PHRASE) return;

  btn.disabled = true;
  resultEl.textContent = "Resetting...";
  resultEl.className = "save-result";
  // Reset clears Local storage, which may be a sleeping disk: the server
  // waits up to 60 s for it to wake.
  const waiting = setTimeout(() => { resultEl.textContent = "Waiting for storage to be ready..."; }, 2000);
  try {
    const res = await fetch("/api/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: input.value }),
    });
    const body = await res.json().catch(() => null);
    if (!res.ok) throw new Error((body && body.error) || `HTTP ${res.status}`);
    const warnings = (body && body.warnings) || [];
    if (!warnings.length) {
      window.location.href = "/setup";
      return;
    }
    renderWarnings(document.getElementById("reset-warnings"), warnings);
    showResetStep("done");
    document.getElementById("reset-modal").classList.remove("hidden"); // it can have been closed meanwhile
    document.getElementById("reset-done-link").focus();
  } catch (e) {
    resultEl.textContent = sentence(e.message);
    resultEl.className = "save-result fail";
    btn.disabled = false;
  } finally {
    clearTimeout(waiting);
  }
}

document.getElementById("reset-open-btn").addEventListener("click", openResetModal);
document.getElementById("reset-modal-close").addEventListener("click", closeResetModal);
document.getElementById("reset-cancel-btn-1").addEventListener("click", closeResetModal);
document.getElementById("reset-cancel-btn-2").addEventListener("click", closeResetModal);
document.getElementById("reset-continue-btn").addEventListener("click", () => showResetStep("confirm"));
document.getElementById("reset-confirm-input").addEventListener("input", (e) => {
  document.getElementById("reset-confirm-btn").disabled = e.target.value !== RESET_PHRASE;
});
document.getElementById("reset-confirm-btn").addEventListener("click", submitReset);
document.getElementById("reset-modal").addEventListener("click", (e) => {
  if (e.target.id === "reset-modal") closeResetModal();
});

// Enter on a button presses that button, Cancel's too. It signs in from a text
// box, or with nothing focused, as once a password manager has filled them in;
// it resets only from the box the phrase is typed in.
document.addEventListener("keydown", (e) => {
  if (e.key !== "Enter") return;
  const inBox = e.target.tagName === "INPUT";
  if (resetModalOpen()) {
    if (inBox && !document.getElementById("reset-confirm-btn").disabled) submitReset();
    return;
  }
  if (inBox || e.target === document.body) submitLogin();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && resetModalOpen()) closeResetModal();
});
